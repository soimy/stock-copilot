"""Trusted Bot commands. Neither a message nor an MCP argument selects the actor."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from ..auth import AuthError
from ..config import data_root, private_dir


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Peer(BaseModel, extra="forbid", frozen=True):
    # One pre-verified test principal per isolated local Gateway. Never recycle IDs.
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    role: Literal["admin", "user"]
    bot_sha256: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    transport_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", repr=False)
    gateway_port: int | None = Field(default=None, ge=1024, le=65535)

    @property
    def callback(self):
        return f"http://127.0.0.1:{self.gateway_port}/oauth/mcp/callback"


class WeixinSettings(BaseModel, extra="forbid", frozen=True):
    bridge_sha256: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    admin_account_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    admin_sender_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Settings(BaseModel, extra="forbid"):
    peers: list[Peer] = Field(min_length=2, max_length=32)
    weixin: WeixinSettings | None = None

    @model_validator(mode="after")
    def unique(self):
        if (len({p.name for p in self.peers}) != len(self.peers)
                or len({p.bot_sha256 for p in self.peers}) != len(self.peers)
                or {p.role for p in self.peers} != {"admin", "user"}):
            raise ValueError("需要独立的用户与管理员身份")
        hashes = [p.bot_sha256 for p in self.peers]
        if self.weixin:
            hashes.append(self.weixin.bridge_sha256)
        ports = []
        for peer in self.peers:
            if bool(peer.transport_sha256) != bool(peer.gateway_port):
                raise ValueError("必须同时配置 Gateway 和 MCP 传输凭证")
            if peer.transport_sha256:
                if peer.role == "admin":
                    raise ValueError("审批身份不能连接 MCP")
                hashes.append(peer.transport_sha256)
                ports.append(peer.gateway_port)
        if len(set(hashes)) != len(hashes) or len(set(ports)) != len(ports):
            raise ValueError("不得共用 Gateway 或凭证")
        return self

    @classmethod
    def load(cls, filename: str):
        try:
            return cls.model_validate_json(Path(filename).read_bytes())
        except (ValueError, OSError):
            raise AuthError("无法读取 OpenClaw 试点配置，请检查身份和摘要") from None


class Command(BaseModel, extra="forbid"):
    event: UUID
    timestamp: int = Field(strict=True)
    text: str = Field(max_length=256)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS applications(
    ref TEXT PRIMARY KEY, actor TEXT NOT NULL, status TEXT NOT NULL,
    created INTEGER NOT NULL, consent TEXT NOT NULL, reviewer TEXT, uid TEXT UNIQUE
);
CREATE UNIQUE INDEX IF NOT EXISTS current_application ON applications(actor)
    WHERE status IN ('pending','approved','disabled','returned');
CREATE TABLE IF NOT EXISTS events(
    actor TEXT NOT NULL, event TEXT NOT NULL, at INTEGER NOT NULL, action TEXT NOT NULL,
    ref TEXT, PRIMARY KEY(actor,event)
);
"""


class Admission:
    directory = "openclaw-lab"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = private_dir(data_root() / self.directory)
        self.path = self.root / "auth.sqlite3"
        with self.db() as db:
            db.executescript(_SCHEMA)
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def command(self, actor: Peer, message: Command) -> str:
        now = int(time.time())
        if abs(now - message.timestamp) > 60:
            return "请求已过期，请重试。"
        with self.db() as db:
            db.execute("UPDATE applications SET status='expired' WHERE status IN "
                       "('pending','returned') AND created<=?", (now - 86400,))
            event = str(message.event)
            if not db.execute(
                "INSERT OR IGNORE INTO events VALUES(?,?,?,'ignored',NULL)",
                (actor.name, event, now),
            ).rowcount:
                return "请求已处理，请重新查询进度。"
            text = message.text.strip()
            verb, _, ref = text.partition(" ")
            action, target, reply = self.handle(db, actor, verb, ref, now)
            db.execute("UPDATE events SET action=?,ref=? WHERE actor=? AND event=?",
                       (action, target, actor.name, event))
            return reply

    def handle(self, db, actor, verb, ref, now):
        if actor.role == "admin":
            if verb == "待处理" and not ref:
                rows = db.execute("SELECT ref,actor FROM applications WHERE status='pending' AND consent='lab-v1'")
                items = [f"{r['ref']} · {r['actor']}" for r in rows]
                return "list", None, ("\n".join(items) + "\n核验后回复 /stock 通过 申请号"
                                      "，也可退回或拒绝。" if items else "暂无待处理申请。")
            states = {"通过": "approved", "退回": "returned", "拒绝": "rejected", "停用": "disabled"}
            if verb not in states:
                return "ignored", None, "请使用 /stock 待处理。"
            if self.decide(db, actor.name, ref, states[verb], "lab-v1"):
                return states[verb], ref, f"申请 {ref} 已{verb}。"
            return "denied", None, "申请已处理、已失效或无权操作。"

        row = db.execute("SELECT * FROM applications WHERE actor=? ORDER BY rowid DESC LIMIT 1",
                         (actor.name,)).fetchone()
        state = row["status"] if row else None
        ticket = row["ref"] if row else None
        if state == "disabled":
            return "denied", ticket, "当前服务已停用。"
        if state == "approved":
            return self.approved(db, row, verb, ref, now)
        if state == "pending":
            if verb == "撤回" and ref == ticket:
                db.execute("UPDATE applications SET status='withdrawn' WHERE ref=?", (ticket,))
                return "withdrawn", ticket, "已撤回申请。"
            return "progress", ticket, f"申请 {ticket} 待审核。可回复 /stock 撤回 {ticket}"
        if verb == "确认申请" and not ref:
            if state == "returned":
                db.execute("UPDATE applications SET status='resubmitted' WHERE ref=?", (ticket,))
            ticket = secrets.token_hex(6)
            db.execute("INSERT INTO applications(ref,actor,status,created,consent) "
                       "VALUES(?,?,'pending',?,'lab-v1')", (ticket, actor.name, now))
            return "applied", ticket, f"申请 {ticket} 已提交。回复 /stock 进度 查看结果。"
        reason = {"expired": "申请已过期。", "returned": "请核实身份后重新申请。",
                  "withdrawn": "申请已撤回。", "rejected": "申请未通过。"}.get(state, "")
        return "info", ticket, (reason + "本地测试仅使用合成数据。通过后可单独授权只读账本和"
                                "投资记忆，分析会使用模型。请勿发送真实数据、密码或验证码。"
                                "同意请回复 /stock 确认申请")

    @staticmethod
    def decide(db, reviewer, ref, status, consent):
        previous = "approved" if status == "disabled" else "pending"
        uid = secrets.token_hex(16) if status == "approved" else None
        return db.execute(
            "UPDATE applications SET status=?,reviewer=?,uid=coalesce(?,uid) "
            "WHERE ref=? AND status=? AND actor<>? AND consent=?",
            (status, reviewer, uid, ref, previous, reviewer, consent),
        ).rowcount

    def approved(self, db, row, verb, ref, now):
        return "progress", row["ref"], "申请已通过。尚未连接助理。"

    async def endpoint(self, request: Request):
        headers = request.headers
        if ("origin" in headers or len(headers.getlist("authorization")) != 1
                or not headers["authorization"].startswith("Bearer ")):
            return JSONResponse({}, 401)
        key = headers["authorization"][7:]
        peer = next((p for p in self.settings.peers
                     if len(key) >= 32 and secrets.compare_digest(p.bot_sha256, digest(key))), None)
        if not peer:
            return JSONResponse({}, 401)
        try:
            cmd = Command.model_validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        text = await run_in_threadpool(self.command, peer, cmd)
        return JSONResponse({"text": text}, headers={"Cache-Control": "no-store"})
