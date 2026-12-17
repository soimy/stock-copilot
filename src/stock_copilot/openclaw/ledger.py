"""Workspace-scoped account review. The local pilot cannot contact a real broker."""

from __future__ import annotations

import json
import secrets
from datetime import datetime

from ..ledger_db import LedgerDatabase, position_freshness
from ..models import AccountSnapshot, BrokerAccount, PositionItem, SyncBatchResult
from ..sync.tzzb_adapter import CN_TZ
from .admission import digest


def sample_batch() -> SyncBatchResult:
    """Synthetic upstream for the TUI exercise, never used by the CLI sync path."""
    now = datetime.now(CN_TZ)
    day = now.date().isoformat()
    stamp = now.isoformat(timespec="seconds")
    accounts = []
    for alias, shares in (("甲", 200), ("乙", 100)):
        position = PositionItem(symbol="510001.SH", code="510001", name="模拟宽基ETF",
                                current_price=2, cost_price=2, shares=shares, market_value=2*shares)
        accounts.append(AccountSnapshot(
            account=BrokerAccount(account_key="lab:" + alias, broker_tag="模拟账户" + alias),
            snapshot_date=day, queried_at=stamp, last_broker_sync_at=stamp, positions=[position],
            total_asset=2*shares, total_market_value=2*shares, cash_balance=0,
        ))
    return SyncBatchResult(snapshot_date=day, queried_at=stamp, accounts=accounts, source="lab")


def _fingerprint(batch):
    # A fresh query timestamp is expected. Any change to the actual holdings needs review.
    data = batch.model_dump(mode="json", exclude={
        "queried_at": True, "accounts": {"__all__": {"queried_at", "issues"}},
    })
    return digest(json.dumps(data, sort_keys=True))


def _summary(batch, report):
    parts = [f"模拟账本 · {batch.snapshot_date} · {len(batch.accounts)} 个账户"]
    for snap in batch.accounts:
        count = sum(not p.is_cleared and p.shares > 0 for p in snap.positions)
        parts.append(f"{snap.account.broker_tag} · {count} 项持仓 · 券商更新 {snap.last_broker_sync_at or '未知'}")
    if report.get("missing_accounts"):
        # Only the synthetic adapter supplies these identifiers.
        parts.append("缺少 " + "、".join(report["missing_accounts"]))
        if report["added_accounts"]:
            parts.append("新增 " + "、".join(report["added_accounts"]))
    if not position_freshness({"status": "complete", "stale": False,
                               "latest_snapshot_date": batch.snapshot_date,
                               "last_broker_sync_at": {s.account.account_key: s.last_broker_sync_at
                                                       for s in batch.accounts}})["positions_recent"]:
        parts.append("券商时间滞后或未知，不能当作当前持仓。")
    return "\n".join(parts)


def _preview(db, conn, family, now, batch):
    previous = db.sync_status(conn)
    report = db._check_batch(batch, previous, None)
    if report["status"] != "complete" and not report.get("confirmation_token"):
        return "未读到股票账户。" if not batch.accounts else "数据校验失败，原快照未更新。"
    action = secrets.token_hex(6)
    summary = _summary(batch, report)
    conn.execute("INSERT OR REPLACE INTO lab_review VALUES(1,?,?,?,?,?,?)", (
        family, "accept", action, now+300, summary, json.dumps({
            "batch": batch.model_dump(mode="json"), "base": previous, "report": report,
        }),
    ))
    return f"{summary}\n核对账户后回复 /stock 确认账本 {action} 或 /stock 账户不符 {action}"


def ledger_command(family: str, verb: str, ref: str, now: int) -> str:
    db = LedgerDatabase()
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS lab_review (
            id INTEGER PRIMARY KEY CHECK(id=1), family TEXT, kind TEXT, action TEXT,
            expires INTEGER, summary TEXT, payload TEXT)""")
        conn.execute("CREATE TABLE IF NOT EXISTS lab_connection(id INTEGER PRIMARY KEY, active INTEGER)")
        conn.execute("DELETE FROM lab_review WHERE family<>? OR expires<=?", (family, now))
        if verb in ("授权账本", "断开账本"):
            action = secrets.token_hex(6)
            disconnect = verb == "断开账本"
            label = "确认断开" if disconnect else "同意只读"
            summary = ("停止模拟账本更新，保留历史。" if disconnect else
                       "演练只读接入合成账户、持仓和流水。不连接同花顺，不接收真实凭证。")
            conn.execute("INSERT OR REPLACE INTO lab_review VALUES(1,?,?,?,?,?,NULL)",
                         (family, label, action, now+300, summary))
            return f"{summary}确认请发 /stock {label} {action}"
        row = conn.execute("SELECT * FROM lab_review").fetchone()
        if verb == "账本":
            if row:
                label = "确认账本" if row["kind"] == "accept" else row["kind"]
                return f"{row['summary']}\n待确认 /stock {label} {row['action']}"
            return "暂无待核对账本，请用 /stock 授权账本。"
        if not row or ref != row["action"]:
            return "操作无效或已过期，请发 /stock 账本 查看。"
        if verb == "账户不符" or verb == "取消账本":
            conn.execute("DELETE FROM lab_review")
            return "已取消本次接入，原快照和连接不变。"
        if row["kind"] != ("accept" if verb == "确认账本" else verb):
            return "请按当前步骤核对。"
        conn.execute("DELETE FROM lab_review")
        if verb == "确认断开":
            conn.execute("DELETE FROM lab_connection")
            return "已断开模拟账本，历史数据保留。"
        if verb == "同意只读":
            return _preview(db, conn, family, now, sample_batch())
        data = json.loads(row["payload"])
        batch = SyncBatchResult.model_validate(data["batch"])
        baseline = db.sync_status(conn)
        if baseline != data["base"]:
            return "已有更新的同步结果，请重新核对。"
        confirmation = data["report"].get("confirmation_token")
        if confirmation:
            refreshed = sample_batch()
            check = db._check_batch(refreshed, data["report"], confirmation)
            if check["status"] != "complete" or _fingerprint(batch) != _fingerprint(refreshed):
                return "差异已改变，未覆盖旧快照。\n" + _preview(db, conn, family, now, refreshed)
            baseline = data["report"]
            batch = refreshed
        report = db._check_batch(batch, baseline, confirmation)
        if report["status"] != "complete":
            return "复核失败，已保留原快照。"
        db._replace_snapshot(conn, batch)
        db._record(conn, report)
        conn.execute("INSERT OR REPLACE INTO lab_connection VALUES(1,1)")
        if db.sync_status(conn) != report:
            raise RuntimeError("账本回读失败")
        return f"已核验并保存 {batch.snapshot_date} 模拟账本。"


def ledger_status() -> dict:
    db = LedgerDatabase()
    with db._connect() as conn:
        conn.execute("BEGIN")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lab_connection'"
        ).fetchone()
        active = bool(exists and conn.execute("SELECT 1 FROM lab_connection").fetchone())
        report = db.sync_status(conn)
    return {"lab_ledger_connected": active, "snapshot_date": report["latest_snapshot_date"],
            "historical_only": bool(report["latest_snapshot_date"] and not active)}
