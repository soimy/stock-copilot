"""Harness-independent persistent memory & structured decision ledger.

Persists every discussion turn, stock thesis evolution, and investor profile in BOTH:
1. SQLite (`portfolio_ledger.db`) with FTS5 full-text search for fast structured queries.
2. Portable JSON/JSONL + human-readable Markdown mirrors under the workspace's `memory/`
   so switching between any Agent Harness (Claude Code, Antigravity, Cursor, Codex,
   OpenCode, etc.) preserves 100% of investment context and decision history.
"""

from __future__ import annotations

import secrets
import math
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Literal

from filelock import FileLock
from pydantic import BaseModel, Field

from ..auth import authorized_write, workspace
from ..config import iso_date, private_dir
from ..market.dossier import canonical_symbol, classify_asset_type

CN_TZ = timezone(timedelta(hours=8))


class InvestorProfile(BaseModel):
    """Long-term investor risk preferences and multi-account account strategy."""

    risk_tolerance: str = "未设定（待首轮沟通沉淀）"
    trading_style: str = "未设定"
    account_strategies: dict[str, str] = Field(default_factory=dict)
    standing_rules: list[str] = Field(default_factory=list)
    notes: str = ""
    updated_at: str = ""
    last_updated_by_harness: str = ""


class StockThesisCard(BaseModel):
    """Living per-stock / per-ETF investment thesis and conditional action card."""

    symbol: str = Field(description="Canonical code, e.g. 600001.SH or 510001.SH")
    name: str = ""
    asset_type: Literal["STOCK", "ETF"] = "STOCK"
    status: Literal["HOLDING", "WATCHING", "CLEARED"] = "HOLDING"
    core_thesis: str = Field(default="", description="Core reason for holding or watching")
    thesis_health: Literal["STRENGTHENED", "INTACT", "WEAKENED", "INVALIDATED", "UNASSESSED"] = (
        "UNASSESSED"
    )
    bull_factors: list[str] = Field(default_factory=list)
    bear_risks: list[str] = Field(default_factory=list)
    target_price: float | None = None
    stop_loss_price: float | None = None
    add_condition: str = ""
    trim_condition: str = ""
    next_action_plan: str = Field(
        default="",
        description="Agreed conditional action plan for next session(s)",
    )
    updated_at: str = ""
    last_updated_by_harness: str = ""


class DecisionActionItem(BaseModel):
    """Concrete per-symbol investment decision agreed or recommended in a turn."""

    symbol: str
    name: str = ""
    verdict: Literal[
        "HOLD",
        "BUY_ADD",
        "TRIM_PROFIT",
        "REDUCE_RISK",
        "STOP_LOSS",
        "CLEARED_REVIEW",
        "WATCH",
    ] = "HOLD"
    trigger_condition: str = Field(
        default="", description="Actionable price or market condition anchor"
    )
    rationale: str = ""


class TurnDecisionRecord(BaseModel):
    """Structured record of one review or discussion turn with an Agent Harness."""

    turn_id: str = ""
    session_date: str = ""
    created_at: str = ""
    harness: str = Field(
        default="unknown-harness",
        description="Identifier of the agent harness recording this turn",
    )
    turn_type: Literal[
        "DAILY_POST_MARKET_REVIEW",
        "STOCK_DEEP_DIVE",
        "PORTFOLIO_QA",
        "STRATEGY_ALIGNMENT",
    ] = "PORTFOLIO_QA"
    related_symbols: list[str] = Field(default_factory=list)
    user_input_summary: str = Field(
        description="Summary of user's question, viewpoint, concern, or trade intent"
    )
    key_data_anchors: dict[str, Any] = Field(
        default_factory=dict,
        description="Snapshot of key prices/P&L/flows at decision time",
    )
    discussion_and_rationale: str = Field(
        description="Core multi-dimensional reasoning and trade-offs discussed"
    )
    decisions: list[DecisionActionItem] = Field(default_factory=list)
    follow_up_watch_items: list[str] = Field(default_factory=list)


MEMORY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS investor_profile (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_thesis_cards (
    symbol TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    asset_type TEXT NOT NULL DEFAULT 'STOCK',
    status TEXT NOT NULL DEFAULT 'HOLDING',
    thesis_health TEXT NOT NULL DEFAULT 'UNASSESSED',
    card_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_journal (
    turn_id TEXT PRIMARY KEY,
    session_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    harness TEXT NOT NULL,
    turn_type TEXT NOT NULL,
    related_symbols_json TEXT NOT NULL DEFAULT '[]',
    user_input_summary TEXT NOT NULL,
    discussion_and_rationale TEXT NOT NULL,
    decisions_json TEXT NOT NULL DEFAULT '[]',
    record_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_journal_date ON decision_journal(session_date DESC, created_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS decision_journal_fts USING fts5(
    turn_id UNINDEXED,
    related_symbols,
    user_input_summary,
    discussion_and_rationale,
    decisions_text,
    tokenize='trigram'
);
"""


def _serialized_write(method):
    """Serialize read-modify-write and mirror output within one workspace only."""
    @wraps(method)
    def write(self, *args, **kwargs):
        with self._write_lock, authorized_write():
            return method(self, *args, **kwargs)

    return write


class MemoryStore:
    """Dual SQLite + Markdown/JSON Vault repository for cross-harness persistent memory."""

    def __init__(self, db_path: Path | None = None, vault_dir: Path | None = None):
        if db_path is None or vault_dir is None:
            ws = workspace()
            private_dir(ws.root)
            db_path = db_path or ws.db_path
            vault_dir = vault_dir or ws.memory
        self.db_path = db_path
        self.vault_dir = vault_dir
        self.theses_dir = vault_dir / "theses"
        self.journal_dir = vault_dir / "journal"
        for d in (self.vault_dir, self.theses_dir, self.journal_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._write_lock = FileLock(vault_dir / ".write.lock", timeout=10)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(MEMORY_SCHEMA_SQL)

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(tz=CN_TZ).isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    # 1. Investor Profile
    # ------------------------------------------------------------------
    def get_profile(self) -> InvestorProfile:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT profile_json FROM investor_profile WHERE singleton_id = 1"
            ).fetchone()
        if row:
            return InvestorProfile.model_validate_json(row["profile_json"])

        json_file = self.vault_dir / "investor_profile.json"
        if json_file.exists():
            return InvestorProfile.model_validate_json(json_file.read_text(encoding="utf-8"))
        return InvestorProfile()

    @_serialized_write
    def update_profile(
        self, patch: dict[str, Any], harness: str = "agent", *,
        _on_write: Callable[[sqlite3.Connection], None] | None = None,
    ) -> InvestorProfile:
        current = self.get_profile().model_dump()
        for k, v in patch.items():
            if k in current and v is not None:
                if k == "account_strategies" and isinstance(v, dict):
                    merged = dict(current.get("account_strategies") or {})
                    merged.update(v)
                    current[k] = merged
                else:
                    current[k] = v
        current["updated_at"] = self._now_iso()
        current["last_updated_by_harness"] = harness
        profile = InvestorProfile.model_validate(current)

        raw_json = profile.model_dump_json(indent=2)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO investor_profile (singleton_id, profile_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    profile_json=excluded.profile_json,
                    updated_at=excluded.updated_at
                """,
                (raw_json, profile.updated_at),
            )

            if _on_write:
                _on_write(conn)
        self._mirror_profile(profile)
        return profile

    def _mirror_profile(self, profile: InvestorProfile) -> None:
        (self.vault_dir / "investor_profile.json").write_text(
            profile.model_dump_json(indent=2), encoding="utf-8"
        )
        (self.vault_dir / "investor_profile.md").write_text(
            self._render_profile_md(profile), encoding="utf-8"
        )

    @staticmethod
    def _render_profile_md(p: InvestorProfile) -> str:
        acc_lines = "\n".join(f"- **{k}**：{v}" for k, v in p.account_strategies.items()) or "- （暂无）"
        rule_lines = "\n".join(f"- {r}" for r in p.standing_rules) or "- （暂无）"
        return (
            f"# 投资人画像与多账户策略记忆\n\n"
            f"- **更新时间**：{p.updated_at} (by `{p.last_updated_by_harness}`)\n"
            f"- **风险偏好**：{p.risk_tolerance}\n"
            f"- **交易风格**：{p.trading_style}\n\n"
            f"## 多券商账户差异化定位\n{acc_lines}\n\n"
            f"## 长期交易纪律与铁律\n{rule_lines}\n\n"
            f"## 备注\n{p.notes or '无'}\n"
        )

    # ------------------------------------------------------------------
    # 2. Per-Stock / ETF Thesis Cards
    # ------------------------------------------------------------------
    def get_thesis(self, symbol_or_code: str) -> StockThesisCard | None:
        sym = canonical_symbol(symbol_or_code)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT card_json FROM stock_thesis_cards WHERE symbol = ?", (sym,)
            ).fetchone()
        if row:
            return StockThesisCard.model_validate_json(row["card_json"])
        return None

    def list_theses(self, status: str | None = None) -> list[StockThesisCard]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT card_json FROM stock_thesis_cards WHERE status = ? ORDER BY updated_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT card_json FROM stock_thesis_cards ORDER BY updated_at DESC"
                ).fetchall()
        return [StockThesisCard.model_validate_json(r["card_json"]) for r in rows]

    @_serialized_write
    def upsert_thesis(
        self, payload: dict[str, Any], harness: str = "agent", *,
        _on_write: Callable[[sqlite3.Connection], None] | None = None,
    ) -> StockThesisCard:
        return self._upsert_thesis(payload, harness, _on_write=_on_write)

    def _upsert_thesis(
        self, payload: dict[str, Any], harness: str, *,
        _on_write: Callable[[sqlite3.Connection], None] | None = None,
    ) -> StockThesisCard:
        """Caller holds the workspace lock and authorization transaction."""
        if not payload.get("symbol"):
            raise ValueError("upsert_thesis 缺少必填字段 `symbol`")
        sym = canonical_symbol(str(payload["symbol"]))
        existing = self.get_thesis(sym)
        base = existing.model_dump() if existing else {"symbol": sym}
        for k, v in payload.items():
            if k == "symbol":
                continue
            if k in StockThesisCard.model_fields and v is not None:
                base[k] = v

        for field in ("target_price", "stop_loss_price"):
            if payload.get("clear_" + field) is True:
                if payload.get(field) is not None:
                    raise ValueError("不能同时设置和清除同一价格")
                base[field] = None
        base["symbol"] = sym
        if not base.get("asset_type"):
            base["asset_type"] = classify_asset_type(sym)
        base["updated_at"] = self._now_iso()
        base["last_updated_by_harness"] = harness

        card = StockThesisCard.model_validate(base)
        if any(v is not None and (not math.isfinite(v) or v <= 0)
               for v in (card.target_price, card.stop_loss_price)):
            raise ValueError("价格必须为有限正数，清除请使用 clear_target_price 或 clear_stop_loss_price")
        raw_json = card.model_dump_json(indent=2)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stock_thesis_cards (
                    symbol, name, asset_type, status, thesis_health, card_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    name=excluded.name,
                    asset_type=excluded.asset_type,
                    status=excluded.status,
                    thesis_health=excluded.thesis_health,
                    card_json=excluded.card_json,
                    updated_at=excluded.updated_at
                """,
                (
                    card.symbol,
                    card.name,
                    card.asset_type,
                    card.status,
                    card.thesis_health,
                    raw_json,
                    card.updated_at,
                ),
            )

            if _on_write:
                _on_write(conn)
        self._mirror_card(card)
        return card

    def _mirror_card(self, card: StockThesisCard) -> None:
        (self.theses_dir / f"{card.symbol}.json").write_text(
            card.model_dump_json(indent=2), encoding="utf-8"
        )
        (self.theses_dir / f"{card.symbol}.md").write_text(
            self._render_thesis_md(card), encoding="utf-8"
        )

    @staticmethod
    def _render_thesis_md(c: StockThesisCard) -> str:
        bulls = "\n".join(f"- {x}" for x in c.bull_factors) or "- （待补充）"
        bears = "\n".join(f"- {x}" for x in c.bear_risks) or "- （待补充）"
        return (
            f"# {c.symbol} {c.name} — 投资逻辑与操作计划卡\n\n"
            f"- **资产类别**：{c.asset_type}  |  **持仓状态**：`{c.status}`  |  **逻辑健康度**：`{c.thesis_health}`\n"
            f"- **最近更新**：{c.updated_at} (by `{c.last_updated_by_harness}`)\n"
            f"- **目标止盈位**：{c.target_price if c.target_price is not None else '未设定'}  |  "
            f"**硬止损/防守位**：{c.stop_loss_price if c.stop_loss_price is not None else '未设定'}\n\n"
            f"## 核心持有/交易逻辑\n{c.core_thesis or '（待补充）'}\n\n"
            f"## 当前下一步执行预案 (Next Action Plan)\n"
            f"- **最新约定计划**：{c.next_action_plan or '（待补充）'}\n"
            f"- **加仓条件**：{c.add_condition or '无'}\n"
            f"- **减仓/止盈条件**：{c.trim_condition or '无'}\n\n"
            f"## 多头支撑因素\n{bulls}\n\n"
            f"## 重点风险盯防\n{bears}\n"
        )

    # ------------------------------------------------------------------
    # 3. Turn Discussion & Decision Journal
    # ------------------------------------------------------------------
    def record_turn(self, payload: dict[str, Any]) -> TurnDecisionRecord:
        """Persist one structured conversation/review turn into SQLite FTS5 + JSONL/Markdown."""
        now_dt = datetime.now(tz=CN_TZ)
        created_at = payload.get("created_at") or now_dt.isoformat(timespec="seconds")
        session_date = iso_date(payload.get("session_date") or now_dt.strftime("%Y-%m-%d"))

        raw_syms = payload.get("related_symbols") or []
        norm_syms = [canonical_symbol(str(s)) for s in raw_syms if str(s).strip()]

        decisions_in = payload.get("decisions") or []
        norm_decisions: list[dict[str, Any]] = []
        for d in decisions_in:
            if isinstance(d, BaseModel):
                d = d.model_dump()
            if isinstance(d, dict) and d.get("symbol"):
                d_copy = dict(d)
                d_copy["symbol"] = canonical_symbol(str(d["symbol"]))
                norm_decisions.append(d_copy)
                if d_copy["symbol"] not in norm_syms:
                    norm_syms.append(d_copy["symbol"])

        turn_id = payload.get("turn_id") or (
            f"{now_dt.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(12)}"
        )

        rec = TurnDecisionRecord.model_validate(
            {
                **payload,
                "turn_id": turn_id,
                "session_date": session_date,
                "created_at": created_at,
                "related_symbols": norm_syms,
                "decisions": norm_decisions,
            }
        )

        # Waiting for the workspace lock must not block revocation or extend a grant.
        with self._write_lock, authorized_write() as verify:
            self._save_turn(rec, verify)
        return rec

    def _save_turn(self, rec: TurnDecisionRecord, verify) -> None:
        record_json = rec.model_dump_json(indent=2)
        decisions_text = " ; ".join(
            f"{d.symbol} {d.name} {d.verdict} {d.trigger_condition} {d.rationale}"
            for d in rec.decisions
        )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO decision_journal (
                    turn_id, session_date, created_at, harness, turn_type,
                    related_symbols_json, user_input_summary,
                    discussion_and_rationale, decisions_json, record_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.turn_id,
                    rec.session_date,
                    rec.created_at,
                    rec.harness,
                    rec.turn_type,
                    json.dumps(rec.related_symbols, ensure_ascii=False),
                    rec.user_input_summary,
                    rec.discussion_and_rationale,
                    json.dumps([d.model_dump() for d in rec.decisions], ensure_ascii=False),
                    record_json,
                ),
            )
            conn.execute("DELETE FROM decision_journal_fts WHERE turn_id = ?", (rec.turn_id,))
            conn.execute(
                """
                INSERT INTO decision_journal_fts (
                    turn_id, related_symbols, user_input_summary,
                    discussion_and_rationale, decisions_text
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    rec.turn_id,
                    " ".join(rec.related_symbols),
                    rec.user_input_summary,
                    rec.discussion_and_rationale,
                    decisions_text,
                ),
            )
            if verify:
                verify()

        # Auto-sync concrete decisions into StockThesisCard.next_action_plan if card exists or create stub
        for d in rec.decisions:
            if d.trigger_condition or d.rationale:
                existing_card = self.get_thesis(d.symbol)
                status = (
                    "CLEARED"
                    if d.verdict == "CLEARED_REVIEW"
                    else (existing_card.status if existing_card else "HOLDING")
                )
                plan_str = f"[{rec.session_date} {d.verdict}] {d.trigger_condition} ({d.rationale})".strip()
                self._upsert_thesis(
                    {
                        "symbol": d.symbol,
                        "name": d.name or (existing_card.name if existing_card else ""),
                        "status": status,
                        "next_action_plan": plan_str,
                    },
                    harness=rec.harness,
                )

        self._write_turn_mirrors(rec)

    def _write_turn_mirrors(self, rec: TurnDecisionRecord, *, repair: bool = False) -> None:
        """Caller holds the write lock. Repair a partial write without replaying the decision."""
        day = iso_date(rec.session_date)
        jsonl = self.journal_dir / f"{day}.jsonl"
        md = self.journal_dir / f"{day}.md"
        line = (rec.model_dump_json() + "\n").encode()
        if repair and jsonl.exists():
            raw = jsonl.read_bytes()
            complete, _, tail = raw.rpartition(b"\n")
            if tail:
                if not line.startswith(tail):
                    raise OSError("日志尾行与待修复记录不匹配")
                line = line[len(tail):]
            elif line[:-1] in complete.split(b"\n"):
                line = b""
        if line:
            with jsonl.open("ab") as fp:
                fp.write(line)
        header = f"# {day} 投顾沟通与决策日志\n\n".encode()
        section = self._render_turn_md(rec).encode()
        if not md.exists():
            section = header + section
        elif repair:
            raw = md.read_bytes()
            if section in raw:
                return
            if (header + section).startswith(raw):
                section = (header + section)[len(raw):]
            else:
                _, marker, tail = raw.rpartition(b"\n---\n\n")
                if not marker or not section.startswith(tail):
                    raise OSError("日志末段与待修复记录不匹配")
                section = section[len(tail):]
        with md.open("ab") as fp:
            fp.write(section)

    @staticmethod
    def _render_turn_md(r: TurnDecisionRecord) -> str:
        syms = ", ".join(r.related_symbols) or "全局组合"
        dec_lines = "\n".join(
            f"- **{d.symbol} {d.name}** → `{d.verdict}` | 触发条件：{d.trigger_condition or '无'} | 依据：{d.rationale}"
            for d in r.decisions
        ) or "- （本轮无具体买卖评级变更）"
        watch_lines = "\n".join(f"- {w}" for w in r.follow_up_watch_items) or "- 无"
        return (
            f"## [{r.created_at}] {r.turn_type} (Harness: `{r.harness}`)\n"
            f"- **关联标的**：{syms}  |  **记录ID**：`{r.turn_id}`\n"
            f"- **用户诉求/观点摘要**：{r.user_input_summary}\n\n"
            f"### 核心研判与讨论纪要\n{r.discussion_and_rationale}\n\n"
            f"### 结构化决策结论\n{dec_lines}\n\n"
            f"### 待跟踪观察项\n{watch_lines}\n\n---\n\n"
        )

    def query_journal(
        self,
        symbol: str | None = None,
        keyword: str | None = None,
        limit: int = 10,
        *, turn_id: str | None = None,
    ) -> list[TurnDecisionRecord]:
        """Retrieve historical discussions and decisions filtered by symbol or FTS5 keyword."""
        if turn_id is not None and (not symbol or not symbol.strip() or keyword):
            raise ValueError("按来源查询需指定标的且不带关键词")
        with self._connect() as conn:
            if keyword and keyword.strip():
                kw = keyword.strip()
                if len(kw) >= 3:
                    escaped = '"' + kw.replace('"', '""') + '"'
                    rows = conn.execute(
                        """
                        SELECT j.record_json
                        FROM decision_journal j
                        JOIN decision_journal_fts f ON j.turn_id = f.turn_id
                        WHERE decision_journal_fts MATCH ?
                        ORDER BY j.created_at DESC
                        LIMIT ?
                        """,
                        (escaped, limit),
                    ).fetchall()
                else:
                    like_pat = f"%{kw}%"
                    rows = conn.execute(
                        """
                        SELECT record_json
                        FROM decision_journal
                        WHERE record_json LIKE ?
                        ORDER BY created_at DESC
                        LIMIT ?
                        """,
                        (like_pat, limit),
                    ).fetchall()
            elif symbol and symbol.strip():
                sym = canonical_symbol(symbol)
                rows = conn.execute(
                    """
                    SELECT record_json
                    FROM decision_journal
                    WHERE related_symbols_json LIKE ? AND (? IS NULL OR turn_id=?)
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (f'%"{sym}"%', turn_id, turn_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT record_json
                    FROM decision_journal
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        return [TurnDecisionRecord.model_validate_json(r["record_json"]) for r in rows]
