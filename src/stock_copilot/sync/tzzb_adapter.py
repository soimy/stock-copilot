"""Read-only stock accounts from the official TZZB Streamable HTTP MCP server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ..auth import authorized_write, tool_access
from ..config import iso_date
from ..ledger_db import LedgerDatabase, SyncRejected
from ..market.dossier import canonical_symbol
from ..models import (
    AccountSnapshot,
    BrokerAccount,
    PositionItem,
    SyncBatchResult,
    TradeItem,
)
from .oauth import (
    MCP_URL, BrokerError, ReauthorizationRequired, access_token, broker_lock,
    mark_reauthorization_required,
)

CN_TZ = timezone(timedelta(hours=8))
GROUPS = {
    "fund_key": ("common", "fundKey"),
    "rzrq_fund_key": ("rzrq", "rzrqFundKey"),
    "manual_id": ("manual", "manualId"),
}


def number(value: Any) -> Decimal:
    n = Decimal(str(value).strip().replace(",", ""))
    if not n.is_finite():
        raise ValueError("无效的数字")
    return n


def optional(value: Any, factor: int = 1) -> Decimal | None:
    if value is None or str(value).strip() in ("", "-", "--"):
        return None
    return number(value) * factor


def accounts(data: dict) -> list[tuple[BrokerAccount, str | None]]:
    result = {}
    for group, (kind, param) in GROUPS.items():
        for row in data.get(group, []):
            identifier = str(row["id"] or "").strip()
            if not identifier or row.get("param", param) != param:
                raise BrokerError("账本账户参数不匹配")
            key = f"{kind}:{identifier}"
            label = row.get("name") or key
            account = BrokerAccount(
                account_type=kind,
                account_key=key,
                display_name=label,
                broker_tag=label,
                **{group: identifier},
            )
            result[key] = account, row.get("lastSyncTime")
    if not result:
        raise BrokerError("未找到可同步的股票账户，请核对投资账本授权和账户绑定")
    return list(result.values())


async def _call(session: ClientSession, tool: str, **args: str) -> dict:
    result = await session.call_tool(tool, args)
    if result.is_error:
        raise BrokerError(f"投资账本工具 {tool} 返回错误，本次未更新")
    data = result.structured_content
    if data is None and len(result.content) == 1 and result.content[0].type == "text":
        data = json.loads(result.content[0].text, parse_float=Decimal)
    if not isinstance(data, dict) or data.get("error"):
        raise BrokerError(f"投资账本工具 {tool} 数据无效，本次未更新")
    return data


def _params(account):
    return dict(fundKey=account.fund_key, rzrqFundKey=account.rzrq_fund_key, manualId=account.manual_id)


async def _trades(session, account_key: str, start: str, end: str, params: dict) -> list[TradeItem]:
    seen = {}
    max_page = None
    trades = []
    directions = {"买入": "BUY", "卖出": "SELL", "证券买入": "BUY", "证券卖出": "SELL"}
    for page in range(1, 101):
        history = await _call(
            session,
            "queryMoneyHistory",
            **params,
            page=str(page),
            count="200",
            startDate=start,
            endDate=end,
        )
        rows = history["list"]
        if page == 1 and rows == [] and int(history["maxPage"]) == 0:
            return []
        if int(history["page"]) != page or not isinstance(rows, list) or not rows:
            raise BrokerError("投资账本流水分页异常")
        if max_page is None:
            max_page = int(history["maxPage"])
        if max_page != int(history["maxPage"]) or max_page < page:
            raise BrokerError("投资账本流水页数不一致")
        for row in rows:
            label = row["opName"]
            if label not in directions:
                continue  # Deposits, dividends, etc. are not buy/sell executions.
            raw = str(row["entryDate"])
            if len(raw) == 8 and raw.isdigit():
                raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
            try:
                day = iso_date(raw)
            except ValueError:
                raise BrokerError("投资账本流水日期格式无效") from None
            if not start <= day <= end:
                raise BrokerError("投资账本流水日期不一致")
            code = row["stockCode"]
            shares, price = abs(number(row["entryCount"])), number(row["entryPrice"])
            fee = optional(row.get("feeTotal"))
            # TZZB may omit execution IDs. Preserve identical fills across page reordering.
            signature = (code, directions[label], str(shares.normalize()), str(price.normalize()),
                         str(fee.normalize()) if fee is not None else None)
            digest = hashlib.sha256(json.dumps(signature).encode()).hexdigest()[:24]
            key = f"{account_key}:{day}:{digest}"
            seen[key] = seen.get(key, 0) + 1
            trades.append(
                TradeItem(
                    trade_id=f"{key}:{seen[key]}",
                    trade_date=day,
                    symbol=canonical_symbol(code),
                    code=code,
                    name=row["stockName"],
                    direction=directions[label],
                    direction_label=label,
                    shares=shares,
                    price=price,
                    amount=shares * price,
                    fee=fee,
                )
            )
        if page >= int(history["maxPage"]):
            return trades
    raise BrokerError("投资账本流水超出分页上限，本次未更新")


async def _snapshot(
    session, account: BrokerAccount, last_sync: str | None, now: datetime
) -> AccountSnapshot:
    day = now.date().isoformat()
    params = _params(account)
    data = await _call(session, "queryStockPosition", **params)
    assets, mv = number(data["totalAsset"]), number(data["totalMarketValue"])
    rows = data["holdings"]
    if not isinstance(rows, list):
        raise BrokerError("投资账本持仓明细不完整，本次未更新")
    daily = await _call(session, "queryDayProfitSummary", **params, fundId="", custId="", date=day)
    table = daily["profitlossCode"]
    profits = {}
    # On dates without stock data TZZB returns [] instead of its columns/rows table.
    daily_rows = [] if table == [] else table["rows"]
    for values in daily_rows:
        item = dict(zip(table["columns"], values, strict=True))
        profits[item["code"]] = item
    summary = await _call(
        session, "queryPnlSummary", **params, fundId="", custId="", startDate=day, endDate=day
    )
    has_day = bool(profits) and any(
        str(r["time"]).replace("-", "") == day.replace("-", "") for r in summary["netValueTrend"]
    )
    positions = []
    for row in rows:
        code = row["stockCode"]
        shares = number(row["holdQuantity"])
        value = number(row["marketValue"])
        profit = profits.get(code, {})
        positions.append(
            PositionItem(
                symbol=canonical_symbol(code),
                code=code,
                name=row["stockName"],
                shares=shares,
                is_cleared=shares == 0,
                market_value=value,
                current_price=number(row["currentPrice"]),
                cost_price=optional(row.get("costPrice")),
                holding_pnl=optional(row.get("holdProfit")),
                holding_pnl_pct=optional(row.get("holdRate"), 100),
                daily_pnl=optional(profit.get("profitloss")),
                daily_pnl_pct=optional(profit.get("profitloss_rate"), 100),
                hold_days=optional(row.get("holdDays")),
                asset_weight_pct=100 * value / assets if assets > 0 else None,
                position_weight_pct=100 * value / mv if mv > 0 else None,
            )
        )
    active = [p.holding_pnl for p in positions if not p.is_cleared]
    return AccountSnapshot(
        account=account,
        snapshot_date=day,
        queried_at=now.isoformat(timespec="seconds"),
        last_broker_sync_at=last_sync,
        total_asset=assets,
        total_market_value=mv,
        cash_balance=number(data["availableFunds"]),
        total_liability=optional(data.get("totalLiability")),
        position_ratio_pct=100 * mv / assets if assets > 0 else None,
        daily_pnl=optional(summary["totalProfitLoss"]) if has_day else None,
        daily_pnl_pct=optional(summary["totalReturnRate"], 100) if has_day else None,
        holding_pnl=sum(active, Decimal(0)) if None not in active else None,
        positions=positions,
        today_trades=await _trades(session, account.account_key, day, day, params),
    )


class BrokerUnauthorized(Exception):
    """Only a broker HTTP 401 warrants a refresh, never a local permission error."""


async def _fetch(token: str, dates: tuple[str, str] | None = None) -> SyncBatchResult | dict:
    now = datetime.now(CN_TZ)
    rejected = False

    async def on_response(response):
        nonlocal rejected
        if response.status_code == 401:
            rejected = True

    try:
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            trust_env=False,
            event_hooks={"response": [on_response]},
        ) as client:
            async with streamable_http_client(MCP_URL, http_client=client) as (rx, tx):
                async with ClientSession(rx, tx) as session:
                    await session.initialize()
                    data = await _call(session, "promptAccountSelection", scope="all")
                    if dates:
                        records = []
                        times = {}
                        for acc, last_sync in accounts(data):
                            key = acc.account_key
                            times[key] = last_sync
                            rows = await _trades(session, key, *dates, _params(acc))
                            records.extend({"account_key": key, **r.model_dump(mode="json")} for r in rows)
                        return {"source": "tzzb_mcp", "last_broker_sync_at": times, "trades": records}
                    snapshots = [
                        await _snapshot(session, acc, last_sync, now)
                        for acc, last_sync in accounts(data)
                    ]
    except Exception:
        if rejected:
            raise BrokerUnauthorized from None
        raise
    return SyncBatchResult(
        snapshot_date=now.date().isoformat(),
        queried_at=now.isoformat(timespec="seconds"),
        accounts=snapshots,
    )


def _authorized_fetch(*args):
    """Caller holds broker_lock. Never expose transport exceptions to clients."""
    try:
        token, refreshed = access_token()
        try:
            return asyncio.run(_fetch(token, *args))
        except BrokerUnauthorized:
            if refreshed:
                raise
            token, _ = access_token(refresh=True)
            return asyncio.run(_fetch(token, *args))
    except (BrokerUnauthorized, ReauthorizationRequired):
        try:
            mark_reauthorization_required()
        except (OSError, ValueError, KeyError, OverflowError):
            raise BrokerError("未能保存授权失效状态，请检查本地授权文件。") from None
        raise ReauthorizationRequired() from None
    except Exception as exc:
        while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        if isinstance(exc, BrokerError):
            raise exc from None
        raise BrokerError("同花顺 MCP 同步失败，原快照未更新。请检查网络、授权或账本数据格式") from None


def trade_history(start: str, end: str, local: bool = False) -> dict:
    if iso_date(start) > iso_date(end) or end > datetime.now(CN_TZ).date().isoformat():
        raise ValueError("流水日期须满足开始日期 ≤ 结束日期 ≤ 今天")
    db = LedgerDatabase()
    if local:
        with db._connect() as conn:
            conn.execute("BEGIN")
            dates = [row[0] for row in conn.execute(
                "SELECT DISTINCT snapshot_date FROM daily_account_snapshots "
                "WHERE snapshot_date BETWEEN ? AND ? ORDER BY snapshot_date", (start, end)
            )]
            trades = [dict(row) for row in conn.execute(
                "SELECT trade_id, account_key, trade_date, symbol, code, name, direction, "
                "direction_label, shares, price, amount, fee FROM trade_records "
                "WHERE trade_date BETWEEN ? AND ? ORDER BY trade_date, account_key, trade_id",
                (start, end)
            )]
        data = {"source": "local", "snapshot_dates": dates, "trades": trades}
    else:
        with broker_lock():
            data = _authorized_fetch((start, end))
            baseline = db.sync_status()["last_broker_sync_at"].keys()
            current = data["last_broker_sync_at"].keys()
            if baseline - current:
                raise BrokerError("账户发生变更，请先核对同步差异。", {
                    "status": "partial", "missing_accounts": sorted(baseline - current),
                    "added_accounts": sorted(current - baseline),
                })
    return {"start": start, "end": end, "count": len(data["trades"]), **data}


def sync_portfolio(
    db: LedgerDatabase, *, confirm_accounts: str | None = None
) -> tuple[SyncBatchResult, dict]:
    """Serialize refresh and commit per workspace. Record failures without replacing data."""
    access = tool_access.get()
    with broker_lock():
        if access and not access.valid():
            raise BrokerError("账本授权已失效")
        try:
            batch = _authorized_fetch()
            with authorized_write():
                report = db.save_batch(batch, confirm_accounts=confirm_accounts)
            return batch, report
        except BrokerError as exc:
            message = str(exc)
        except SyncRejected as exc:
            raise BrokerError(str(exc), exc.report) from None
        except sqlite3.Error:
            message = "台账写入失败，原快照未更新。"
        try:
            with authorized_write():
                report = db.record_failure(message)
        except sqlite3.Error:
            raise BrokerError(f"{message} 同步报告未能保存。") from None
        raise BrokerError(message, report) from None
