"""Tests for cross-harness MemoryStore, CopilotContextService, and MCP tool surface."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from stock_copilot.auth import KeyStore, bind_workspace
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.ledger_db import LedgerDatabase
from stock_copilot.mcp_server import mcp
from stock_copilot.memory.store import MemoryStore
from stock_copilot.models import (
    AccountSnapshot,
    BrokerAccount,
    PositionItem,
    SyncBatchResult,
    TradeItem,
)


def test_memory_store_dual_persistence_and_fts(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    vault_dir = tmp_path / "memory"
    store = MemoryStore(db_path=db_path, vault_dir=vault_dir)

    assert not store.get_profile().account_strategies
    prof = store.update_profile(
        {
            "risk_tolerance": "示例偏好",
            "account_strategies": {"测试账户 A": "策略 A", "测试账户 B": "策略 B"},
            "standing_rules": ["测试规则一", "测试规则二"],
        },
        harness="claude-code",
    )
    assert prof.last_updated_by_harness == "claude-code"
    assert (vault_dir / "investor_profile.md").exists()

    card = store.upsert_thesis(
        {
            "symbol": "600001",
            "name": "示例股票 A",
            "core_thesis": "示例公司发布新产品",
            "thesis_health": "STRENGTHENED",
            "target_price": 185.0,
            "stop_loss_price": 152.0,
            "bull_factors": ["Q3扣非高增", "放量突破均线多头"],
            "bear_risks": ["短期PE偏高波动加大"],
        },
        harness="antigravity",
    )
    assert card.symbol == "600001.SH"
    assert (vault_dir / "theses" / "600001.SH.md").exists()

    rec = store.record_turn(
        {
            "session_date": "2026-12-16",
            "harness": "antigravity",
            "turn_type": "DAILY_POST_MARKET_REVIEW",
            "related_symbols": ["600001", "510001"],
            "user_input_summary": "检查测试账户的移动止盈计划",
            "discussion_and_rationale": "合成数据用于检验移动止盈计划的存储和检索",
            "decisions": [
                {
                    "symbol": "600001",
                    "name": "示例股票 A",
                    "verdict": "HOLD",
                    "trigger_condition": "跌破155元减仓1/3",
                    "rationale": "测试移动止盈条件",
                }
            ],
            "follow_up_watch_items": ["观察示例ETF折溢价与成交量"],
        }
    )
    assert rec.turn_id
    assert (vault_dir / "journal" / "2026-12-16.md").exists()

    # Verify auto-sync into thesis card's next_action_plan
    updated_card = store.get_thesis("600001.SH")
    assert updated_card is not None
    assert "跌破155元减仓1/3" in updated_card.next_action_plan

    # Verify FTS5 full-text search across harnesses
    hits = store.query_journal(keyword="移动止盈")
    assert len(hits) == 1
    assert hits[0].harness == "antigravity"


def test_cross_broker_merged_context_and_mcp_tools(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    vault_dir = tmp_path / "memory"
    db = LedgerDatabase(db_path=db_path)
    mem = MemoryStore(db_path=db_path, vault_dir=vault_dir)

    # Seed two accounts sharing 510001.SH
    s1 = AccountSnapshot(
        snapshot_date="2026-12-16",
        queried_at="2026-12-16T15:45:00+08:00",
        account=BrokerAccount(
            account_key="common:1", fund_key="1", broker_tag="测试券商 A", display_name="测试账户 A"
        ),
        cash_balance=Decimal("20000"),
        total_market_value=Decimal("80000"),
        total_asset=Decimal("100000"),
        daily_pnl=Decimal("1000"),
        holding_pnl=Decimal("30000"),
        positions=[
            PositionItem(
                symbol="510001.SH",
                code="510001",
                name="示例ETF",
                shares=Decimal("80000"),
                cost_price=Decimal("0.50"),
                current_price=Decimal("1.00"),
                market_value=Decimal("80000"),
                daily_pnl=Decimal("1000"),
                holding_pnl=Decimal("40000"),
            )
        ],
        today_trades=[
            TradeItem(
                trade_id="t1",
                trade_date="2026-12-16",
                symbol="000002.SZ",
                code="000002",
                name="示例股票 B",
                direction="SELL",
                direction_label="证券卖出",
                price=Decimal("49.78"),
                shares=Decimal("1000"),
                amount=Decimal("49780"),
            )
        ],
    )
    s2 = AccountSnapshot(
        snapshot_date="2026-12-16",
        queried_at="2026-12-16T15:45:00+08:00",
        account=BrokerAccount(
            account_key="common:2", fund_key="2", broker_tag="测试券商 B", display_name="测试账户 B"
        ),
        cash_balance=Decimal("10000"),
        total_market_value=Decimal("40000"),
        total_asset=Decimal("50000"),
        daily_pnl=Decimal("500"),
        holding_pnl=Decimal("16000"),
        positions=[
            PositionItem(
                symbol="510001.SH",
                code="510001",
                name="示例ETF",
                shares=Decimal("40000"),
                cost_price=Decimal("0.60"),
                current_price=Decimal("1.00"),
                market_value=Decimal("40000"),
                daily_pnl=Decimal("500"),
                holding_pnl=Decimal("16000"),
            )
        ],
    )
    db.save_batch(
        SyncBatchResult(
            snapshot_date="2026-12-16",
            queried_at="2026-12-16T15:45:00+08:00",
            accounts=[s1, s2],
        )
    )

    store = KeyStore()
    key = store.issue()
    with bind_workspace(lambda: store.authenticate(key["api_key"])):
        ctx_svc = CopilotContextService(ledger_db=db, memory_store=mem)
        brief = ctx_svc.get_portfolio_context()
    assert brief["combined_portfolio_overview"]["total_asset_cny"] == 150000.0
    merged = brief["merged_active_holdings"]
    assert len(merged) == 1
    assert merged[0]["symbol"] == "510001.SH"
    assert merged[0]["is_cross_broker_shared"] is True
    assert merged[0]["total_shares"] == 120000.0
    assert merged[0]["combined_asset_weight_pct"] == 80.0
    assert len(brief["today_trades_summary"]) == 1

    # Verify MCP server registers all 7 tools
    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert {
        "copilot_sync_portfolio",
        "copilot_get_daily_brief",
        "copilot_get_stock_dossiers",
        "memory_query",
        "memory_update_profile",
        "memory_upsert_thesis",
        "memory_record_turn",
    }.issubset(tool_names)
