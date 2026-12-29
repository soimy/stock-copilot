"""Authenticated Weixin requesters share the stock MCP registry, never a workspace."""

import os
import re
import secrets
import stat
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Annotated

from mcp.server.auth.provider import AuthorizationParams
from pydantic import BaseModel, Field, StrictBool, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..auth import AuthError, ToolAccess, Workspace, bind_workspace
from ..ledger_db import LedgerDatabase
from ..sync.oauth import broker_auth
from ..sync.tzzb_adapter import sync_portfolio
from ..mcp_server import mcp
from . import watch
from .admission import Peer, WeixinSettings, digest
from .mobile_ledger import (
    VERBS, MobileConfig, MobileLedger, broker_files, differences, ledger_status, may_enroll, renewal_baseline,
)
from .provider import SCOPES, Provider
from .server import oauth_app
from .weixin import Message, Source, WeixinInvites, weixin_actor

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


PUBLIC = frozenset({"copilot_get_flash", "copilot_get_stock_dossiers", "copilot_get_intraday_pulse"})
GUEST = PUBLIC | {"copilot_connection", "copilot_web_search", "copilot_fetch_url"}
EXPIRED = "授权或确认已失效，请重新发起。"


class PublicQuery(Source):
    name: str
    arguments: dict


def safe_root(base):
    return not (base.parent.is_symlink() or base.is_symlink() or any((base / path).is_symlink() for path in
                ("memory.sqlite3", "memory", "memory/theses", "memory/journal", "memory/.write.lock")))


class FriendPeer(Peer):
    name: str = Field(pattern=r"^wx:[a-f0-9]{64}$")


class ChannelKeys(BaseModel, extra="forbid", frozen=True):
    bridge_sha256: Hash = Field(repr=False)
    transport_sha256: Hash = Field(repr=False)


class RouteKeys(ChannelKeys):
    account_sha256: Hash
    sender_sha256: Hash

    @property
    def actor(self):
        return weixin_actor(self.account_sha256, self.sender_sha256)


class Contacts(BaseModel, extra="forbid", frozen=True):
    enrollment_sha256: Hash = Field(repr=False)
    channels: tuple[ChannelKeys, ...] = Field(min_length=1, max_length=31)


class InvestorSettings(RouteKeys):
    contacts: Contacts | None = None
    invites_sha256: Hash | None = Field(default=None, repr=False)
    friends: tuple[RouteKeys, ...] = Field(default=(), max_length=31)
    gateway_port: int = Field(ge=1024, le=65535)
    mobile: MobileConfig | None = Field(default=None, repr=False)
    trial_workspace: StrictBool = False

    @model_validator(mode="after")
    def separate_keys(self):
        routes = (self, *self.friends)
        if self.trial_workspace and (not self.mobile or self.mobile.verify_only or self.friends or self.invites_sha256):
            raise ValueError("测试账本仅限已登记本人的首次接入，不可启用好友或仅验证模式")
        if self.friends and not self.invites_sha256:
            raise ValueError("好友路由必须启用独立审批")
        if (len({r.account_sha256 for r in routes}) != len(routes) or
                len({r.sender_sha256 for r in routes}) != len(routes)):
            raise ValueError("禁止重复登记机器人或发件人")
        keys = [k for r in routes for k in (r.bridge_sha256, r.transport_sha256)]
        if self.contacts:
            if self.invites_sha256 or self.friends or self.trial_workspace:
                raise ValueError("已添加好友接入不能混用邀请审批或本人测试目录")
            keys.append(self.contacts.enrollment_sha256)
            keys.extend(k for r in self.contacts.channels for k in (r.bridge_sha256, r.transport_sha256))
        if self.invites_sha256:
            keys.append(self.invites_sha256)
        if self.mobile:
            if self.mobile.client_id == "stock-copilot-drill-v1":
                raise ValueError("演练配置不能用于真实投资服务")
            keys.append(digest(self.mobile.secret))
        if len(set(keys)) != len(keys):
            raise ValueError("禁止复用传输凭证")
        return self

    @property
    def actor(self):
        # Preserve the original owner's actor, workspace and OAuth binding fingerprint.
        return "wx-" + digest(self.account_sha256 + self.sender_sha256)[:28]

    @property
    def peers(self):
        return [(Peer if route is self else FriendPeer)(
            name=route.actor, role="user", bot_sha256=route.bridge_sha256,
            transport_sha256=route.transport_sha256, gateway_port=self.gateway_port)
            for route in (self, *self.friends)]

    @classmethod
    def load(cls, filename):
        try:
            path = Path(filename)
            settings = cls.model_validate_json(path.read_bytes())
            if settings.mobile or settings.contacts:
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid()):
                    raise AuthError("含手机接入凭证的配置必须是当前用户的私有文件")
            return settings
        except (ValueError, OSError):
            raise AuthError("无法读取微信投资用户配置") from None


class InvestorInvites(WeixinInvites):
    consent = "weixin-friend-v1"
    approved_text = "已通过。请在助理私聊发「投资接入」。已连接可发「初始化进度」。"
    disclosure = ("申请将发给邀请人。通过后须本人连接助理，另行授权同花顺只读查询。"
                  "确认账户后才保存授权和账本。可撤回申请或解绑助理。")

    async def disabled(self, actor):
        if ledger := self.admission.ledgers.get(actor):
            await ledger.cancel()


class Investor(Provider):
    directory = "openclaw-investor"
    notice = ("连接后，助理可只读访问你的账本和投资记忆，不会下单。"
              "微信只显示脱敏核对信息。同花顺需另行授权。")

    @property
    def supported_scopes(self):
        return SCOPES + ["workspace"] if self.settings.contacts else SCOPES

    def bind_peers(self):
        settings = self.settings
        if settings.trial_workspace:
            # Keep the authenticated user and isolate only the trial data.
            self.users_directory = "trial-users"
        self.routes = (settings, *settings.friends)
        self.ledgers = {route.actor: MobileLedger(self, route.actor) for route in self.routes}
        self.invites = None
        if settings.invites_sha256:
            self.invites = InvestorInvites(self, WeixinSettings(
                bridge_sha256=settings.invites_sha256, admin_account_sha256=settings.account_sha256,
                admin_sender_sha256=settings.sender_sha256))
        # Provision only the original owner. A friend's transport alone grants no consent.
        actor = settings.actor
        with self.db() as db:
            if self.invites and db.execute("SELECT 1 FROM wx_admin WHERE owner<>?",
                                           (self.invites.owner,)).fetchone():
                raise AuthError("管理员变更，停止好友接入")
            db.execute("""INSERT INTO applications(ref,actor,status,created,consent,reviewer,uid)
                SELECT ?,?,'approved',?,'weixin-investor-v1','local-operator',?
                WHERE NOT EXISTS (SELECT 1 FROM applications WHERE actor=?)""",
                       (secrets.token_hex(6), actor, int(time.time()), secrets.token_hex(16), actor))
        if settings.contacts:
            with self.db() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS wx_contacts(
                    actor TEXT PRIMARY KEY, account TEXT, sender TEXT UNIQUE, bridge TEXT UNIQUE, transport TEXT UNIQUE)""")
                if db.execute("""SELECT 1 FROM applications LEFT JOIN wx_contacts USING(actor)
                        WHERE actor<>? AND status IN ('approved','pending') AND bridge IS NULL""", (actor,)).fetchone():
                    raise AuthError("请先核对旧版好友与待审申请")
                for a, s, b, t in db.execute("SELECT account,sender,bridge,transport FROM wx_contacts"):
                    if not any((k.bridge_sha256, k.transport_sha256) == (b, t) for k in settings.contacts.channels):
                        raise AuthError("请保留已分配的好友连接凭证对")
                    self.add_contact(RouteKeys(account_sha256=a, sender_sha256=s, bridge_sha256=b, transport_sha256=t))
        super().bind_peers()

    @property
    def peers(self):
        if not self.settings.contacts:
            return super().peers
        return self.settings.peers + [FriendPeer(name=r.actor, role="user", bot_sha256=r.bridge_sha256,
            transport_sha256=r.transport_sha256, gateway_port=self.settings.gateway_port) for r in self.routes[1:]]

    def add_contact(self, route):
        self.routes += (route,)
        self.ledgers[route.actor] = MobileLedger(self, route.actor)

    def gateway_request(self, request):
        keys = request.headers.getlist("authorization")
        return (self.settings.contacts and "origin" not in request.headers and len(keys) == 1
                and keys[0].startswith("Bearer ") and len(keys[0][7:]) >= 32
                and secrets.compare_digest(digest(keys[0][7:]), self.settings.contacts.enrollment_sha256))

    async def public(self, request):
        """The paired gateway can query public feeds before any user or grant exists."""
        if not self.gateway_request(request):
            return JSONResponse({}, 401)
        try:
            query = PublicQuery.model_validate_json(await request.body())
            if query.name not in GUEST:
                return JSONResponse({}, 403)
            uid = digest(digest(query.account) + digest(query.sender))
            cache = self.root / "public-cache" / uid

            def status():
                return {"connection_state": "needs_workspace", "broker_available": bool(
                    self.settings.mobile and not self.settings.mobile.verify_only)}

            def valid():
                return not (cache.is_symlink() or cache.parent.is_symlink() or (cache / "search_cache").is_symlink())

            access = ToolAccess(GUEST, valid, status, cache, None, nullcontext,
                                self.root / "connection-preferences" / (uid + ".json"))
            with bind_workspace(lambda: Workspace(cache, uid), access=access):
                result = await mcp.call_tool(query.name, query.arguments)
            if not result.is_error:
                return JSONResponse(result.structured_content)
        except Exception:
            pass
        return JSONResponse({}, 400)

    async def contact(self, request):
        if not self.gateway_request(request):
            return JSONResponse({}, 401)
        try:
            source = Source.model_validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        config = self.settings.contacts
        account, sender = digest(source.account), digest(source.sender)
        if request.url.query not in ("", "lookup=workspace"):
            return JSONResponse({}, 400)
        actor = weixin_actor(account, sender)
        if sender == self.settings.sender_sha256:
            return JSONResponse({}, 403)
        with self.db() as db:
            row = db.execute("""SELECT actor,bridge,status FROM wx_contacts JOIN applications USING(actor)
                WHERE sender=?""", (sender,)).fetchone()
            if row:
                if row["actor"] != actor or row["status"] != "approved":
                    return JSONResponse({}, 403)
                return JSONResponse({"bridge": row["bridge"]})
            if db.execute("SELECT 1 FROM applications WHERE actor=?", (actor,)).fetchone():
                return JSONResponse({}, 403)
            if request.url.query:
                return JSONResponse({})
            used = {r[0] for r in db.execute("SELECT bridge FROM wx_contacts")}
            channel = next((r for r in config.channels if r.bridge_sha256 not in used), None)
            if not channel:
                return JSONResponse({}, 409)
            route = RouteKeys(account_sha256=account, sender_sha256=sender, **channel.model_dump())
            db.execute("INSERT INTO wx_contacts VALUES(?,?,?,?,?)",
                       (actor, account, sender, route.bridge_sha256, route.transport_sha256))
            db.execute("INSERT INTO applications VALUES(?,?,'approved',?,'weixin-contact-v1','gateway',?)",
                       (secrets.token_hex(6), actor, int(time.time()), secrets.token_hex(16)))
        self.add_contact(route)
        super().bind_peers()
        return JSONResponse({"bridge": route.bridge_sha256})

    def ledger_text(self, text):
        return "【独立测试账本】" + text if self.settings.trial_workspace else text

    def trusted(self, request):
        auth = request.headers.getlist("authorization")
        if ("origin" not in request.headers and len(auth) == 1 and auth[0].startswith("Bearer ")
                and len(auth[0][7:]) >= 32):
            key = digest(auth[0][7:])
            return next((r for r in self.routes if secrets.compare_digest(key, r.bridge_sha256)), None)

    async def consent(self, request):
        # Only the original, in-flight DM handler receives the native authorization redirect.
        if request.method != "POST" or not (route := self.trusted(request)):
            return JSONResponse({}, 401)
        flow = digest(request.query_params.get("flow", ""))
        attempt = digest(request.headers.get("x-stock-attempt", ""))
        phrase = secrets.token_hex(4)
        with self.db() as db:
            changed = db.execute(
                "UPDATE consent SET phrase=? WHERE actor=? AND flow=? AND browser=? AND phrase IS NULL "
                "AND client IS NOT NULL AND code IS NULL AND expires>unixepoch()",
                (phrase, route.actor, flow, attempt)).rowcount
            if changed:
                params = db.execute("SELECT params FROM consent WHERE actor=?", (route.actor,)).fetchone()
                full = AuthorizationParams.model_validate_json(params[0]).scopes == ["workspace"]
        if not changed:
            return JSONResponse({}, 403)
        notice = ("连接你的独立 Stock-Copilot 工作区后，助理可以使用全部投资工具，"
                  "包括读写投资记忆、管理盯盘计划及复盘。已授权同花顺只读账本还可查询持仓和流水。相关数据会交给模型处理。"
                  "不会向券商下单。可随时断开连接。" if full else self.notice)
        if request.headers.get("x-stock-guided") == "1":
            return JSONResponse({"text": notice + "\n同意连接请在 5 分钟内回复「确认」，或回复「取消」。",
                                 "connectAction": phrase})
        return JSONResponse({"text": f"{notice}\n可发「取消连接」。同意请在 5 分钟内单独发送最后一行。\n确认连接 {phrase}"})

    async def direct(self, request):
        route = self.trusted(request)
        if not route:
            if self.invites:
                return await self.invites.endpoint(request)
            return JSONResponse({}, 401)
        try:
            message = Message.model_validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        if (digest(message.account) != route.account_sha256 or
                digest(message.sender) != route.sender_sha256):
            return JSONResponse({}, 403)
        ledger = self.ledgers[route.actor]
        proofs = request.headers.getlist("x-stock-access-sha256")
        proof = proofs[0] if len(proofs) == 1 else ""
        guided = request.headers.get("x-stock-guided") == "1"
        result = await run_in_threadpool(self.receive, route.actor, message, proof, guided)
        if "review" in result:
            result = await run_in_threadpool(self.review, route.actor, proof, *result["review"])
        if "ledger" in result:
            reply = await ledger.command(*result["ledger"], proof, guided)
            result = reply if isinstance(reply, dict) else {"text": reply}
            result["text"] = self.ledger_text(result["text"])
        if result.pop("unlinked", False) or (
                message.text.strip() == "准备好了" and ("connect" in result or result.get("connected"))):
            await ledger.cancel()
        return JSONResponse(result)

    def receive(self, actor, message, proof="", guided=False):
        now = int(time.time())
        with self.db() as db:
            row = db.execute("SELECT * FROM applications WHERE actor=? AND status='approved'",
                             (actor,)).fetchone()
            if not row or abs(now - message.timestamp) > 60:
                return {"text": "用户未开通或消息已过期。"}
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,'direct',NULL)",
                              (actor, digest(message.event), now)).rowcount:
                return {"text": "消息已处理，无需重复发送。"}
            verb, _, ref = message.text.strip().partition(" ")
            if verb == "准备好了" and not ref:
                if db.execute("SELECT 1 FROM grants JOIN verified USING(actor,family) "
                              "WHERE actor=? AND deadline>unixepoch()", (actor,)).fetchone():
                    return {"connected": True}
                verb = "投资接入"
            if verb == "投资接入" and not ref:
                self.approved(db, row, "连接", "", now)
                attempt = secrets.token_urlsafe(32)
                db.execute("UPDATE consent SET browser=? WHERE actor=?", (digest(attempt), actor))
                return {"connect": attempt}
            if guided and verb in watch.VERBS:
                return watch.consent(self, db, actor, proof, verb, ref)
            if guided and verb in {"核对变更", "确认变更", "取消变更"}:
                session = self.ledgers[actor].session(db, proof)
                if session and self.family_scopes(db, actor, session[1]) == ["workspace"]:
                    return {"review": (session, verb, ref)}
                return {"text": EXPIRED}
            if verb in VERBS:
                return {"ledger": (verb, ref.strip())}
            if verb == "确认连接":
                grant = db.execute("SELECT * FROM consent WHERE actor=? AND phrase=? AND expires>? "
                                   "AND client IS NOT NULL AND code IS NULL AND confirmed=0",
                                   (actor, ref.strip(), now)).fetchone()
                if not grant:
                    return {"text": "确认无效或已过期，请重新申请接入。"}
                db.execute("UPDATE consent SET confirmed=1 WHERE actor=?", (actor,))
                return {"callback": self.callback_url(db, grant)}
            if verb in {"取消连接", "解绑", "确认解绑"}:
                active = watch.current(db, actor) if guided and self.settings.contacts and verb == "确认解绑" else None
                kind, _, text = self.approved(db, row, verb, ref.strip(), now)
                if kind == "unlink" and active:
                    return {"text": text, "unlinked": True, "retiredWatch": active["version"]}
                if guided and kind == "unlink_prompt":
                    return {"text": "将断开整个工作区连接，保留账本及记忆。同花顺授权由你在官方页面管理。"
                            "请在两分钟内回复「确认」或「取消」。", "unlinkAction": text.split()[-1]}
                return {"text": text.replace("/stock ", ""), "unlinked": kind == "unlink"}
            return {"text": "可以申请连接你的独立投资工作区。"}

    def review(self, actor, proof, session, verb, ref):
        """Only the trusted host receives and returns the one-use confirmation."""
        ws, family = session
        try:
            with self.db() as db:
                if (self.ledgers[actor].session(db, proof) != session
                        or not broker_files(ws)):
                    return {"text": EXPIRED}
                store = LedgerDatabase(ws.db_path)
                report = store.sync_status()
                token = report.get("confirmation_token")
                if not token:
                    return {"text": "当前没有待核对的账户变更。"}
                action = secrets.token_hex(12) if verb == "核对变更" else ref
                flow = "accounts:" + digest(family + ":" + token + ":" + action)
                if verb == "核对变更" and not ref:
                    db.execute("INSERT OR REPLACE INTO consent(actor,expires,flow) VALUES(?,unixepoch()+300,?)",
                               (actor, flow))
                    return {"text": differences(report) +
                            "\n请核对后在 5 分钟内回复「确认」重新同步，或回复「取消」。", "changeAction": action}
                if verb == "取消变更":
                    db.execute("DELETE FROM consent WHERE actor=? AND flow LIKE 'accounts:%'", (actor,))
                    return {"text": "已取消，保留原快照。"}
                if verb != "确认变更" or not ref:
                    return {"text": EXPIRED}
                prompt = db.execute("DELETE FROM consent WHERE actor=? AND flow=? AND expires>unixepoch() "
                                    "RETURNING expires", (actor, flow)).fetchone()
                if not prompt:
                    return {"text": EXPIRED}
            access = self.access_for(ws, actor, proof, deadline=prompt[0])
            if access.tools is not None:
                return {"text": EXPIRED}
            with bind_workspace(lambda: ws, access=access):
                sync_portfolio(store, confirm_accounts=token)
            return {"text": "已按核对结果重新同步，请查看最新账本及券商更新时间。"}
        except Exception:
            return {"text": "本次核对未完成，保留原快照。请重新核对账户。"}

    def access_for(self, ws, actor, proof, *, deadline=None, watch_version=None, review=False):
        service, settings = self, self.settings
        cache = service.root / "market-cache" / ws.user_id
        memory = service.root / "memory-users" / ws.user_id

        def state(db):
            if watch_version:
                row = watch.current(db, actor)
                if not row or row["uid"] != ws.user_id or row["version"] != watch_version:
                    return None
            else:
                row = db.execute(
                    "SELECT family FROM grants JOIN applications USING(actor) "
                    "WHERE actor=? AND uid=? AND access=? AND status='approved' "
                    "AND expires>unixepoch() AND deadline>unixepoch()", (actor, ws.user_id, proof)).fetchone()
            if deadline and time.time() >= deadline:
                return None
            if not row or service.workspace_for(ws.user_id) != ws or cache.is_symlink() or cache.parent.is_symlink():
                return None
            connected = service.family_scopes(db, actor, row["family"]) == ["workspace"]
            if connected and (not safe_root(memory) or any((ws.root / f).is_symlink() for f in
                    ("tzzb.json", "tzzb.lock", ws.db_path.name, ws.db_path.name + "-wal", ws.db_path.name + "-shm",
                     ws.db_path.name + "-journal", "market_cache", "search_cache"))):
                return None
            return connected

        with service.db() as db:
            initial = state(db)

        def valid():
            with service.db() as db:
                return initial is not None and initial == state(db)

        @contextmanager
        def write_guard():
            # Hold the authorization lock only over the local commit.
            with service.db() as db:
                def verify():
                    if not initial or state(db) != initial:
                        raise AuthError("工作区连接已失效")
                verify()
                yield verify

        connected = bool(initial)

        def status():
            service.check_connection()
            auth = broker_auth(ws.root / "tzzb.json") if connected else None
            ready = auth in ("saved", "refresh_pending") and broker_files(ws)
            mobile = settings.mobile and not settings.mobile.verify_only
            available = bool(mobile and may_enroll(ws))
            state = "needs_workspace"
            if ready:
                state = "ready"
            elif connected:
                state = "needs_broker" if available else "unavailable"
                if auth == "needs_reauthorization" and broker_files(ws):
                    state = auth
                    available = bool(mobile and settings.contacts and renewal_baseline(ws))
                if available:
                    state = self.ledgers[actor].progress(ws, proof) or state
            return {"mode": ws.mode, "environment": "weixin", "connected": True, "connection_state": state,
                    "workspace_access": connected, "ready": ready,
                    "broker_available": ready or available, "broker_auth": auth,
                    "text": service.ledger_text("独立投资工作区已连接。" + ledger_status(ws, settings.mobile, auth))}

        if watch_version:
            if not connected:
                raise AuthError("自动盯盘委托失效")
            return ToolAccess(frozenset({"copilot_scan_watchlist", "copilot_get_watch_events"}),
                              valid, dict, cache, memory if review else None, write_guard,
                              service.root / "connection-preferences" / (ws.user_id + ".json"))
        public = PUBLIC | {"copilot_status", "copilot_connection"}
        route = next(r for r in self.routes if r.actor == actor)
        key = digest(route.account_sha256 + route.sender_sha256)
        return ToolAccess(None if connected else public, valid, status, cache, memory if connected else None,
                          write_guard, service.root / "connection-preferences" / (key + ".json"),
                          (lambda: watch.status(service, actor)) if connected and settings.contacts else None)


def create_investor_app(settings: InvestorSettings, port: int):
    service = Investor(settings, f"http://127.0.0.1:{port}")
    endpoints = [Route("/weixin", service.direct, methods=["POST"])]
    if settings.contacts:
        endpoints.append(Route("/weixin/watch", watch.WatchHost(service).endpoint, methods=["POST"]))
        endpoints.append(Route("/weixin/contact", service.contact, methods=["POST"]))
        endpoints.append(Route("/weixin/public", service.public, methods=["POST"]))
    return oauth_app(service, mcp, endpoints, access_for=service.access_for)
