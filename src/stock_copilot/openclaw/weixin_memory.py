"""Opt-in Weixin summaries. The model can read context but cannot grant or write it."""

import re
import secrets

from ..config import private_dir
from ..memory.store import MemoryStore
from .admission import digest

VERBS = {"开启记忆", "确认记忆", "关闭记忆", "我的记忆", "偏好", "关注", "取消关注", "自动摘要"}
OFF = "投资记忆未开启。发「投资接入」可单独开启，无需授权账本。"
HELP = "发「我的记忆」查看，「偏好 稳健长期」设置偏好，「关注 510300」添加自选，「关闭记忆」停用。"
HARNESS = "openclaw-weixin"


def safe_root(base):
    return not (base.parent.is_symlink() or base.is_symlink() or any((base / path).is_symlink() for path in
                ("memory.sqlite3", "memory", "memory/theses", "memory/journal", "memory/.write.lock")))


def command(service, db, actor, proof, verb, ref, event, now):
    session = service.ledgers[actor].session(db, proof)
    if not session:
        return {"text": "请先发「投资接入」并完成本人连接。"}
    ws, family = session
    grant = db.execute("SELECT * FROM wx_memory WHERE actor=? AND family=?", (actor, family)).fetchone()
    if verb == "关闭记忆":
        db.execute("DELETE FROM wx_memory WHERE actor=?", (actor,))
        return {"text": "已关闭投资记忆。停止读写，已存内容保留。"}
    if verb == "开启记忆":
        if grant and grant["enabled"]:
            return {"text": "投资记忆已开启。" + HELP}
        nonce = secrets.token_hex(12)
        db.execute("INSERT OR REPLACE INTO wx_memory VALUES(?,?,?,?,0)", (actor, family, nonce, now+300))
        return {"memoryAction": nonce, "text": (
            "已连接 Stock-Copilot。要开启投资记忆吗？\n开启后自动提炼投资讨论要点，与偏好、自选一起保存在助理服务器。"
            "后续咨询时助理可读取，内容可能发送给模型。发「关闭记忆」停止读写，原记录保留。\n"
            "5 分钟内回复「确认」开启，或「取消」。不影响看行情。")}
    if verb == "确认记忆":
        if grant and not grant["enabled"] and grant["expires"] > now and grant["epoch"] == ref:
            db.execute("UPDATE wx_memory SET enabled=1,epoch=? WHERE actor=?", (secrets.token_hex(12), actor))
            return {"text": "已开启投资记忆。" + HELP}
        return {"text": "确认已失效，请重新发「投资接入」。"}
    if not grant or not grant["enabled"]:
        return {"text": OFF}
    # A memory-only user must still be eligible for atomic first-ledger publication.
    base = service.root / "memory-users" / ws.user_id
    if not safe_root(base):
        return {"text": "记忆目录异常，已停止操作。"}
    private_dir(base.parent)
    store = MemoryStore(private_dir(base) / "memory.sqlite3", base / "memory")
    if verb == "我的记忆":
        notes = store.get_profile().notes or "未设置"
        watch = "、".join(c.symbol for c in store.list_theses("WATCHING")) or "暂无"
        recent = [f"{r.session_date} {r.user_input_summary} · {r.discussion_and_rationale}"
                  for r in store.query_journal(limit=5)]
        return {"text": "\n".join([f"偏好：{notes}", f"自选：{watch}", *recent, "发「关闭记忆」可停用。"])}
    epoch, _, pair = ref.partition(" ")
    if re.search(r"密码|验证码|口令|授权|令牌|银行卡|身份证|https?://|[0-9０-９]{7}|token|secret", pair if verb == "自动摘要" else ref, re.I):
        return {"text": "请勿在记忆中填写敏感信息。"}
    if verb == "偏好":
        if not ref or len(ref) > 100 or not ref.isprintable():
            return {"text": "请发「偏好 稳健长期」这样的简短描述，限 100 字。"}
        store.update_profile({"notes": ref}, harness=HARNESS)
        return {"text": "已更新投资偏好。"}
    if verb in ("关注", "取消关注"):
        if not re.fullmatch(r"[0-9]{6}", ref):
            return {"text": f"请发「{verb} 510300」这样的六位证券代码。"}
        if verb == "关注" and len(store.list_theses("WATCHING")) >= 30:
            return {"text": "最多关注 30 只，请先发「取消关注 代码」。"}
        if verb == "取消关注" and not store.get_thesis(ref):
            return {"text": "未关注该证券。"}
        store.upsert_thesis({"symbol": ref, "status": "WATCHING" if verb == "关注" else "CLEARED"},
                            harness=HARNESS)
        return {"text": f"已{verb} {ref}。"}
    question, _, answer = pair.partition("\n")
    if (epoch != grant["epoch"] or not question or not answer or
            not question.isprintable() or not answer.isprintable()):
        return {"text": "未记录。"}
    store.record_turn({"harness": HARNESS, "turn_id": "wx_" + digest(event),
                       "related_symbols": re.findall(r"(?<!\d)[0-9]{6}(?!\d)", question),
                       "user_input_summary": question, "discussion_and_rationale": answer})
    return {"text": "已记录。"}
