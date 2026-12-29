"""Deterministic, interruptible interview. Only direct Bot confirmations commit data."""

from __future__ import annotations

import json
import secrets
import sqlite3

from ..ledger_db import LedgerDatabase
from ..memory.store import MemoryStore, TurnDecisionRecord
from .admission import digest
from .ledger import ledger_status

VERBS = {"画像", "建卡", "继续建卡", "继续初始化", "稍后继续", "回答", "跳过", "修改", "确认保存", "放弃草稿"}


def holdings():
    if not ledger_status()["lab_ledger_connected"]:
        return {}
    with LedgerDatabase()._connect() as db:
        rows = db.execute("""
            SELECT p.symbol, p.name, a.broker_tag FROM daily_position_snapshots p
            JOIN accounts a USING(account_key)
            WHERE snapshot_date=(SELECT max(snapshot_date) FROM daily_account_snapshots)
            AND CAST(shares AS REAL)>0 ORDER BY p.symbol, p.account_key
        """)
        result = {}
        for row in rows:
            entry = result.setdefault(row["symbol"], {"name": row["name"], "accounts": []})
            entry["accounts"].append(row["broker_tag"])
        return result


def _questions(symbol, positions):
    if symbol:
        return ["最初为什么持有这只标的？预计持有多久？", "什么变化会推翻原来的判断？",
                *[f"{account}持有这只标的的用途？" for account in positions[symbol]["accounts"]]]
    accounts = sorted({a for p in positions.values() for a in p["accounts"]})
    return ["这笔资金的用途和期限？", "你如何描述自己的风险承受能力？", "有什么交易纪律？",
            *[f"{account}的用途？" for account in accounts]]


def _current(memory, symbol):
    record = memory.get_thesis(symbol) if symbol else memory.get_profile()
    return record.model_dump() if record else {}


def _preview(draft):
    count = len(draft["answers"])
    questions = draft["questions"]
    if count < len(questions):
        return (f"第 {count+1}/{len(questions)} 问 · {questions[count]}\n"
                "回复 /stock 回答 内容，或 /stock 跳过、/stock 稍后继续。")
    lines = [f"{draft['symbol'] or '画像'} · 草稿"]
    for i, (q, a) in enumerate(zip(questions, draft["answers"]), 1):
        lines.append(f"{i}. {q} {a or '跳过，保留原值'}")
    if not draft["symbol"] and draft["base"]["updated_at"]:
        before = draft["base"]
        lines.append("已有记录 · " + " / ".join(filter(None, [
            before["notes"], before["risk_tolerance"], *before["standing_rules"],
            *[f"{account} {use}" for account, use in before["account_strategies"].items()],
        ])))
        lines.append("目标和纪律追加，已回答的风险与账户用途更新，跳过项不变。")
    if not draft.get("committed"):
        lines.append("用 /stock 修改 序号 内容 修订。")
    if any(draft["answers"]):
        lines.append(f"同意保存到长期记忆请发 /stock 确认保存 {draft['version']}")
    return "\n".join(lines)


def _patch(draft):
    symbol, answers = draft["symbol"], draft["answers"]
    if symbol:
        reasons = [answers[0]] if answers[0] else []
        for label, reply in zip(draft["positions"][symbol]["accounts"], answers[2:]):
            if reply:
                reasons.append(f"{label} · {reply}")
        return {"symbol": symbol, "name": draft["positions"][symbol]["name"],
                "core_thesis": "\n".join(reasons), "bear_risks": [answers[1]] if answers[1] else []}
    base = draft["base"]
    patch = {}
    if answers[0]:
        patch["notes"] = "\n".join(filter(None, [base["notes"], answers[0]]))
    if answers[1]:
        patch["risk_tolerance"] = answers[1]
    if answers[2]:
        patch["standing_rules"] = list(dict.fromkeys([*base["standing_rules"], answers[2]]))
    strategies = dict(base["account_strategies"])
    accounts = sorted({a for p in draft["positions"].values() for a in p["accounts"]})
    strategies.update({a: reply for a, reply in zip(accounts, answers[3:]) if reply})
    patch["account_strategies"] = strategies
    return patch


def _save(memory, draft):
    symbol = draft["symbol"]
    if not draft.get("committed"):
        if _current(memory, symbol) != draft["base"] or draft["positions"] != holdings():
            return False

        def receipt(conn):
            # Persist the receipt in the primary write transaction, before file I/O.
            draft["committed"] = digest(draft["version"])
            conn.execute("UPDATE lab_draft SET body=? WHERE id=1", (json.dumps(draft),))

        save = memory.upsert_thesis if symbol else memory.update_profile
        saved = save(_patch(draft), harness="openclaw-lab", _on_write=receipt)
        if saved.model_dump() != _current(memory, symbol):
            raise OSError("记忆未通过回读")
    elif symbol:
        card = memory.get_thesis(symbol)
        if card is None:
            raise OSError("已确认卡片缺失")
        memory._mirror_card(card)
    else:
        memory._mirror_profile(memory.get_profile())
    turn_id = "lab_" + draft["committed"]
    with memory._connect() as db:
        row = db.execute("SELECT record_json FROM decision_journal WHERE turn_id=?", (turn_id,)).fetchone()
    if row:
        memory._write_turn_mirrors(TurnDecisionRecord.model_validate_json(row[0]), repair=True)
    else:
        memory.record_turn({
            "turn_id": turn_id, "turn_type": "STRATEGY_ALIGNMENT", "harness": "openclaw-lab",
            "related_symbols": [symbol] if symbol else [], "decisions": [],
            "user_input_summary": "本人确认" + (symbol + " 持有逻辑" if symbol else "投资画像"),
            "discussion_and_rationale": "\n".join(q + " " + a for q, a in
                                                  zip(draft["questions"], draft["answers"]) if a),
        })
    with memory._connect() as db:
        if not db.execute("SELECT 1 FROM decision_journal WHERE turn_id=?", (turn_id,)).fetchone():
            raise OSError("日志未通过回读")
        db.execute("DELETE FROM lab_draft")
    return True


def _store(memory, draft):
    with memory._connect() as db:
        db.execute("INSERT OR REPLACE INTO lab_draft VALUES(1,?)", (json.dumps(draft),))


def interview(family, verb, args, now):
    memory = MemoryStore()
    with memory._write_lock:
        with memory._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS lab_draft(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT)")
            row = db.execute("SELECT body FROM lab_draft").fetchone()
            draft = json.loads(row[0]) if row else None
            if draft and not draft.get("committed") and (draft["expires"] <= now or verb == "放弃草稿"):
                db.execute("DELETE FROM lab_draft")
                return "草稿已清除，原有记忆不变。"
        if not draft:
            if verb not in ("画像", "建卡", "继续建卡"):
                return "暂无草稿。可发 /stock 画像 或 /stock 建卡。"
            positions = holdings()
            symbol = ""
            if verb != "画像":
                pending = [s for s in positions if not memory.get_thesis(s)]
                if not pending:
                    return "暂无待建卡的已核验持仓。"
                if not args:
                    return "待建卡 " + "、".join(pending) + f"。例如 /stock 建卡 {pending[0]}"
                if args not in pending:
                    return "请从待建卡持仓中选择，已有卡片不会被覆盖。"
                symbol = args
            draft = dict(symbol=symbol, answers=[], questions=_questions(symbol, positions),
                         positions=positions, base=_current(memory, symbol), family=family,
                         expires=now+7*86400, version=secrets.token_hex(12))
        if draft["family"] != family:
            draft.update(family=family, version=secrets.token_hex(12))
            _store(memory, draft)
            return "已恢复上次进度，请重新核对。\n" + _preview(draft)
        answers = draft["answers"]
        complete = len(answers) == len(draft["questions"])
        if verb == "确认保存" and complete and any(answers) and args == draft["version"]:
            try:
                if not _save(memory, draft):
                    return "持仓或记忆已变化，未覆盖。请放弃草稿后重新核对。"
            except (OSError, sqlite3.Error, UnicodeError):
                return "台账或记忆文件尚未全部保存。请发送 /stock 继续初始化 核对后重试。"
            return "已保存并核对" + (draft["symbol"] + " 逻辑卡。" if draft["symbol"] else "投资画像。") + "可发 /stock 继续建卡。"
        if draft.get("committed"):
            return "上次写入待核对，请按原版本重试。\n" + _preview(draft)
        if verb == "稍后继续":
            draft["expires"] = now + 7*86400
            _store(memory, draft)
            return "已保留草稿，7 天内发 /stock 继续初始化 可恢复。"
        if verb in ("回答", "跳过") and not complete:
            if verb == "回答" and not args:
                return _preview(draft)
            answers.append(args if verb == "回答" else "")
        elif verb == "修改":
            index, _, value = args.partition(" ")
            if not index.isdecimal() or not 1 <= int(index) <= len(answers) or not value:
                return "请发 /stock 修改 序号 内容。"
            answers[int(index)-1] = value
        elif verb == "确认保存":
            return "确认已失效，请发 /stock 继续初始化 查看当前版本。"
        else:
            _store(memory, draft)
            return _preview(draft)
        draft.update(version=secrets.token_hex(12), expires=now+7*86400)
        _store(memory, draft)
        return _preview(draft)
