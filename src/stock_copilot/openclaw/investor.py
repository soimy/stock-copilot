"""Weixin owner and independently approved investors. No personal or lab fallback."""

import os
import secrets
import stat
import time
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field, StrictBool, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..auth import AuthError, workspace
from .admission import Peer, WeixinSettings, digest
from .mobile_ledger import VERBS, MobileConfig, MobileLedger, ledger_status
from .provider import Provider
from .server import oauth_app
from .weixin import Message, WeixinInvites, weixin_actor

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class FriendPeer(Peer):
    name: str = Field(pattern=r"^wx:[a-f0-9]{64}$")


class InviteSlot(BaseModel, extra="forbid", frozen=True):
    bridge_sha256: Hash = Field(repr=False)
    transport_sha256: Hash = Field(repr=False)


class RouteKeys(InviteSlot):
    account_sha256: Hash
    sender_sha256: Hash

    @property
    def actor(self):
        return weixin_actor(self.account_sha256, self.sender_sha256)


class InvestorSettings(RouteKeys):
    invites_sha256: Hash | None = Field(default=None, repr=False)
    friends: tuple[RouteKeys, ...] = Field(default=(), max_length=31)
    qr_slots: tuple[InviteSlot, ...] = Field(default=(), max_length=31)
    gateway_port: int = Field(ge=1024, le=65535)
    mobile: MobileConfig | None = Field(default=None, repr=False)
    trial_workspace: StrictBool = False

    @model_validator(mode="after")
    def separate_keys(self):
        routes = (self, *self.friends)
        if self.qr_slots and (not self.invites_sha256 or self.friends or not self.mobile or self.mobile.verify_only):
            raise ValueError("扫码邀请需独立邀请凭证和手机授权，不能混用预登记好友")
        if self.trial_workspace and (not self.mobile or self.mobile.verify_only or self.friends or self.invites_sha256):
            raise ValueError("测试账本仅限已登记本人的首次接入，不可启用好友或仅验证模式")
        if self.friends and not self.invites_sha256:
            raise ValueError("好友路由必须启用独立审批")
        if (len({r.account_sha256 for r in routes}) != len(routes) or
                len({r.sender_sha256 for r in routes}) != len(routes)):
            raise ValueError("禁止重复登记机器人或发件人")
        keys = [k for r in (*routes, *self.qr_slots) for k in (r.bridge_sha256, r.transport_sha256)]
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
            if settings.mobile:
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

    def admin(self, db, words, now):
        if not self.admission.slots:
            return super().admin(db, words, now)
        if words and words[0] in {"通过", "拒绝"}:
            return {"text": "当前仅支持一次性扫码邀请。"}
        result = super().admin(db, words, now)
        if "start" in result:
            ref = db.execute("SELECT ref FROM wx_invites WHERE session_hash=?",
                             (digest(result["start"]["session"]),)).fetchone()[0]
            db.execute("""DELETE FROM wx_slots WHERE ref IN
                (SELECT ref FROM wx_invites WHERE expires<=? AND actor IS NULL)""", (now,))
            used = {r[0] for r in db.execute("SELECT bridge FROM wx_slots")}
            slot = next((s for s in self.admission.slots if s.bridge_sha256 not in used), None)
            if not slot:
                db.execute("DELETE FROM wx_invites WHERE ref=?", (ref,))
                return {"text": "邀请名额已满，请等旧码过期或联系部署者。"}
            db.execute("INSERT INTO wx_slots VALUES(?,?,?)", (slot.bridge_sha256, slot.transport_sha256, ref))
            result["text"] = (f"请私发这张二维码。5 分钟内，首位完成微信绑定的人可用。请勿发群。\n"
                              f"取消邀请 {ref}\n重发 {ref}\n停用 {ref}")
        return result

    def bound(self, db, ref, actor, now):
        if not self.admission.slots:
            return super().bound(db, ref, actor, now)
        row = db.execute("SELECT bridge,transport FROM wx_slots WHERE ref=?", (ref,)).fetchone()
        if not row or not any((s.bridge_sha256, s.transport_sha256) == tuple(row) for s in self.admission.slots):
            db.execute("UPDATE wx_invites SET expires=0 WHERE ref=?", (ref,))
            return {"bound": False}
        # The first verified binding grants admission only. Both OAuth consents are still required.
        db.execute("INSERT INTO applications VALUES(?,?,'approved',?,?,?,?)",
                   (ref, actor, now, self.consent, self.owner, secrets.token_hex(16)))
        return {"bound": True, "slot": row["bridge"]}

    def applicant(self, db, actor, words, now):
        if self.admission.slots:
            return "请使用邀请人私发的微信二维码。"
        return super().applicant(db, actor, words, now)


class Investor(Provider):
    directory = "openclaw-investor"
    notice = ("连接后，助理可只读访问你的账本和投资记忆，不会下单。"
              "微信只显示脱敏核对信息。同花顺需另行授权。")

    def bind_peers(self):
        settings = self.settings
        self.slots = settings.qr_slots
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
        if self.slots:
            with self.db() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS wx_slots(
                    bridge TEXT PRIMARY KEY, transport TEXT UNIQUE, ref TEXT UNIQUE)""")
                db.execute("""DELETE FROM wx_slots WHERE ref IN
                    (SELECT ref FROM wx_invites WHERE expires<=unixepoch() AND actor IS NULL)""")
                reserved = set(map(tuple, db.execute("SELECT bridge,transport FROM wx_slots")))
                if not reserved.issubset({(s.bridge_sha256, s.transport_sha256) for s in self.slots}):
                    raise AuthError("请保留已签发的邀请凭证对")
                if db.execute("""SELECT 1 FROM applications LEFT JOIN wx_slots USING(ref)
                        WHERE actor<>? AND status IN ('approved','pending') AND bridge IS NULL""",
                              (settings.actor,)).fetchone():
                    raise AuthError("已有好友或待审申请，请先完成迁移或使用独立邀请服务")
            self.load_invited()
        else:
            super().bind_peers()

    def load_invited(self):
        with self.db() as db:
            rows = db.execute("""SELECT bridge,transport,account,sender FROM wx_slots
                JOIN wx_invites USING(ref) JOIN applications USING(ref)
                WHERE owner=? AND status='approved' AND wx_invites.actor=applications.actor""",
                              (self.invites.owner,)).fetchall()
        keys = {s.bridge_sha256: s.transport_sha256 for s in self.slots}
        friends = tuple(RouteKeys(account_sha256=a, sender_sha256=s, bridge_sha256=b, transport_sha256=t)
                        for b, t, a, s in rows if keys.get(b) == t)
        self.settings = self.settings.model_copy(update={"friends": friends, "qr_slots": ()})
        self.routes = (self.settings, *friends)
        for route in friends:
            if route.actor not in self.ledgers:
                self.ledgers[route.actor] = MobileLedger(self, route.actor)
        super().bind_peers()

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
        if not changed:
            return JSONResponse({}, 403)
        return JSONResponse({"text": f"{self.notice}\n可发「取消连接」。同意请在 5 分钟内单独发送最后一行。\n确认连接 {phrase}"})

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
        if self.slots and route.actor == self.settings.actor and message.text.strip().split(" ", 1)[0] in {
                "投资接入", "确认连接", "授权账本", "核对授权", "确认账本"}:
            return JSONResponse({"text": "仅限受邀微信接入。请使用邀请人私发的二维码。"})
        result = await run_in_threadpool(self.receive, route.actor, message)
        if "ledger" in result:
            proofs = request.headers.getlist("x-stock-access-sha256")
            proof = proofs[0] if len(proofs) == 1 else ""
            result = {"text": self.ledger_text(await ledger.command(*result["ledger"], proof))}
        if result.pop("unlinked", False):
            await ledger.cancel()
        return JSONResponse(result)

    def receive(self, actor, message):
        now = int(time.time())
        with self.db() as db:
            row = db.execute("SELECT * FROM applications WHERE actor=? AND status='approved'",
                             (actor,)).fetchone()
            if not row or abs(now - message.timestamp) > 60:
                return {"text": "用户未开通或消息已过期。"}
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,'direct',NULL)",
                              (actor, digest(message.event), now)).rowcount:
                return {"text": "消息已处理，请发「账本进度」。"}
            verb, _, ref = message.text.strip().partition(" ")
            if verb == "投资接入" and not ref:
                self.approved(db, row, "连接", "", now)
                attempt = secrets.token_urlsafe(32)
                db.execute("UPDATE consent SET browser=? WHERE actor=?", (digest(attempt), actor))
                return {"connect": attempt}
            if verb in VERBS:
                return {"ledger": (verb, ref.strip())}
            if verb == "确认连接":
                grant = db.execute("SELECT * FROM consent WHERE actor=? AND phrase=? AND expires>? "
                                   "AND client IS NOT NULL AND code IS NULL AND confirmed=0",
                                   (actor, ref.strip(), now)).fetchone()
                if not grant:
                    return {"text": "确认无效或已过期，请重新发「投资接入」。"}
                db.execute("UPDATE consent SET confirmed=1 WHERE actor=?", (actor,))
                return {"callback": self.callback_url(db, grant)}
            if verb in {"取消连接", "解绑", "确认解绑"}:
                kind, _, text = self.approved(db, row, verb, ref.strip(), now)
                return {"text": text.replace("/stock ", ""), "unlinked": kind == "unlink"}
            return {"text": "请发「投资接入」连接你的独立投资工作区。"}


def create_investor_app(settings: InvestorSettings, port: int):
    service = Investor(settings, f"http://127.0.0.1:{port}")
    server = MCPServer(name="stock-investor")

    @server.tool(description="只核验本人投资工作区的初始化进度。")
    def copilot_status() -> dict[str, object]:
        service.check_connection()
        return {"mode": "server", "environment": "weixin", "connected": True,
                "text": service.ledger_text("独立投资工作区已连接。" + ledger_status(workspace(), settings.mobile))}

    return oauth_app(service, server, [Route("/weixin", service.direct, methods=["POST"])])
