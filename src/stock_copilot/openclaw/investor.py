"""Single pre-enrolled Weixin investor. No lab, administrator or personal data access."""

import os
import secrets
import stat
import time
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..auth import AuthError, workspace
from .admission import Peer, digest
from .mobile_ledger import VERBS, MobileConfig, MobileLedger, ledger_status
from .provider import Provider
from .server import oauth_app
from .weixin import Message

Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class InvestorSettings(BaseModel, extra="forbid", frozen=True):
    account_sha256: Hash
    sender_sha256: Hash
    bridge_sha256: Hash = Field(repr=False)
    transport_sha256: Hash = Field(repr=False)
    gateway_port: int = Field(ge=1024, le=65535)
    mobile: MobileConfig | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def separate_keys(self):
        if self.bridge_sha256 == self.transport_sha256 or (
                self.mobile and digest(self.mobile.secret) in {self.bridge_sha256, self.transport_sha256}):
            raise ValueError("禁止复用传输凭证")
        return self

    @property
    def peers(self):
        name = "wx-" + digest(self.account_sha256 + self.sender_sha256)[:28]
        return [Peer(name=name, role="user", bot_sha256=self.bridge_sha256,
                     transport_sha256=self.transport_sha256, gateway_port=self.gateway_port)]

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


class Investor(Provider):
    directory = "openclaw-investor"
    notice = ("将原微信私聊连接到独立投资工作区，允许助理只读访问该用户的投资账本和投资记忆。"
              "初始化只向微信返回脱敏核验信息。同花顺另行授权。不会下单。")

    def __init__(self, settings, origin):
        super().__init__(settings, origin)
        self.actor = settings.peers[0].name
        self.ledger = MobileLedger(self)
        # Only the local operator can provision a user. No chat command can grant admission.
        with self.db() as db:
            db.execute("""INSERT INTO applications(ref,actor,status,created,consent,reviewer,uid)
                SELECT ?,?,'approved',?,'weixin-investor-v1','local-operator',?
                WHERE NOT EXISTS (SELECT 1 FROM applications WHERE actor=?)""",
                       (secrets.token_hex(6), self.actor, int(time.time()), secrets.token_hex(16), self.actor))

    def trusted(self, request):
        auth = request.headers.getlist("authorization")
        return ("origin" not in request.headers and len(auth) == 1 and auth[0].startswith("Bearer ")
                and len(auth[0][7:]) >= 32 and secrets.compare_digest(
                    digest(auth[0][7:]), self.settings.bridge_sha256))

    async def consent(self, request):
        # Only the original, in-flight DM handler receives the native authorization redirect.
        if request.method != "POST" or not self.trusted(request):
            return JSONResponse({}, 401)
        flow = digest(request.query_params.get("flow", ""))
        attempt = digest(request.headers.get("x-stock-attempt", ""))
        phrase = secrets.token_hex(4)
        with self.db() as db:
            changed = db.execute(
                "UPDATE consent SET phrase=? WHERE actor=? AND flow=? AND browser=? AND phrase IS NULL "
                "AND client IS NOT NULL AND code IS NULL AND expires>unixepoch()",
                (phrase, self.actor, flow, attempt)).rowcount
        if not changed:
            return JSONResponse({}, 403)
        return JSONResponse({"text": f"{self.notice}\n5 分钟内发「确认连接 {phrase}」，或发「取消连接」。"})

    async def direct(self, request):
        if not self.trusted(request):
            return JSONResponse({}, 401)
        try:
            message = Message.model_validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        if (digest(message.account) != self.settings.account_sha256 or
                digest(message.sender) != self.settings.sender_sha256):
            return JSONResponse({}, 403)
        result = await run_in_threadpool(self.receive, message)
        if "ledger" in result:
            proofs = request.headers.getlist("x-stock-access-sha256")
            proof = proofs[0] if len(proofs) == 1 else ""
            result = {"text": await self.ledger.command(*result["ledger"], proof)}
        if result.pop("unlinked", False):
            await self.ledger.cancel()
        return JSONResponse(result)

    def receive(self, message):
        now = int(time.time())
        with self.db() as db:
            row = db.execute("SELECT * FROM applications WHERE actor=? AND status='approved'",
                             (self.actor,)).fetchone()
            if not row or abs(now - message.timestamp) > 60:
                return {"text": "用户未开通或消息已过期。"}
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,'direct',NULL)",
                              (self.actor, digest(message.event), now)).rowcount:
                return {"text": "消息已处理，请发「初始化进度」。"}
            verb, _, ref = message.text.strip().partition(" ")
            if verb == "投资接入" and not ref:
                self.approved(db, row, "连接", "", now)
                attempt = secrets.token_urlsafe(32)
                db.execute("UPDATE consent SET browser=? WHERE actor=?", (digest(attempt), self.actor))
                return {"connect": attempt}
            if verb in VERBS:
                return {"ledger": (verb, ref.strip())}
            if verb == "确认连接":
                grant = db.execute("SELECT * FROM consent WHERE actor=? AND phrase=? AND expires>? "
                                   "AND client IS NOT NULL AND code IS NULL AND confirmed=0",
                                   (self.actor, ref.strip(), now)).fetchone()
                if not grant:
                    return {"text": "确认无效或已过期，请重新发「投资接入」。"}
                db.execute("UPDATE consent SET confirmed=1 WHERE actor=?", (self.actor,))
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
                "text": "独立投资工作区已连接。" + ledger_status(workspace(), settings.mobile)}

    return oauth_app(service, server, [Route("/weixin", service.direct, methods=["POST"])])
