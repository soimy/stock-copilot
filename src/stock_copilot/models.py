"""Canonical portfolio, position, trade, and verification domain models."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field


class BrokerAccount(BaseModel):
    """Normalized broker or manual ledger account."""

    account_key: str = Field(description="Unique composite ID, e.g. common:1")
    account_type: Literal["common", "rzrq", "manual"] = "common"
    fund_key: str = ""
    manual_id: str = ""
    rzrq_fund_key: str = ""
    broker_name: str = ""
    display_name: str = ""
    qsid: str = ""
    broker_tag: str = Field(
        default="未知券商",
        description="Broker or account label reported by the ledger",
    )


class PositionItem(BaseModel):
    """Normalized stock/ETF position holding record."""

    symbol: str = Field(description="Standardized code with suffix, e.g. 601166.SH")
    code: str
    market: str = ""
    name: str
    shares: Decimal
    cost_price: Decimal | None = None
    current_price: Decimal
    market_value: Decimal
    daily_pnl: Decimal | None = None
    daily_pnl_pct: Decimal | None = Field(
        default=None, description="Percentage points, e.g. 1.25 means +1.25%"
    )
    holding_pnl: Decimal | None = Field(
        default=None, description="Floating P&L on current shares"
    )
    holding_pnl_pct: Decimal | None = Field(
        default=None, description="Floating P&L percentage points"
    )
    cumulative_pnl: Decimal | None = Field(
        default=None, description="Total cumulative P&L including realized if available"
    )
    cumulative_pnl_pct: Decimal | None = None
    realized_pnl: Decimal | None = None
    position_weight_pct: Decimal | None = Field(
        default=None, description="Share of total stock market value (%)"
    )
    asset_weight_pct: Decimal | None = Field(
        default=None, description="Share of total account assets (%)"
    )
    stock_account: str | None = None
    hold_days: int | None = Field(default=None, description="Holding duration in days")
    is_cleared: bool = Field(
        default=False, description="True when position shares == 0 (closed/liquidated today)"
    )
    raw_fields: dict[str, Any] = Field(default_factory=dict)


class TradeItem(BaseModel):
    """Normalized daily or historical trade execution record."""

    trade_id: str
    trade_date: str
    trade_time: str = ""
    symbol: str
    code: str
    market: str = ""
    name: str = ""
    direction: Literal["BUY", "SELL", "OTHER"] = "OTHER"
    direction_label: str = ""
    price: Decimal
    shares: Decimal
    amount: Decimal
    fee: Decimal | None = None
    remain_shares_after: Decimal | None = None
    raw_fields: dict[str, Any] = Field(default_factory=dict)


class ValidationIssue(BaseModel):
    """Data reconciliation warning or error."""

    severity: Literal["INFO", "WARN", "ERROR"]
    code: str
    message: str


class AccountSnapshot(BaseModel):
    """Point-in-time snapshot of a single broker account."""

    snapshot_date: str
    queried_at: str
    last_broker_sync_at: str | None = None
    account: BrokerAccount
    cash_balance: Decimal | None = None
    total_market_value: Decimal | None = None
    total_asset: Decimal | None = None
    total_liability: Decimal | None = None
    position_ratio_pct: Decimal | None = None
    daily_pnl: Decimal | None = None
    daily_pnl_pct: Decimal | None = None
    holding_pnl: Decimal | None = None
    cumulative_pnl: Decimal | None = None
    positions: list[PositionItem] = Field(default_factory=list)
    today_trades: list[TradeItem] = Field(default_factory=list)
    issues: list[ValidationIssue] = Field(default_factory=list)


class SyncBatchResult(BaseModel):
    """Complete multi-account sync and verification result."""

    snapshot_date: str
    queried_at: str
    source: str = "tzzb_mcp"
    accounts: list[AccountSnapshot] = Field(default_factory=list)
    total_asset_cny: Decimal = Decimal("0")
    total_market_value_cny: Decimal = Decimal("0")
    total_cash_cny: Decimal = Decimal("0")
    total_daily_pnl_cny: Decimal | None = None
    total_holding_pnl_cny: Decimal | None = None
    passed_verification: bool = True
