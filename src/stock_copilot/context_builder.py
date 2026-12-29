"""Unified context assembly joining multi-account holdings, 4D market data, and persistent memory."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from typing import Any

from .auth import tool_access
from .config import iso_date, private_dir
from .ledger_db import LedgerDatabase, position_freshness
from .market.dossier import MarketDossierService, canonical_symbol, classify_asset_type
from .market.pulse import intraday_pulse
from .memory.store import MemoryStore
from .sync.tzzb_adapter import sync_portfolio


def _amount(raw):
    return Decimal(raw) if raw is not None else None


def _float(value, digits=None):
    if value is None:
        return None
    return float(value) if digits is None else round(float(value), digits)


def _add(a, b):
    return a + b if a is not None and b is not None else None


def portfolio_result(data: dict, redact_identifiers: bool = False) -> dict:
    """Mask structured identifiers consistently within one response, including nested exposures."""
    if not redact_identifiers and not (tool_access.get() and data.get("confirmation_token")):
        return data
    accounts = {}

    def alias(key):
        return accounts.setdefault(key, f"账户 {len(accounts) + 1}")

    def mask(item):
        if isinstance(item, list):
            return [mask(row) for row in item]
        if not isinstance(item, dict):
            return item
        result = {}
        for key, value in item.items():
            if key in {"confirmation_token", "trade_id", "ref"}:
                continue
            if key == "account_key":
                result[key] = alias(value)
            elif key in {"display_name", "broker"}:
                result[key] = alias(item["account_key"]) if "account_key" in item else "已隐藏"
            elif key in {"broker_age_seconds", "last_broker_sync_at", "account_strategies"} and isinstance(value, dict):
                result[key] = {alias(k): v for k, v in value.items()}
            elif key in {"added_accounts", "missing_accounts"} and isinstance(value, list):
                result[key] = [alias(k) for k in value]
            else:
                result[key] = mask(value)
        return result

    out = mask(data)
    if data.get("confirmation_token"):
        out["last_error"] = "账户发生变化，需由本人核对。原快照已保留。"
        if "error" in out:
            out["error"] = out["last_error"]
    return out


class CopilotContextService:
    """Core service backing both the MCP server and the CLI commands."""

    def __init__(
        self,
        ledger_db: LedgerDatabase | None = None,
        memory_store: MemoryStore | None = None,
        market_service: MarketDossierService | None = None,
    ):
        access = tool_access.get()
        self.db = ledger_db
        self.memory = memory_store
        if not access or access.tools is None:
            self.db = ledger_db or LedgerDatabase()
        if not access:
            self.memory = memory_store or MemoryStore(db_path=self.db.db_path)
        elif access.memory_root:
            root = private_dir(access.memory_root)
            self.memory = MemoryStore(root / "memory.sqlite3", root / "memory")
        self.market = market_service or MarketDossierService(
            public_cache_dir=access.cache_dir if access and access.tools is not None else None
        )

    def get_latest_snapshot_date(self) -> str | None:
        return self.db.sync_status()["latest_snapshot_date"]

    def get_portfolio_context(
        self,
        snapshot_date: str | None = None,
        sync_first: bool = False,
        recent_journal_limit: int = 8,
        confirm_accounts: str | None = None,
    ) -> dict[str, Any]:
        """Assemble full multi-account holdings, cross-broker exposure, trades, and memory."""
        if not self.db:
            return {"error": "尚未接入投资账本"}
        if sync_first:
            if snapshot_date is not None:
                raise ValueError("实时同步不能指定日期，请单独读取历史快照")
            sync_portfolio(self.db, confirm_accounts=confirm_accounts)
        elif snapshot_date is not None:
            iso_date(snapshot_date)

        with self.db._connect() as conn:
            conn.execute("BEGIN")
            report = self.db.sync_status(conn)
            target_date = snapshot_date or report["latest_snapshot_date"]
            if not target_date:
                return {
                    **report,
                    "error": report.get(
                        "last_error", "暂无持仓快照，仍可按证券代码查询行情。"
                    ),
                }
            acc_rows = conn.execute(
                """
                SELECT a.broker_tag, a.broker_name, a.display_name, s.*
                FROM daily_account_snapshots s
                JOIN accounts a USING(account_key)
                WHERE s.snapshot_date = ?
                ORDER BY CAST(s.total_asset AS REAL) DESC
                """,
                (target_date,),
            ).fetchall()

            if target_date != report["latest_snapshot_date"]:
                report = {
                    "status": "complete",
                    "stale": False,
                    "latest_snapshot_date": report["latest_snapshot_date"],
                    "last_attempt_at": report["last_attempt_at"],
                    "last_success_at": report["last_success_at"],
                    **self.db.snapshot_diagnostics(acc_rows),
                }
            freshness = position_freshness(report, target_date, conn=conn)

            pos_rows = conn.execute(
                """
                SELECT a.broker_tag, a.display_name, p.*
                FROM daily_position_snapshots p
                JOIN accounts a USING(account_key)
                WHERE p.snapshot_date = ?
                ORDER BY CAST(p.market_value AS REAL) DESC
                """,
                (target_date,),
            ).fetchall()

            trade_rows = conn.execute(
                """
                SELECT a.broker_tag, a.display_name, t.*
                FROM trade_records t
                JOIN accounts a USING(account_key)
                WHERE t.trade_date = ?
                ORDER BY t.account_key, t.symbol
                """,
                (target_date,),
            ).fetchall()

        if not acc_rows:
            return {
                "status": "no_snapshot",
                "error": "指定日期没有持仓快照",
                "snapshot_date": target_date,
                "latest_snapshot_date": report["latest_snapshot_date"],
                "last_success_at": report["last_success_at"],
                "last_attempt_at": report["last_attempt_at"],
                "last_broker_sync_at": {},
                "issues": [],
                "stale": False,
            }

        def complete_total(field):
            values = [_amount(r[field]) for r in acc_rows]
            return sum(values, Decimal(0)) if None not in values else None

        total_asset = complete_total("total_asset")
        total_mv = complete_total("total_market_value")
        total_cash = complete_total("cash_balance")
        total_daily_pnl = complete_total("daily_pnl")
        total_holding_pnl = complete_total("holding_pnl")

        accounts_summary = [
            {
                "account_key": r["account_key"],
                "broker": r["broker_tag"],
                "display_name": r["display_name"],
                "total_asset": _float(r["total_asset"]),
                "market_value": _float(r["total_market_value"]),
                "cash_balance": _float(r["cash_balance"]),
                "position_ratio_pct": _float(r["position_ratio_pct"]),
                "daily_pnl": _float(r["daily_pnl"]),
                "daily_pnl_pct": _float(r["daily_pnl_pct"]),
                "holding_pnl": _float(r["holding_pnl"]),
                "last_broker_sync_at": r["last_broker_sync_at"],
                "issues": json.loads(r["issues_json"]),
            }
            for r in acc_rows
        ]

        # Build Cross-Broker Merged Exposure & Active vs Cleared split
        merged_map: dict[str, dict[str, Any]] = {}
        cleared_today: list[dict[str, Any]] = []

        for r in pos_rows:
            sym = r["symbol"]
            shares = Decimal(r["shares"] or "0")
            mv = Decimal(r["market_value"] or "0")
            cost = _amount(r["cost_price"])
            d_pnl = _amount(r["daily_pnl"])
            h_pnl = _amount(r["holding_pnl"])

            if shares == Decimal("0"):
                cleared_today.append(
                    {
                        "symbol": sym,
                        "name": r["name"],
                        "broker": r["broker_tag"],
                        "account_key": r["account_key"],
                        "close_price": _float(r["current_price"]),
                        "today_pnl": _float(d_pnl),
                        "realized_cumulative_pnl": _float(r["realized_pnl"]),
                        "holding_pnl": _float(h_pnl),
                    }
                )
                continue

            entry = merged_map.setdefault(
                sym,
                {
                    "symbol": sym,
                    "name": r["name"],
                    "asset_type": classify_asset_type(sym),
                    "current_price": _float(r["current_price"]),
                    "total_shares": Decimal("0"),
                    "total_cost_basis": Decimal("0"),
                    "total_market_value": Decimal("0"),
                    "total_daily_pnl": Decimal("0"),
                    "total_holding_pnl": Decimal("0"),
                    "brokers_breakdown": [],
                },
            )
            entry["total_shares"] += shares
            entry["total_cost_basis"] = _add(
                entry["total_cost_basis"], shares * cost if cost is not None else None
            )
            entry["total_market_value"] += mv
            entry["total_daily_pnl"] = _add(entry["total_daily_pnl"], d_pnl)
            entry["total_holding_pnl"] = _add(entry["total_holding_pnl"], h_pnl)
            entry["brokers_breakdown"].append(
                {
                    "account_key": r["account_key"],
                    "broker": r["broker_tag"],
                    "shares": float(shares),
                    "cost_price": _float(cost),
                    "market_value": float(mv),
                    "account_asset_weight_pct": _float(r["asset_weight_pct"]),
                    "holding_pnl": _float(h_pnl),
                    "holding_pnl_pct": _float(r["holding_pnl_pct"]),
                }
            )

        merged_holdings: list[dict[str, Any]] = []
        for sym, m in sorted(
            merged_map.items(), key=lambda kv: kv[1]["total_market_value"], reverse=True
        ):
            sh = m["total_shares"]
            mv = m["total_market_value"]
            cb = m["total_cost_basis"]
            avg_cost = cb / sh if cb is not None and sh > 0 else None
            combined_weight = (
                ((mv / total_asset) * Decimal("100")) if total_asset and total_asset > 0 else None
            )
            hold_pnl_pct = (
                m["total_holding_pnl"] * 100 / cb
                if cb and cb > 0 and m["total_holding_pnl"] is not None
                else None
            )
            thesis = self.memory.get_thesis(sym) if self.memory else None

            merged_holdings.append(
                {
                    "symbol": sym,
                    "name": m["name"],
                    "asset_type": m["asset_type"],
                    "is_cross_broker_shared": len(m["brokers_breakdown"]) > 1,
                    "total_shares": float(sh),
                    "weighted_cost_price": _float(avg_cost, 4),
                    "current_price": m["current_price"],
                    "total_market_value": round(float(mv), 2),
                    "combined_asset_weight_pct": _float(combined_weight, 2),
                    "daily_pnl": _float(m["total_daily_pnl"], 2),
                    "holding_pnl": _float(m["total_holding_pnl"], 2),
                    "holding_pnl_pct": _float(hold_pnl_pct, 2),
                    "brokers_breakdown": m["brokers_breakdown"],
                    "saved_thesis_summary": (
                        {
                            "thesis_health": thesis.thesis_health,
                            "core_thesis": thesis.core_thesis,
                            "target_price": thesis.target_price,
                            "stop_loss_price": thesis.stop_loss_price,
                            "next_action_plan": thesis.next_action_plan,
                            "updated_at": thesis.updated_at,
                        }
                        if thesis
                        else None
                    ),
                }
            )

        # Group stock buy/sell cash-flow rows by account, symbol and direction.
        grouped_trades: dict[str, dict[str, Any]] = {}
        for tr in trade_rows:
            k = f"{tr['account_key']}|{tr['symbol']}|{tr['direction']}"
            sh = Decimal(tr["shares"] or "0")
            amt = Decimal(tr["amount"] or "0")
            fee = _amount(tr["fee"])
            g = grouped_trades.setdefault(
                k,
                {
                    "account_key": tr["account_key"],
                    "broker": tr["broker_tag"],
                    "symbol": tr["symbol"],
                    "name": tr["name"],
                    "direction": tr["direction"],
                    "direction_label": tr["direction_label"],
                    "transaction_count": 0,
                    "total_shares": Decimal("0"),
                    "total_amount": Decimal("0"),
                    "total_fee": Decimal("0"),
                },
            )
            g["transaction_count"] += 1
            g["total_shares"] += sh
            g["total_amount"] += amt
            g["total_fee"] = _add(g["total_fee"], fee)

        today_trades_summary = []
        for g in grouped_trades.values():
            avg_p = (
                (g["total_amount"] / g["total_shares"]) if g["total_shares"] > 0 else Decimal("0")
            )
            today_trades_summary.append(
                {
                    "account_key": g["account_key"],
                    "broker": g["broker"],
                    "symbol": g["symbol"],
                    "name": g["name"],
                    "direction": g["direction"],
                    "direction_label": g["direction_label"],
                    "transaction_count": g["transaction_count"],
                    "total_shares": float(g["total_shares"]),
                    "avg_price": round(float(avg_p), 4),
                    "total_amount": round(float(g["total_amount"]), 2),
                    "fee_total": _float(g["total_fee"], 2),
                }
            )


        return {
            **report,
            **freshness,
            "snapshot_date": target_date,
            "source": "tzzb_mcp",
            "queried_at": acc_rows[0]["queried_at"],
            "combined_portfolio_overview": {
                "total_asset_cny": _float(total_asset, 2),
                "total_market_value_cny": _float(total_mv, 2),
                "total_cash_cny": _float(total_cash, 2),
                "combined_position_ratio_pct": (
                    round(float((total_mv / total_asset) * Decimal("100")), 2)
                    if total_asset and total_asset > 0 and total_mv is not None
                    else None
                ),
                "combined_daily_pnl_cny": _float(total_daily_pnl, 2),
                "combined_holding_pnl_cny": _float(total_holding_pnl, 2),
                "active_unique_symbols_count": len(merged_holdings),
                "today_cleared_symbols_count": len(cleared_today),
            },
            "accounts": accounts_summary,
            "merged_active_holdings": merged_holdings,
            "today_cleared_positions": cleared_today,
            "today_trades_summary": today_trades_summary,
            "persistent_memory": self.persistent_memory(recent_journal_limit),
            "harness_writeback_reminder": (
                "【强制记忆契约】在本轮分析或与用户讨论结束前，必须调用 `memory_record_turn` "
                "（或 CLI `stock-copilot memory record-turn`）将本轮核心研判与决策结论沉淀回仓库；"
                "若涉及个股逻辑/目标止损位更新，同步调用 `memory_upsert_thesis`。"
            ),
        }

    def persistent_memory(self, limit):
        if not self.memory:
            return None
        return {
            "investor_profile": self.memory.get_profile().model_dump(),
            "recent_decision_journal": [j.model_dump() for j in self.memory.query_journal(limit=limit)],
        }

    def get_intraday_pulse(self, symbols: str = "ALL", include_market_breadth: bool = True, *, watch=False) -> dict:
        source = {}
        if symbols.strip().upper() == "MARKET":
            targets = []
        elif symbols.strip().upper() == "ALL":
            if not self.db:
                return {"error": "未授权读取持仓，请指定证券代码"}
            with self.db._connect() as conn:
                conn.execute("BEGIN")
                report = self.db.sync_status(conn)
                day = report["latest_snapshot_date"]
                if not day:
                    return {**report, "error": "暂无持仓快照，请先同步"}
                targets = [r[0] for r in conn.execute(
                    "SELECT DISTINCT symbol FROM daily_position_snapshots "
                    "WHERE snapshot_date=? AND CAST(shares AS REAL)>0 ORDER BY symbol", (day,)
                )]
                source = {**report, **position_freshness(report, conn=conn), "snapshot_date": day}
        else:
            targets = symbols.split(",")
        targets = list(dict.fromkeys(canonical_symbol(s) for s in targets))
        if len(targets) > 100:
            raise ValueError("一次最多查询 100 个标的，请分批查询")
        return {**source, **intraday_pulse(self.market.cache_dir, targets, include_market_breadth, watch)}

    def get_stock_dossiers(
        self,
        symbols: list[str] | None = None,
        snapshot_date: str | None = None,
        force_refresh_market: bool = False,
        include_web_search: bool = False,
    ) -> dict[str, Any]:
        """Fetch 4D market intelligence + holding position + memory history for target symbols."""
        if include_web_search and not self.db:
            return {"error": "未授权使用外部搜索"}
        portfolio_ctx = self.get_portfolio_context(snapshot_date=snapshot_date, sync_first=False)
        all_positions = not symbols or symbols == ["ALL"]
        if "error" in portfolio_ctx and (all_positions or snapshot_date is not None):
            return portfolio_ctx
        holdings_by_sym = {h["symbol"]: h for h in portfolio_ctx.get("merged_active_holdings", [])}
        cleared_by_sym = {c["symbol"]: c for c in portfolio_ctx.get("today_cleared_positions", [])}

        if all_positions:
            target_symbols = list(holdings_by_sym.keys())
        else:
            target_symbols = [canonical_symbol(s) for s in symbols if s.strip()]

        results: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(target_symbols)))) as pool:
            fut_map = {
                pool.submit(
                    self.market.build_dossier, sym, force_refresh_market, include_web_search
                ): sym
                for sym in target_symbols
            }
            for fut in as_completed(fut_map):
                sym = fut_map[fut]
                try:
                    market_data = fut.result()
                except Exception as exc:
                    market_data = {"symbol": sym, "error": str(exc)}

                thesis = self.memory.get_thesis(sym) if self.memory else None
                past_turns = self.memory.query_journal(symbol=sym, limit=5) if self.memory else []
                results[sym] = {
                    "symbol": sym,
                    "user_position_context": holdings_by_sym.get(sym) or cleared_by_sym.get(sym),
                    "saved_thesis_card": thesis.model_dump() if thesis else None,
                    "historical_discussions": [t.model_dump() for t in past_turns],
                    "market_4d_dossier": market_data,
                }

        # Preserve requested/weight ordering
        ordered = [results[s] for s in target_symbols if s in results]
        return {
            **{
                key: portfolio_ctx[key]
                for key in (
                    "status",
                    "stale",
                    "last_error",
                    "last_success_at",
                    "last_attempt_at",
                    "latest_snapshot_date",
                    "last_broker_sync_at",
                    "issues",
                    "missing_accounts",
                    "added_accounts",
                    "confirmation_token",
                    "queried_at",
                    "positions_recent",
                    "broker_age_seconds",
                    "broker_warnings",
                    "sellable_verified",
                    "unmatched_memos",
                )
                if key in portfolio_ctx
            },
            "snapshot_date": portfolio_ctx.get("snapshot_date"),
            "count": len(ordered),
            "dossiers": ordered,
        }
