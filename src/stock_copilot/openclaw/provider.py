"""MCP SDK authorization provider for isolated, public PKCE clients on loopback."""

from __future__ import annotations

import re
import secrets
import time
from contextvars import ContextVar
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, RegistrationError, TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from ..auth import Workspace, bind_workspace
from .ledger import ledger_command
from .interview import VERBS, interview
from .admission import Admission, Peer, digest

SCOPES = ["portfolio.read", "memory.read"]
access_proof: ContextVar[str] = ContextVar("openclaw_access_digest")
transport: ContextVar[Peer] = ContextVar("openclaw_transport")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS verified(actor TEXT PRIMARY KEY, family TEXT);
CREATE TABLE IF NOT EXISTS bindings(
    actor TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clients(
    client TEXT PRIMARY KEY, actor TEXT NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consent(
    actor TEXT PRIMARY KEY, expires INTEGER NOT NULL, client TEXT, params TEXT,
    flow TEXT UNIQUE, browser TEXT, phrase TEXT, confirmed INTEGER DEFAULT 0, code TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS grants(
    actor TEXT PRIMARY KEY, client TEXT NOT NULL, family TEXT UNIQUE,
    access TEXT UNIQUE, expires INTEGER, refresh TEXT UNIQUE, deadline INTEGER
);
CREATE TABLE IF NOT EXISTS workspace_grants(
    actor TEXT PRIMARY KEY, family TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS used_refresh(
    token TEXT PRIMARY KEY, family TEXT, deadline INTEGER
);
"""


class Provider(Admission):
    notice = "允许当前测试网关读取合成账本和投资记忆。不会下单。"
    command_prefix = "/stock "
    users_directory = "users"
    supported_scopes = SCOPES

    def __init__(self, settings, origin):
        super().__init__(settings)
        self.origin = origin
        self.resource = origin + "/mcp"
        with self.db() as db:
            db.executescript(_SCHEMA)
        self.bind_peers()

    @property
    def peers(self):
        return self.settings.peers

    def bind_peers(self):
        # A changed Gateway, credential or issuer invalidates all outstanding grants.
        with self.db() as db:
            active = {p.name: digest(self.origin + p.model_dump_json()) for p in self.peers}
            before = dict(db.execute("SELECT actor,fingerprint FROM bindings"))
            for name in active.keys() | before.keys():
                if before.get(name) != active.get(name):
                    db.execute("DELETE FROM clients WHERE actor=?", (name,))
                    db.execute("DELETE FROM grants WHERE actor=?", (name,))
                    db.execute("DELETE FROM consent WHERE actor=?", (name,))
                    db.execute("DELETE FROM bindings WHERE actor=?", (name,))
                    if name in active:
                        db.execute("INSERT INTO bindings VALUES(?,?)", (name, active[name]))

    def approved(self, db, row, verb, ref, now):
        name = row["actor"]
        ticket = row["ref"]
        if not any(p.name == name and p.transport_sha256 for p in self.peers):
            return super().approved(db, row, verb, ref, now)
        if verb == "连接" and not ref:
            db.execute("INSERT OR REPLACE INTO consent(actor,expires) VALUES(?,?)", (name, now+300))
            return "connect", ticket, "已开启 5 分钟连接窗口。请使用 OpenClaw 的个人 MCP 登录入口。"
        if verb == "确认连接" and ref:
            changed = db.execute(
                "UPDATE consent SET confirmed=1 WHERE actor=? AND phrase=? "
                "AND expires>? AND confirmed=0 AND browser IS NOT NULL", (name, ref, now)
            ).rowcount
            return ("confirm" if changed else "denied", ticket,
                    "请回到本人打开的原页面同意连接。" if changed else "确认无效，请核对页面。")
        if verb == "取消连接":
            db.execute("DELETE FROM consent WHERE actor=?", (name,))
            return "cancel", ticket, "已取消本次连接申请。"
        if verb == "确认解绑" and ref and db.execute(
            "DELETE FROM consent WHERE actor=? AND flow=? AND client IS NULL AND expires>?",
            (name, digest(ref), now)
        ).rowcount:
            db.execute("DELETE FROM consent WHERE actor=?", (name,))
            db.execute("DELETE FROM grants WHERE actor=?", (name,))
            return "unlink", ticket, "连接已撤销，保留工作区。"
        if verb == "解绑":
            action = secrets.token_hex(6)
            db.execute("INSERT OR REPLACE INTO consent(actor,expires,flow) VALUES(?,?,?)",
                       (name, now + 120, digest(action)))
            return "unlink_prompt", ticket, f"将撤销当前连接，保留数据。确认请发 /stock 确认解绑 {action}"
        grant = db.execute("SELECT family FROM grants JOIN verified USING(actor,family) "
                           "WHERE actor=? AND deadline>?", (name, now)).fetchone()
        if verb in VERBS or verb in {"授权账本", "同意只读", "取消账本", "确认账本", "账户不符", "账本", "断开账本", "确认断开"}:
            ws = self.workspace_for(row["uid"])
            if not grant or not ws:
                return "denied", ticket, "请先连接并通过助理查询连接状态。"
            with bind_workspace(lambda: ws):
                if verb in VERBS:
                    return "interview", ticket, interview(grant["family"], verb, ref, now)
                reply = ledger_command(grant["family"], verb, ref, now)
            return "ledger", ticket, reply
        if grant:
            return "progress", ticket, "申请已通过，连接已验证。可发 /stock 账本、/stock 画像、/stock 继续初始化 或 /stock 建卡。"
        connected = db.execute("SELECT 1 FROM grants WHERE actor=? AND deadline>?", (name, now)).fetchone()
        if connected:
            return "progress", ticket, "申请已通过，已授权。请在助理中查询连接状态。"
        return "progress", ticket, "申请已通过。请先发送 /stock 连接。"

    async def register_client(self, client):
        peer = transport.get()
        if (client.token_endpoint_auth_method != "none" or
                [str(u) for u in client.redirect_uris or []] != [peer.callback]):
            raise RegistrationError("invalid_client_metadata")
        with self.db() as db:
            db.execute("INSERT INTO clients VALUES(?,?,?)",
                       (client.client_id, peer.name, client.model_dump_json()))

    def client_peer(self, client_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM clients WHERE client=?", (client_id,)).fetchone()
        if row:
            for peer in self.peers:
                if peer.name == row["actor"] and peer.gateway_port:
                    client = OAuthClientInformationFull.model_validate_json(row["metadata"])
                    if str(client.redirect_uris[0]) == peer.callback:
                        return peer, client
        return None, None

    async def get_client(self, client_id):
        peer, client = self.client_peer(client_id)
        if transport.get(None) not in (None, peer):
            return None
        return client

    async def authorize(self, client, params: AuthorizationParams):
        peer, _ = self.client_peer(client.client_id)
        if (not peer or not params.state or len(params.state) > 512
                or not re.fullmatch(r"[\w-]{43}", params.code_challenge, re.ASCII)
                or not params.redirect_uri_provided_explicitly
                or params.resource != self.resource or not (
                    set(params.scopes or []) == set(SCOPES) or
                    (params.scopes == ["workspace"] and "workspace" in self.supported_scopes))):
            raise AuthorizeError("invalid_request")
        flow = secrets.token_urlsafe(32)
        with self.db() as db:
            changed = db.execute(
                "UPDATE consent SET client=?,params=?,flow=? WHERE actor=? AND flow IS NULL "
                "AND expires>? AND actor IN (SELECT actor FROM applications WHERE status='approved')",
                (client.client_id, params.model_dump_json(), digest(flow), peer.name, time.time()),
            ).rowcount
        if not changed:
            raise AuthorizeError("access_denied")
        return self.origin + "/consent?" + urlencode({"flow": flow})

    async def consent(self, request: Request):
        flow = digest(request.query_params.get("flow", ""))
        cookie = "stock_consent"
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM consent WHERE flow=? AND client IS NOT NULL AND code IS NULL AND expires>? AND actor IN "
                "(SELECT actor FROM applications WHERE status='approved')", (flow, time.time())
            ).fetchone()
            if not row:
                return PlainTextResponse("请求失效，请重新连接。", 400)
            browser = request.cookies.get(cookie, "")
            if request.method == "GET" and not row["browser"]:
                browser = secrets.token_urlsafe(32)
                phrase = secrets.token_hex(5)
                db.execute("UPDATE consent SET browser=?,phrase=? WHERE flow=?",
                           (digest(browser), phrase, flow))
                page = HTMLResponse(
                    '<!doctype html><html lang="zh"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<title>连接股票助理</title><h1>连接股票助理</h1>'
                    f'<p>{self.notice}</p>'
                    '<p>仅在本人发起的原会话中发送以下命令。请勿转发。</p>'
                    f'<pre>{self.command_prefix}确认连接 {phrase}</pre>'
                    '<form method="post"><button>已在原会话确认，同意连接</button></form></html>'
                )
                page.set_cookie(cookie, browser, httponly=True, samesite="strict", max_age=300,
                                path="/consent")
                return page
            if (request.method != "POST" or request.headers.get("origin") != self.origin
                    or row["browser"] != digest(browser) or not row["confirmed"]):
                return PlainTextResponse("请先在原会话确认，再返回原页面。", 403)
            response = RedirectResponse(self.callback_url(db, row), status_code=303)
            response.delete_cookie(cookie, path="/consent")
            return response

    def callback_url(self, db, row):
        params = AuthorizationParams.model_validate_json(row["params"])
        code = secrets.token_urlsafe(32)
        db.execute("UPDATE consent SET code=?,expires=? WHERE flow=?", (digest(code), time.time()+60, row["flow"]))
        return str(params.redirect_uri) + "?" + urlencode(
            {"code": code, "state": params.state, "iss": self.origin})

    async def load_authorization_code(self, client, authorization_code):
        with self.db() as db:
            row = db.execute("SELECT * FROM consent WHERE code=? AND client=? AND actor=?",
                             (digest(authorization_code), client.client_id, transport.get().name)).fetchone()
        if row:
            params = AuthorizationParams.model_validate_json(row["params"])
            return AuthorizationCode(code=authorization_code, client_id=client.client_id,
                                     expires_at=row["expires"], **params.model_dump(exclude={"state"}))

    @staticmethod
    def family_scopes(db, actor, family):
        row = db.execute("SELECT 1 FROM workspace_grants WHERE actor=? AND family=?", (actor, family)).fetchone()
        return ["workspace"] if row else SCOPES

    def issue(self, db, client, family, deadline):
        name = transport.get().name
        if not db.execute("SELECT 1 FROM applications WHERE actor=? AND status='approved'",
                          (name,)).fetchone():
            return None
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.execute("INSERT OR REPLACE INTO grants VALUES(?,?,?,?,?,?,?)",
                   (name, client.client_id, family, digest(access), int(time.time()) + 900,
                    digest(refresh), deadline))
        return OAuthToken(access_token=access, refresh_token=refresh, token_type="Bearer",
                          expires_in=900, scope=" ".join(self.family_scopes(db, name, family)))

    async def exchange_authorization_code(self, client, authorization_code):
        with self.db() as db:
            if db.execute("DELETE FROM consent WHERE code=? AND client=? AND actor=? AND expires>?",
                          (digest(authorization_code.code), client.client_id, transport.get().name,
                           time.time())).rowcount:
                family = secrets.token_hex(16)
                if authorization_code.scopes == ["workspace"] and "workspace" in self.supported_scopes:
                    db.execute("INSERT OR REPLACE INTO workspace_grants VALUES(?,?)",
                               (transport.get().name, family))
                result = self.issue(db, client, family, int(time.time()) + 7*86400)
                if result:
                    return result
        raise TokenError("invalid_grant")

    async def load_refresh_token(self, client, refresh_token):
        token = digest(refresh_token)
        with self.db() as db:
            row = db.execute("SELECT * FROM grants WHERE refresh=? AND client=? AND actor=?",
                             (token, client.client_id, transport.get().name)).fetchone()
            if not row:
                self.revoke_replayed(db, client, token)
                return None
            scopes = self.family_scopes(db, row["actor"], row["family"])
            return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=scopes,
                                expires_at=row["deadline"], resource=self.resource)

    def revoke_replayed(self, db, client, token):
        db.execute("DELETE FROM grants WHERE actor=? AND client=? AND family IN "
                   "(SELECT family FROM used_refresh WHERE token=?)",
                   (transport.get().name, client.client_id, token))

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        if set(scopes) != set(refresh_token.scopes) or not set(scopes) <= set(self.supported_scopes):
            raise TokenError("invalid_scope")
        token = digest(refresh_token.token)
        with self.db() as db:
            db.execute("DELETE FROM used_refresh WHERE deadline<=?", (time.time(),))
            row = db.execute("SELECT * FROM grants WHERE actor=? AND client=? AND refresh=? AND deadline>?",
                             (transport.get().name, client.client_id, token, time.time())).fetchone()
            if row:
                if set(scopes) != set(self.family_scopes(db, row["actor"], row["family"])):
                    raise TokenError("invalid_scope")
                db.execute("INSERT INTO used_refresh VALUES(?,?,?)", (token, row["family"], row["deadline"]))
                result = self.issue(db, client, row["family"], row["deadline"])
                if result:
                    return result
            self.revoke_replayed(db, client, token)
        raise TokenError("invalid_grant")

    def workspace_for(self, uid: str) -> Workspace | None:
        if re.fullmatch("[0-9a-f]{32}", uid):
            root = self.root / self.users_directory / uid
            if not root.is_symlink() and not root.parent.is_symlink():
                return Workspace(root, uid)
        return None

    def check_connection(self):
        ws = transport.get()
        with self.db() as db:
            if not db.execute(
                "INSERT OR REPLACE INTO verified SELECT actor,family FROM grants "
                "WHERE actor=? AND access=? AND expires>?",
                (ws.name, access_proof.get(), time.time())
            ).rowcount:
                raise ValueError("连接已失效")

    def resolve(self, name: str, token: str) -> Workspace | None:
        return self.resolve_proof(name, digest(token))

    def resolve_proof(self, name: str, proof: str) -> Workspace | None:
        with self.db() as db:
            row = db.execute(
                "SELECT a.uid FROM grants g JOIN applications a USING(actor) WHERE g.actor=? "
                "AND g.access=? AND g.expires>? AND g.deadline>? AND a.status='approved'",
                (name, proof, time.time(), time.time()),
            ).fetchone()
        return self.workspace_for(row["uid"]) if row else None
