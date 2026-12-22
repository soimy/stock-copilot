"""Opt-in loopback bridge for verified Weixin events. No chat input selects the sender."""

import secrets
import time
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .admission import digest

_ID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.@-]{1,128}$")]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS wx_admin(
    id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL, activated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wx_invites(
    ref TEXT PRIMARY KEY, owner TEXT NOT NULL, session_hash TEXT UNIQUE,
    expires INTEGER NOT NULL, account TEXT, sender TEXT, actor TEXT,
    explained INTEGER DEFAULT 0, phrase TEXT, failures INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS wx_notices(
    ref TEXT PRIMARY KEY, delivery TEXT UNIQUE NOT NULL, recipient TEXT NOT NULL,
    status TEXT NOT NULL, body TEXT NOT NULL
);
"""


class Source(BaseModel, extra="forbid"):
    account: _ID
    sender: _ID


class Scan(Source):
    kind: Literal["bound"]
    session: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)


class Message(Source):
    kind: Literal["direct"]
    event: _ID
    timestamp: int = Field(strict=True)
    text: str = Field(max_length=256)


class Poll(BaseModel, extra="forbid"):
    kind: Literal["poll"]
    ack: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


_EVENT = TypeAdapter(Annotated[Scan | Message | Poll, Field(discriminator="kind")])


def weixin_actor(account_hash, sender_hash):
    return "wx:" + digest(account_hash + sender_hash)


def _notice(db, ref, recipient, status, text):
    db.execute("INSERT OR REPLACE INTO wx_notices VALUES(?,?,?,?,?)",
               (ref, secrets.token_hex(16), recipient, status, text))


class WeixinInvites:
    consent = "weixin-lab-v1"
    approved_text = "已通过。还需本人单独连接助理，尚未授权账本。"
    disclosure = "本地试点。将向邀请人提交开通申请，审批不授予账本访问权。"

    def __init__(self, admission, config):
        self.admission = admission
        self.config = config
        self.owner = weixin_actor(config.admin_account_sha256, config.admin_sender_sha256)
        with admission.db() as db:
            db.executescript(_SCHEMA)

    async def endpoint(self, request):
        headers = request.headers
        auth = headers.getlist("authorization")
        if ("origin" in headers or len(auth) != 1 or not auth[0].startswith("Bearer ") or len(auth[0][7:]) < 32
                or not secrets.compare_digest(digest(auth[0][7:]), self.config.bridge_sha256)):
            return JSONResponse({}, 401)
        try:
            event = _EVENT.validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        result = await run_in_threadpool(self.handle, event)
        if result.get("slot"):
            self.admission.load_invited()
        if actor := result.pop("disabled", None):
            await self.disabled(actor)
        return JSONResponse(result)

    async def disabled(self, actor):
        pass  # The lab has no mobile authorization in flight.

    def handle(self, event):
        now = int(time.time())
        with self.admission.db() as db:
            db.execute("UPDATE applications SET status='expired' WHERE consent=? AND status='pending' "
                       "AND created<=?", (self.consent, now - 86400))
            if isinstance(event, Poll):
                if event.ack:
                    db.execute("DELETE FROM wx_notices WHERE delivery=? AND ref IN "
                               "(SELECT ref FROM wx_invites WHERE owner=?)", (event.ack, self.owner))
                rows = db.execute("""
                    SELECT delivery,recipient,body FROM wx_notices n JOIN wx_invites i USING(ref)
                    JOIN applications a USING(ref) WHERE i.owner=? AND a.status=n.status
                    ORDER BY n.rowid
                """, (self.owner,))
                return {"notices": [dict(r) for r in rows]}

            account, sender = digest(event.account), digest(event.sender)
            actor = weixin_actor(account, sender)
            if isinstance(event, Scan):
                invite = db.execute("SELECT ref FROM wx_invites WHERE session_hash=? AND owner=? AND expires>?",
                                    (digest(event.session), self.owner, now)).fetchone()
                if (not invite or account == self.config.admin_account_sha256 or sender == self.config.admin_sender_sha256
                        or db.execute("""
                            SELECT 1 FROM wx_invites i LEFT JOIN applications a USING(ref)
                            WHERE (account=? OR sender=?) AND
                              ((a.ref IS NULL AND expires>?) OR a.status IN ('pending','approved','disabled'))
                        """, (account, sender, now)).fetchone()):
                    return {"bound": False}
                # An older QR may be scanned last. Retire previous routes and unsent decisions atomically.
                db.execute("DELETE FROM wx_notices WHERE ref IN "
                           "(SELECT ref FROM wx_invites WHERE account=? OR sender=?)", (account, sender))
                db.execute("UPDATE wx_invites SET actor=NULL,expires=0 WHERE account=? OR sender=?", (account, sender))
                db.execute("""
                    UPDATE wx_invites SET session_hash=NULL,account=?,sender=?,actor=?,expires=?
                    WHERE ref=?
                """, (account, sender, actor, now + 1800, invite["ref"]))
                return self.bound(db, invite["ref"], actor, now)

            if abs(now - event.timestamp) > 60:
                return {"text": "消息已过期，请重新发送。"}
            if not db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,'weixin',NULL)",
                              (actor, digest(event.event), now)).rowcount:
                return {"text": "消息已处理，请查进度或待处理。"}
            words = event.text.split()
            if actor == self.owner:
                return self.admin(db, words, now)
            return {"text": self.applicant(db, actor, words, now)}

    def bound(self, db, ref, actor, now):
        return {"bound": True}

    def admin(self, db, words, now):
        active = db.execute("SELECT 1 FROM wx_admin WHERE owner=?", (self.owner,)).fetchone()
        if not active:
            if words != ["管理员接入"]:
                return {"text": "请在已登记的本人微信私聊发送「管理员接入」。"}
            db.execute("INSERT OR REPLACE INTO wx_admin VALUES(1,?,?)", (self.owner, now))
        if words in (["管理员接入"], ["管理员状态"]):
            count = db.execute("SELECT count(*) FROM wx_invites JOIN applications USING(ref) "
                               "WHERE owner=? AND status='pending'", (self.owner,)).fetchone()[0]
            return {"text": f"Stock-Copilot 管理员已接入。待审核 {count} 人。发送「待处理」查看申请。"
                            "管理员身份不授予账本访问权。"}
        if words == ["邀请"] or (len(words) == 2 and words[0] in {"重发", "取消邀请"}):
            if len(words) == 2:
                if not db.execute("""
                    UPDATE wx_invites SET session_hash=NULL,expires=0 WHERE ref=? AND owner=?
                    AND expires>0 AND NOT EXISTS (SELECT 1 FROM applications WHERE ref=wx_invites.ref)
                """, (words[1], self.owner)).rowcount:
                    return {"text": "邀请已提交或已作废，请查待处理。"}
                if words[0] == "取消邀请":
                    return {"text": "邀请已取消。"}
            ref, session = secrets.token_hex(6), secrets.token_hex(32)
            db.execute("INSERT INTO wx_invites(ref,owner,session_hash,expires) VALUES(?,?,?,?)",
                       (ref, self.owner, digest(session), now + 300))
            return {"text": f"邀请 {ref}，只把这张邀请二维码私发给指定好友。最多 5 分钟有效。"
                            f"过期发「重发 {ref}」。",
                    "start": {"session": session, "expires": now + 300}}
        if words == ["待处理"]:
            rows = db.execute("SELECT ref FROM wx_invites JOIN applications USING(ref) "
                              "WHERE owner=? AND status='pending' ORDER BY created", (self.owner,))
            return {"text": "\n".join(self.prompt(r["ref"]) for r in rows) or "暂无待处理申请。"}
        actions = {"通过": "approved", "拒绝": "rejected", "停用": "disabled"}
        if not words or words[0] not in actions or len(words) != (3 if words[0] == "通过" else 2):
            return {"text": "请发「邀请」「待处理」「通过 申请号 核对词」「拒绝 申请号」或「停用 申请号」。"}
        verb, ref = words[:2]
        row = db.execute("SELECT i.*,a.status FROM wx_invites i JOIN applications a USING(ref) "
                         "WHERE i.ref=? AND i.owner=?", (ref, self.owner)).fetchone()
        if not row or row["status"] != ("approved" if verb == "停用" else "pending"):
            return {"text": "申请无效、已处理或已过期。"}
        if verb == "通过" and not secrets.compare_digest(digest(words[2]), row["phrase"]):
            db.execute("UPDATE wx_invites SET failures=failures+1 WHERE ref=?", (ref,))
            if row["failures"] < 4:
                return {"text": "核对词不符，未开通。请与原联系人核实。"}
            verb = "拒绝"
        status = actions[verb]
        if not self.admission.decide(db, self.owner, ref, status, self.consent):
            return {"text": "未变更申请。"}
        _notice(db, ref, row["actor"], status, self.result(ref, status))
        result = {"text": f"申请 {ref} 已{verb}。"}
        if status == "disabled":
            db.execute("DELETE FROM grants WHERE actor=?", (row["actor"],))
            db.execute("DELETE FROM consent WHERE actor=?", (row["actor"],))
            db.execute("DELETE FROM verified WHERE actor=?", (row["actor"],))
            result["disabled"] = row["actor"]
        return result

    @staticmethod
    def prompt(ref):
        return (f"微信申请 {ref} 待核验。请在原好友聊天核对，回复「通过 {ref} 核对词」"
                f"或「拒绝 {ref}」。不认识请拒绝。")

    @classmethod
    def result(cls, ref, status):
        result = {"approved": cls.approved_text,
                  "rejected": "未通过。", "disabled": "已停用。"}.get(status, "已结束，请重新获取邀请。")
        return f"申请 {ref} {result}"

    def applicant(self, db, actor, words, now):
        row = db.execute("""
            SELECT i.*,a.status FROM wx_invites i LEFT JOIN applications a USING(ref)
            WHERE i.actor=? AND i.owner=?
        """, (actor, self.owner)).fetchone()
        if not row:
            return "没有有效邀请。请联系邀请人。"
        ref = row["ref"]
        if row["status"] == "pending":
            if words == ["撤回", ref]:
                db.execute("UPDATE applications SET status='withdrawn' WHERE ref=?", (ref,))
                return "申请已撤回。"
            return f"申请 {ref} 待审核。可发「撤回 {ref}」。"
        if row["status"]:
            return self.result(ref, row["status"])
        if row["expires"] <= now:
            return "邀请已过期，请重新获取邀请。"
        if words == ["申请"]:
            db.execute("UPDATE wx_invites SET explained=1 WHERE ref=?", (ref,))
            return self.disclosure + "\n请勿发送密码或短信验证码。同意请发「确认申请」。"
        if not row["explained"] or words != ["确认申请"]:
            return "请发「申请」阅读说明。"
        phrase = secrets.token_hex(4)
        db.execute("UPDATE wx_invites SET phrase=? WHERE ref=?", (digest(phrase), ref))
        db.execute("INSERT INTO applications(ref,actor,status,created,consent) VALUES(?,?,'pending',?,?)",
                   (ref, actor, now, self.consent))
        _notice(db, ref, self.owner, "pending", self.prompt(ref))
        return (f"已提交。请把最后一行私发给邀请人，勿发到群聊。\n可发「进度」或「撤回 {ref}」。\n"
                f"申请号 {ref} 核对词 {phrase}")
