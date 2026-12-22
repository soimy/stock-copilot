"""Weixin owner and independently approved investors. No personal or lab fallback."""

import os
import secrets
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

from mcp.server.auth.provider import AuthorizationParams
from pydantic import BaseModel, Field, StrictBool, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..auth import AuthError, ToolAccess, bind_workspace
from ..ledger_db import LedgerDatabase
from ..sync.tzzb_adapter import sync_portfolio
from ..mcp_server import mcp
from . import weixin_memory, weixin_portfolio
from .admission import Peer, WeixinSettings, digest
from .mobile_ledger import VERBS, MobileConfig, MobileLedger, ledger_status
from .provider import SCOPES, Provider
from .server import oauth_app
from .weixin import Message, Source, WeixinInvites, weixin_actor

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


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
    owner_portfolio: StrictBool = False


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
            if self.contacts.owner_portfolio and self.mobile:
                raise ValueError("本人已有账本试点不能同时开放手机授权")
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
                db.execute("""CREATE TABLE IF NOT EXISTS wx_portfolio(
                    actor TEXT PRIMARY KEY, family TEXT, epoch TEXT, enabled INTEGER, action TEXT, expires INTEGER)""")
                db.execute("""CREATE TABLE IF NOT EXISTS wx_memory(
                    actor TEXT PRIMARY KEY, family TEXT, epoch TEXT, expires INTEGER, enabled INTEGER)""")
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

    async def contact(self, request):
        # Only the dedicated gateway can attest a paired, verified Weixin contact.
        config = self.settings.contacts
        auth = request.headers.getlist("authorization")
        if (not config or "origin" in request.headers or len(auth) != 1 or not auth[0].startswith("Bearer ")
                or len(auth[0][7:]) < 32 or not secrets.compare_digest(digest(auth[0][7:]), config.enrollment_sha256)):
            return JSONResponse({}, 401)
        try:
            source = Source.model_validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        account, sender = digest(source.account), digest(source.sender)
        if request.query_params:
            route = next((r for r in self.routes if (r.account_sha256, r.sender_sha256) == (account, sender)), None)
            table = "wx_memory"
            if request.url.query == "lookup=portfolio" and route and weixin_portfolio.available(self.settings, route.actor):
                table = "wx_portfolio"
            elif request.url.query != "lookup=memory":
                return JSONResponse({}, 400)
            if route:
                with self.db() as db:
                    grant = db.execute(f"""SELECT epoch FROM {table} JOIN grants USING(actor,family)
                        JOIN verified USING(actor,family) JOIN applications USING(actor)
                        WHERE actor=? AND enabled=1 AND status='approved' AND deadline>unixepoch()""",
                        (route.actor,)).fetchone()
                    if grant:
                        return JSONResponse({"bridge": route.bridge_sha256, "epoch": grant["epoch"]})
            return JSONResponse({})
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
        notice = ("连接 Stock-Copilot 工作区后，接通同花顺只读账本即允许助理使用全部投资工具，"
                  "包括查询持仓和流水、读写投资记忆、复盘及管理盯盘计划。相关数据会交给模型处理。"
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
        if "portfolio" in result:
            result = await run_in_threadpool(weixin_portfolio.sync, ledger, proof, *result["portfolio"])
        if "ledger" in result:
            reply = await ledger.command(*result["ledger"], proof, guided)
            result = reply if isinstance(reply, dict) else {"text": reply}
            result["text"] = self.ledger_text(result["text"])
        if result.pop("unlinked", False) or result.pop("cancel_pending", False) or (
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
            if verb == "核对变更" or verb in weixin_portfolio.VERBS or verb in weixin_memory.VERBS:
                session = self.ledgers[actor].session(db, proof)
                if session and self.family_scopes(db, actor, session[1]) == ["workspace"]:
                    if guided and verb in {"核对变更", "确认变更", "取消变更"}:
                        return {"review": (session, verb, ref)}
                    return {"text": "账本与投资记忆随工作区一起启用。请直接提问，或断开整个连接。"}
            if verb in weixin_portfolio.VERBS:
                if not weixin_portfolio.available(self.settings, actor):
                    return {"text": "账本分析暂未开放。"}
                return weixin_portfolio.prepare(self.ledgers[actor], db, proof, verb, ref.strip(), now)
            if self.settings.contacts and verb in weixin_memory.VERBS:
                return weixin_memory.command(self, db, actor, proof, verb, ref.strip(), message.event, now)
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
                if guided and kind == "unlink_prompt":
                    return {"text": "将断开整个工作区连接，保留账本及记忆。同花顺授权由你在官方页面管理。"
                            "请在两分钟内回复「确认」或「取消」。", "unlinkAction": text.split()[-1]}
                return {"text": text.replace("/stock ", ""), "unlinked": kind == "unlink"}
            return {"text": "请发「投资接入」连接你的独立投资工作区。"}

    def review(self, actor, proof, session, verb, ref):
        """Only the trusted host receives and returns the one-use confirmation."""
        ws, family = session
        try:
            with self.db() as db:
                if (self.ledgers[actor].session(db, proof) != session
                        or not weixin_portfolio.available(self.settings, actor) or not weixin_portfolio.files_ok(ws)):
                    return {"text": weixin_portfolio.EXPIRED}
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
                    return {"text": weixin_portfolio.differences(report) +
                            "\n请核对后在 5 分钟内回复「确认」重新同步，或回复「取消」。", "changeAction": action}
                if verb == "取消变更":
                    db.execute("DELETE FROM consent WHERE actor=? AND flow LIKE 'accounts:%'", (actor,))
                    return {"text": "已取消，保留原快照。"}
                if verb != "确认变更" or not ref:
                    return {"text": weixin_portfolio.EXPIRED}
                prompt = db.execute("DELETE FROM consent WHERE actor=? AND flow=? AND expires>unixepoch() "
                                    "RETURNING expires", (actor, flow)).fetchone()
                if not prompt:
                    return {"text": weixin_portfolio.EXPIRED}
            access = self.access_for(ws, actor, proof, deadline=prompt[0])
            if access.tools is not None:
                return {"text": weixin_portfolio.EXPIRED}
            with bind_workspace(lambda: ws, access=access):
                sync_portfolio(store, confirm_accounts=token)
            return {"text": "已按核对结果重新同步，请查看最新账本及券商更新时间。"}
        except Exception:
            return {"text": "本次核对未完成，保留原快照。请重新核对账户。"}

    def access_for(self, ws, actor, proof, *, deadline=None):
        service, settings = self, self.settings
        cache = service.root / "market-cache" / ws.user_id
        memory = service.root / "memory-users" / ws.user_id

        def state(db):
            row = db.execute(
                "SELECT family FROM grants JOIN applications USING(actor) "
                "WHERE actor=? AND uid=? AND access=? AND status='approved' "
                "AND expires>unixepoch() AND deadline>unixepoch()", (actor, ws.user_id, proof)).fetchone()
            if deadline and time.time() >= deadline:
                return None
            if not row or service.workspace_for(ws.user_id) != ws or cache.is_symlink() or cache.parent.is_symlink():
                return None
            connected = service.family_scopes(db, actor, row["family"]) == ["workspace"]
            ready = (connected and weixin_portfolio.available(settings, actor)
                     and weixin_portfolio.files_ok(ws) and weixin_memory.safe_root(memory))
            return connected, ready

        with service.db() as db:
            initial = state(db)

        def valid():
            with service.db() as db:
                return initial is not None and initial == state(db)

        @contextmanager
        def write_guard():
            # Hold the authorization lock only over the local commit.
            with service.db() as db:
                if initial != (True, True) or state(db) != initial:
                    raise AuthError("工作区连接已失效")
                yield

        connected, ready = initial or (False, False)

        def status():
            service.check_connection()
            state = "needs_workspace"
            if ready:
                state = "ready"
            elif connected:
                state = "unavailable"
                if settings.mobile and not settings.mobile.verify_only and not os.path.lexists(ws.root):
                    state = self.ledgers[actor].progress(ws, proof)
            return {"mode": ws.mode, "environment": "weixin", "connected": True, "connection_state": state,
                    "workspace_access": connected, "ready": ready,
                    "text": service.ledger_text("独立投资工作区已连接。" + ledger_status(ws, settings.mobile))}

        # Public queries must not create a directory before atomic first enrollment.
        public = frozenset({"copilot_status", "copilot_connection", "copilot_get_flash", "copilot_get_stock_dossiers",
                            "copilot_get_intraday_pulse"})
        return ToolAccess(None if ready else public, valid, status, cache, memory if ready else None, write_guard)


def create_investor_app(settings: InvestorSettings, port: int):
    service = Investor(settings, f"http://127.0.0.1:{port}")
    endpoints = [Route("/weixin", service.direct, methods=["POST"])]
    if settings.contacts:
        endpoints.append(Route("/weixin/contact", service.contact, methods=["POST"]))
    return oauth_app(service, mcp, endpoints, access_for=service.access_for)
