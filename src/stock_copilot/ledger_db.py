"""SQLite local portfolio ledger persistence layer."""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .auth import workspace
from .config import iso_date, private_dir
from .executions import outstanding, reconcile
from .models import AccountSnapshot, SyncBatchResult
from .validator import finalize_batch_verification


def _dec_str(val: Decimal | None) -> str | None:
    return str(val) if val is not None else None


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class SyncRejected(ValueError):
    """A rejected write commits only its diagnostic report."""

    def __init__(self, report: dict):
        super().__init__(report["last_error"])
        self.report = report


def position_freshness(report: dict, snapshot_date: str | None = None, *, conn=None) -> dict:
    """Local sync success and broker data age are independent."""
    now = datetime.now(timezone(timedelta(hours=8)))
    age = {}
    warnings = []
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for key, stamp in report["last_broker_sync_at"].items():
        seconds = None
        try:
            when = datetime.fromisoformat(stamp)
            if when.tzinfo is None:
                when = when.replace(tzinfo=now.tzinfo)
            if len(stamp) > 10 and when <= now:
                seconds = int((now - when).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
        age[key] = seconds
        if seconds is None:
            warnings.append({"account_key": key, "code": "BROKER_SYNC_UNKNOWN",
                             "message": "券商同步时间缺失或异常，无法核实持仓时效。"})
        elif when < midnight or (now - when).total_seconds() > 300:
            warnings.append({"account_key": key, "code": "BROKER_SYNC_OLD",
                             "message": "券商同步已跨日或超过 5 分钟。持仓按快照展示，请在投资账本同步后重拉。"})
    recent = (
        report["status"] == "complete" and not report["stale"] and bool(age) and not warnings
        and (snapshot_date or report["latest_snapshot_date"]) == now.date().isoformat()
    )
    memos = outstanding(conn) if conn is not None else []
    return {"broker_age_seconds": age, "broker_warnings": warnings,
            "positions_recent": recent and not memos,
            "sellable_verified": False, "unmatched_memos": memos}


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    report_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    account_key TEXT PRIMARY KEY,
    account_type TEXT NOT NULL,
    fund_key TEXT NOT NULL DEFAULT '',
    manual_id TEXT NOT NULL DEFAULT '',
    rzrq_fund_key TEXT NOT NULL DEFAULT '',
    broker_name TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    broker_tag TEXT NOT NULL DEFAULT '',
    qsid TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_account_snapshots (
    snapshot_date TEXT NOT NULL,
    account_key TEXT NOT NULL,
    queried_at TEXT NOT NULL,
    last_broker_sync_at TEXT,
    cash_balance TEXT,
    total_market_value TEXT,
    total_asset TEXT,
    total_liability TEXT,
    position_ratio_pct TEXT,
    daily_pnl TEXT,
    daily_pnl_pct TEXT,
    holding_pnl TEXT,
    cumulative_pnl TEXT,
    issues_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (snapshot_date, account_key),
    FOREIGN KEY (account_key) REFERENCES accounts(account_key)
);

CREATE TABLE IF NOT EXISTS daily_position_snapshots (
    snapshot_date TEXT NOT NULL,
    account_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    code TEXT NOT NULL,
    market TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    shares TEXT NOT NULL,
    cost_price TEXT,
    current_price TEXT NOT NULL,
    market_value TEXT NOT NULL,
    daily_pnl TEXT,
    daily_pnl_pct TEXT,
    holding_pnl TEXT,
    holding_pnl_pct TEXT,
    cumulative_pnl TEXT,
    cumulative_pnl_pct TEXT,
    realized_pnl TEXT,
    position_weight_pct TEXT,
    asset_weight_pct TEXT,
    stock_account TEXT,
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (snapshot_date, account_key, symbol),
    FOREIGN KEY (account_key) REFERENCES accounts(account_key)
);

CREATE TABLE IF NOT EXISTS trade_records (
    trade_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    trade_time TEXT NOT NULL DEFAULT '',
    symbol TEXT NOT NULL,
    code TEXT NOT NULL,
    market TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    direction TEXT NOT NULL,
    direction_label TEXT NOT NULL DEFAULT '',
    price TEXT NOT NULL,
    shares TEXT NOT NULL,
    amount TEXT NOT NULL,
    fee TEXT,
    source TEXT NOT NULL DEFAULT 'tzzb_mcp',
    raw_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (account_key) REFERENCES accounts(account_key)
);
"""


class LedgerDatabase:
    """Idempotent SQLite repository for multi-broker holdings and trades."""

    def __init__(self, db_path: Path | None = None):
        if db_path is None:
            ws = workspace()
            private_dir(ws.root)
            db_path = ws.db_path
        self.db_path = db_path
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Finish the transaction and close the WAL before a new workspace can be renamed.
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    @staticmethod
    def snapshot_diagnostics(rows: list[sqlite3.Row]) -> dict:
        return {
            "last_broker_sync_at": {r["account_key"]: r["last_broker_sync_at"] for r in rows},
            "issues": [
                dict(issue, account_key=r["account_key"])
                for r in rows
                for issue in json.loads(r["issues_json"])
            ],
        }

    def sync_status(self, conn: sqlite3.Connection | None = None) -> dict:
        """Read the latest attempt separately from the last accepted snapshot."""
        if conn is None:
            with self._connect() as db:
                db.execute("BEGIN")
                report = self.sync_status(db)
                return {**report, **position_freshness(report, conn=db)}
        row = conn.execute("SELECT report_json FROM sync_state WHERE id=1").fetchone()
        if row:
            return json.loads(row[0])
        # Seed the baseline from an existing workspace without migrating its ledger.
        rows = conn.execute(
            """SELECT snapshot_date, queried_at, account_key, last_broker_sync_at, issues_json
               FROM daily_account_snapshots WHERE snapshot_date =
               (SELECT MAX(snapshot_date) FROM daily_account_snapshots)"""
        ).fetchall()
        last = rows[0]["queried_at"] if rows else None
        return {
            "status": "complete" if rows else "no_snapshot",
            "latest_snapshot_date": rows[0]["snapshot_date"] if rows else None,
            "last_success_at": last,
            "last_attempt_at": last,
            "stale": False,
            **self.snapshot_diagnostics(rows),
        }

    @staticmethod
    def _record(conn: sqlite3.Connection, report: dict) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO sync_state VALUES(1,?)",
            (json.dumps(report, ensure_ascii=False),),
        )

    def record_failure(self, message: str) -> dict:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            report = self._rejection(self.sync_status(conn), "failed", message, [])
            self._record(conn, report)
            return report

    @staticmethod
    def _rejection(previous: dict, status: str, message: str, issues: list, **extra) -> dict:
        return {
            "status": status,
            "last_error": message,
            "last_attempt_at": _now(),
            "latest_snapshot_date": previous["latest_snapshot_date"],
            "last_success_at": previous["last_success_at"],
            "last_broker_sync_at": previous["last_broker_sync_at"],
            "stale": previous["latest_snapshot_date"] is not None,
            "issues": issues,
            **extra,
        }

    @classmethod
    def _check_batch(
        cls, batch: SyncBatchResult, previous: dict, confirmation: str | None
    ) -> dict:
        # Always verify at the storage boundary. A caller's default True is not evidence.
        finalize_batch_verification(batch)
        issues = [
            dict(i.model_dump(), account_key=s.account.account_key)
            for s in batch.accounts
            for i in s.issues
        ]
        errors = {i["code"] for i in issues if i["severity"] == "ERROR"}
        if not batch.passed_verification:
            if errors and errors <= {"TOTAL_MV_MISMATCH", "POSITION_MV_MISMATCH"}:
                return cls._rejection(
                    previous, "partial", "持仓明细与市值不一致，未更新快照，请核实账本。", issues
                )
            return cls._rejection(
                previous, "failed", "账户为空或持仓未通过校验，未更新快照。", issues
            )

        try:
            day = iso_date(batch.snapshot_date)
        except ValueError:
            return cls._rejection(previous, "failed", "批次日期无效，未更新快照。", issues)
        if previous["latest_snapshot_date"] and day < previous["latest_snapshot_date"]:
            return cls._rejection(previous, "failed", "批次日期早于最新快照，未更新快照。", issues)

        actual = {s.account.account_key: s.last_broker_sync_at for s in batch.accounts}
        if len(actual) != len(batch.accounts) or any(
            s.snapshot_date != batch.snapshot_date
            or any(t.trade_date != batch.snapshot_date for t in s.today_trades)
            for s in batch.accounts
        ):
            return cls._rejection(
                previous, "failed", "批次账户重复或日期不一致，未更新快照。", issues
            )
        baseline = previous["last_broker_sync_at"].keys()
        missing = sorted(baseline - actual.keys())
        added = sorted(actual.keys() - baseline)
        confirmed = (
            confirmation
            and confirmation == previous.get("confirmation_token")
            and missing == previous.get("missing_accounts")
            and added == previous.get("added_accounts")
        )
        if missing and not confirmed:
            return cls._rejection(
                previous,
                "partial",
                "账户减少或替换，已保留原快照。核实差异后用 sync --confirm-accounts 加确认码重新同步。",
                issues,
                missing_accounts=missing,
                added_accounts=added,
                confirmation_token=secrets.token_hex(12),
            )
        if confirmation and not confirmed:
            return cls._rejection(previous, "failed", "账户变更确认已失效，请重新同步。", issues)
        now = _now()
        return {
            "status": "complete",
            "latest_snapshot_date": batch.snapshot_date,
            "last_success_at": now,
            "last_attempt_at": now,
            "last_broker_sync_at": actual,
            "stale": False,
            "issues": issues,
        }

    def save_batch(self, batch: SyncBatchResult, *, confirm_accounts: str | None = None) -> dict:
        """Validate against the last accepted set and commit only complete batches."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            report = self._check_batch(batch, self.sync_status(conn), confirm_accounts)
            if report["status"] == "complete":
                self._replace_snapshot(conn, batch)
                freshness = position_freshness(report, conn=conn)
            self._record(conn, report)
        if report["status"] != "complete":
            raise SyncRejected(report)
        return {**report, **freshness}

    def _replace_snapshot(self, conn: sqlite3.Connection, batch: SyncBatchResult) -> None:
        """Replace a verified batch inside the caller's ledger transaction."""
        conn.execute(
            "DELETE FROM daily_position_snapshots WHERE snapshot_date=?",
            (batch.snapshot_date,),
        )
        conn.execute(
            "DELETE FROM daily_account_snapshots WHERE snapshot_date=?",
            (batch.snapshot_date,),
        )
        conn.execute("DELETE FROM trade_records WHERE trade_date=?", (batch.snapshot_date,))
        for snap in batch.accounts:
            self._upsert_account_snapshot(conn, snap, batch.source)
        reconcile(conn, batch.snapshot_date)

    def _upsert_account_snapshot(
        self, conn: sqlite3.Connection, snap: AccountSnapshot, source: str
    ) -> None:
        acc = snap.account
        conn.execute(
            """
            INSERT INTO accounts (
                account_key, account_type, fund_key, manual_id, rzrq_fund_key,
                broker_name, display_name, broker_tag, qsid, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_key) DO UPDATE SET
                broker_name=excluded.broker_name,
                display_name=excluded.display_name,
                broker_tag=excluded.broker_tag,
                qsid=excluded.qsid,
                updated_at=excluded.updated_at
            """,
            (
                acc.account_key,
                acc.account_type,
                acc.fund_key,
                acc.manual_id,
                acc.rzrq_fund_key,
                acc.broker_name,
                acc.display_name,
                acc.broker_tag,
                acc.qsid,
                snap.queried_at,
            ),
        )

        conn.execute(
            """
            INSERT INTO daily_account_snapshots (
                snapshot_date, account_key, queried_at, last_broker_sync_at,
                cash_balance, total_market_value, total_asset, total_liability,
                position_ratio_pct, daily_pnl, daily_pnl_pct, holding_pnl,
                cumulative_pnl, issues_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snap.snapshot_date,
                acc.account_key,
                snap.queried_at,
                snap.last_broker_sync_at,
                _dec_str(snap.cash_balance),
                _dec_str(snap.total_market_value),
                _dec_str(snap.total_asset),
                _dec_str(snap.total_liability),
                _dec_str(snap.position_ratio_pct),
                _dec_str(snap.daily_pnl),
                _dec_str(snap.daily_pnl_pct),
                _dec_str(snap.holding_pnl),
                _dec_str(snap.cumulative_pnl),
                json.dumps([i.model_dump() for i in snap.issues], ensure_ascii=False),
            ),
        )

        for pos in snap.positions:
            conn.execute(
                """
                INSERT INTO daily_position_snapshots (
                    snapshot_date, account_key, symbol, code, market, name,
                    shares, cost_price, current_price, market_value,
                    daily_pnl, daily_pnl_pct, holding_pnl, holding_pnl_pct,
                    cumulative_pnl, cumulative_pnl_pct, realized_pnl,
                    position_weight_pct, asset_weight_pct, stock_account, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap.snapshot_date,
                    acc.account_key,
                    pos.symbol,
                    pos.code,
                    pos.market,
                    pos.name,
                    _dec_str(pos.shares),
                    _dec_str(pos.cost_price),
                    _dec_str(pos.current_price),
                    _dec_str(pos.market_value),
                    _dec_str(pos.daily_pnl),
                    _dec_str(pos.daily_pnl_pct),
                    _dec_str(pos.holding_pnl),
                    _dec_str(pos.holding_pnl_pct),
                    _dec_str(pos.cumulative_pnl),
                    _dec_str(pos.cumulative_pnl_pct),
                    _dec_str(pos.realized_pnl),
                    _dec_str(pos.position_weight_pct),
                    _dec_str(pos.asset_weight_pct),
                    pos.stock_account,
                    json.dumps(pos.raw_fields, ensure_ascii=False, default=_json_default),
                ),
            )

        for tr in snap.today_trades:
            conn.execute(
                """
                INSERT INTO trade_records (
                    trade_id, account_key, trade_date, trade_time, symbol, code,
                    market, name, direction, direction_label, price, shares,
                    amount, fee, source, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tr.trade_id,
                    acc.account_key,
                    tr.trade_date,
                    tr.trade_time,
                    tr.symbol,
                    tr.code,
                    tr.market,
                    tr.name,
                    tr.direction,
                    tr.direction_label,
                    _dec_str(tr.price),
                    _dec_str(tr.shares),
                    _dec_str(tr.amount),
                    _dec_str(tr.fee),
                    source,
                    json.dumps(tr.raw_fields, ensure_ascii=False, default=_json_default),
                ),
            )

    def get_summary_counts(self, snapshot_date: str) -> dict[str, int]:
        """Query persisted record counts for verification."""
        with self._connect() as conn:
            acc_cnt = conn.execute(
                "SELECT COUNT(*) FROM daily_account_snapshots WHERE snapshot_date = ?",
                (snapshot_date,),
            ).fetchone()[0]
            pos_cnt = conn.execute(
                "SELECT COUNT(*) FROM daily_position_snapshots WHERE snapshot_date = ?",
                (snapshot_date,),
            ).fetchone()[0]
            trade_cnt = conn.execute(
                "SELECT COUNT(*) FROM trade_records WHERE trade_date = ?",
                (snapshot_date,),
            ).fetchone()[0]
        return {
            "account_snapshots": int(acc_cnt),
            "position_snapshots": int(pos_cnt),
            "trade_records": int(trade_cnt),
        }
