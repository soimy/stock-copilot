"""Deterministic financial reconciliation and freshness validator."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from .models import AccountSnapshot, PositionItem, SyncBatchResult, ValidationIssue


def validate_position(pos: PositionItem) -> list[ValidationIssue]:
    """Verify mathematical consistency of an individual holding."""
    issues: list[ValidationIssue] = []

    if pos.shares < Decimal("0"):
        issues.append(
            ValidationIssue(
                severity="WARN",
                code="NEGATIVE_SHARES",
                message=f"{pos.symbol} ({pos.name}) 持仓份额为负数: {pos.shares}",
            )
        )

    if pos.current_price < Decimal("0") or pos.market_value < Decimal("0"):
        issues.append(
            ValidationIssue(
                severity="ERROR",
                code="NEGATIVE_PRICE_OR_VALUE",
                message=f"{pos.symbol} ({pos.name}) 现价({pos.current_price})或市值({pos.market_value})异常为负",
            )
        )

    expected_mv = pos.shares * pos.current_price
    # Allow small rounding tolerance (e.g., ETF 3-decimal prices or HKD conversion)
    if abs(expected_mv - pos.market_value) > max(
        Decimal("1.00"), pos.market_value * Decimal("0.002")
    ):
        issues.append(
            ValidationIssue(
                severity="ERROR",
                code="POSITION_MV_MISMATCH",
                message=(
                    f"{pos.symbol} ({pos.name}) 份额×现价={expected_mv:.2f} "
                    f"与账本市值={pos.market_value:.2f} 存在偏差（可能为港股汇率折算或债券计息）"
                ),
            )
        )

    if pos.cost_price is not None and pos.holding_pnl is not None and pos.shares > Decimal("0"):
        expected_hold_pnl = (pos.current_price - pos.cost_price) * pos.shares
        # Broker cost price is often rounded to 3 decimals, allow reasonable rounding delta
        tolerance = max(Decimal("5.00"), pos.shares * Decimal("0.005"))
        if abs(expected_hold_pnl - pos.holding_pnl) > tolerance:
            issues.append(
                ValidationIssue(
                    severity="INFO",
                    code="COST_ROUNDING_DELTA",
                    message=(
                        f"{pos.symbol} ({pos.name}) (现价-成本)×份额={expected_hold_pnl:.2f} "
                        f"与账本持仓盈亏={pos.holding_pnl:.2f} 差额 {abs(expected_hold_pnl - pos.holding_pnl):.2f} "
                        f"（通常源于账本展示成本价四舍五入或含已实现分摊税费）"
                    ),
                )
            )

    if pos.cost_price is None and not pos.is_cleared:
        issues.append(
            ValidationIssue(
                severity="WARN",
                code="MISSING_COST_PRICE",
                message=f"{pos.symbol} ({pos.name}) 缺少成本价字段",
            )
        )

    if pos.daily_pnl is None:
        issues.append(
            ValidationIssue(
                severity="WARN",
                code="MISSING_DAILY_PNL",
                message=f"{pos.symbol} ({pos.name}) 缺少当日盈亏字段",
            )
        )

    return issues


def validate_account_snapshot(snapshot: AccountSnapshot) -> list[ValidationIssue]:
    """Run full reconciliation checks on a single account snapshot."""
    issues: list[ValidationIssue] = list(snapshot.issues)

    for pos in snapshot.positions:
        issues.extend(validate_position(pos))

    sum_pos_mv = sum((p.market_value for p in snapshot.positions), Decimal("0"))
    if snapshot.total_market_value is not None:
        diff_mv = abs(sum_pos_mv - snapshot.total_market_value)
        tolerance = max(Decimal("2.00"), snapshot.total_market_value * Decimal("0.005"))
        if diff_mv > tolerance or (not snapshot.positions and diff_mv):
            issues.append(
                ValidationIssue(
                    severity="ERROR",
                    code="TOTAL_MV_MISMATCH",
                    message=(
                        f"持仓明细市值合计({sum_pos_mv:.2f}) 与账户总市值({snapshot.total_market_value:.2f}) "
                        f"相差 {diff_mv:.2f}（可能含有场内基金/逆回购/理财未计入股票列表）"
                    ),
                )
            )

    if (
        snapshot.cash_balance is not None
        and snapshot.total_market_value is not None
        and snapshot.total_asset is not None
    ):
        liability = snapshot.total_liability or Decimal("0")
        expected_asset = snapshot.cash_balance + snapshot.total_market_value - liability
        diff_asset = abs(expected_asset - snapshot.total_asset)
        if diff_asset > max(Decimal("2.00"), snapshot.total_asset * Decimal("0.005")):
            issues.append(
                ValidationIssue(
                    severity="INFO",
                    code="ASSET_COMPOSITION_DIFF",
                    message=(
                        f"现金({snapshot.cash_balance:.2f})+股票市值({snapshot.total_market_value:.2f})"
                        f"-负债({liability:.2f})={expected_asset:.2f} 与总资产({snapshot.total_asset:.2f}) "
                        f"差额 {diff_asset:.2f}（可能含国债逆回购、现金理财或基金市值）"
                    ),
                )
            )

    # Check broker sync timestamp freshness
    if snapshot.last_broker_sync_at:
        try:
            sync_dt = datetime.fromisoformat(snapshot.last_broker_sync_at)
            sync_date_str = sync_dt.strftime("%Y-%m-%d")
            if sync_date_str < snapshot.snapshot_date:
                issues.append(
                    ValidationIssue(
                        severity="INFO",
                        code="SYNC_TIMESTAMP_OLDER_THAN_TODAY",
                        message=(
                            f"该账户最近一次向券商同步交割单时间为 {snapshot.last_broker_sync_at}。"
                            f"若今日有买卖交易，请在同花顺投资账本点击「同步」后重拉。"
                        ),
                    )
                )
        except ValueError:
            pass
    else:
        issues.append(
            ValidationIssue(
                severity="WARN",
                code="MISSING_SYNC_TIMESTAMP",
                message="未获取到账户最后同步时间戳 (lastSyncTime)",
            )
        )

    # Preserve upstream warnings without duplicating them on a repeated validation.
    snapshot.issues = list({(i.severity, i.code, i.message): i for i in issues}.values())
    return snapshot.issues


def finalize_batch_verification(batch: SyncBatchResult) -> SyncBatchResult:
    """Aggregate cross-account totals and determine overall verification status."""
    total_asset = Decimal("0")
    total_mv = Decimal("0")
    total_cash = Decimal("0")
    total_daily_pnl = Decimal("0")
    total_holding_pnl = Decimal("0")
    has_error = False

    for snap in batch.accounts:
        validate_account_snapshot(snap)
        total_asset += snap.total_asset or Decimal("0")
        total_mv += snap.total_market_value or Decimal("0")
        total_cash += snap.cash_balance or Decimal("0")
        total_daily_pnl = (
            total_daily_pnl + snap.daily_pnl
            if total_daily_pnl is not None and snap.daily_pnl is not None
            else None
        )
        total_holding_pnl = (
            total_holding_pnl + snap.holding_pnl
            if total_holding_pnl is not None and snap.holding_pnl is not None
            else None
        )
        if any(i.severity == "ERROR" for i in snap.issues):
            has_error = True

    batch.total_asset_cny = total_asset
    batch.total_market_value_cny = total_mv
    batch.total_cash_cny = total_cash
    batch.total_daily_pnl_cny = total_daily_pnl
    batch.total_holding_pnl_cny = total_holding_pnl
    batch.passed_verification = batch.passed_verification and not has_error and bool(batch.accounts)
    return batch
