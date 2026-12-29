"""Read-only event study of journal decisions and separately observed local trades."""

from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from math import comb

import numpy as np

from .market.dossier import canonical_symbol
from .market.risk import BENCHMARK, SymbolMismatch, closed_days, drawdown, pct, price_panel
from .market.session import CN_TZ
from .sync.tzzb_adapter import trade_history

HORIZONS = (5, 20, 60)
DIRECTIONS = {"BUY_ADD": "BUY", "REDUCE_RISK": "SELL", "TRIM_PROFIT": "SELL", "STOP_LOSS": "SELL"}


def _cn_time(value):
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(CN_TZ) if stamp.tzinfo else stamp.replace(tzinfo=CN_TZ)


def _start(turn, days):
    try:
        stamp = _cn_time(turn.created_at)
    except (ValueError, OverflowError):
        return None
    # A backdated session cannot move an observation before the journal entry.
    day = max(turn.session_date, stamp.date().isoformat())
    return bisect_right(days, day) if day >= days[0] else None


def _outcome(panel, symbol, start, n):
    if start + n >= len(panel):
        return {"status": "pending"}
    window = panel.iloc[start:start + n + 1]
    result = {"start": window.index[0], "end": window.index[-1]}
    prices = window[symbol].to_numpy()
    if np.isnan(prices).any():
        return {**result, "status": "missing_prices"}
    change = prices[-1] / prices[0] - 1
    result.update(return_pct=pct(change), max_drawdown_pct=drawdown(prices))
    index = window[BENCHMARK].to_numpy()
    if np.isnan(index).any():
        return {**result, "status": "missing_benchmark"}
    benchmark = index[-1] / index[0] - 1
    return {**result, "status": "complete", "benchmark_pct": pct(benchmark),
            "excess_pct": pct(change - benchmark)}


def _by_verdict(items):
    groups = defaultdict(list)
    for item in items:
        for horizon, outcome in item.get("outcomes", {}).items():
            if outcome["status"] == "complete":
                groups[item["verdict"], horizon].append(outcome)
    summary = []
    for (verdict, horizon), rows in sorted(groups.items()):
        # Choose non-overlapping windows by date alone, before inspecting their signs.
        end = ""
        sample = []
        for row in sorted(rows, key=lambda x: x["start"]):
            if row["start"] >= end:
                sample.append(row["excess_pct"])
                end = row["end"]
        wins = sum(x > 0 for x in sample)
        n = sum(x != 0 for x in sample)
        p = None
        if n:
            tail = sum(comb(n, i) for i in range(min(wins, n - wins) + 1))
            p = min(1.0, 2 * tail / 2**n)
        summary.append({
            "verdict": verdict, "horizon": horizon, "count": len(rows),
            "mean_return_pct": round(sum(x["return_pct"] for x in rows) / len(rows), 6),
            "mean_excess_pct": round(sum(x["excess_pct"] for x in rows) / len(rows), 6),
            "nonoverlap_nonzero": n, "outperform_count": wins,
            "sign_test_p": p, "bonferroni_p": min(1, p * len(groups)) if p is not None else None,
        })
    return summary


def _closing_snapshot(row, day):
    try:
        synced = _cn_time(row["last_broker_sync_at"])
        queried = _cn_time(row["queried_at"])
        return (synced.date().isoformat() == day == queried.date().isoformat()
                and synced.hour >= 15 and synced <= queried <= datetime.now(CN_TZ))
    except (TypeError, ValueError, OverflowError):
        return False


def _account_performance(db, days):
    """Chain verified consecutive closes only. External flows are assumed at day end."""
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT snapshot_date, account_key, total_asset, daily_pnl, queried_at, last_broker_sync_at "
            "FROM daily_account_snapshots WHERE snapshot_date BETWEEN ? AND ?", (days[0], days[-1])
        ).fetchall()
    snapshots = defaultdict(dict)
    for row in rows:
        snapshots[row["snapshot_date"]][row["account_key"]] = row
    accounts = snapshots[days[-1]].keys()
    returns = []
    next_pnl = None
    for day in reversed(days):
        group = snapshots[day]
        if not group or group.keys() != accounts or any(
            r["total_asset"] is None or not _closing_snapshot(r, day) for r in group.values()
        ):
            break
        assets = sum(Decimal(r["total_asset"]) for r in group.values())
        if assets <= 0 or (next_pnl is not None and assets + next_pnl <= 0):
            break
        if next_pnl is not None:
            returns.append(float(next_pnl / assets))
        profit = [r["daily_pnl"] for r in group.values()]
        if None in profit:
            break
        next_pnl = sum(map(Decimal, profit))
    if not returns:
        return {"as_of": days[-1], "reason": "缺少连续收盘快照、相同账户或有效当日盈亏"}
    nav = np.cumprod([1.0] + [1 + r for r in reversed(returns)])
    return {"basis": "daily_pnl_over_previous_assets_end_of_day_flows",
            "as_of": days[-1], "start": days[-len(nav)], "sessions": len(returns),
            "nav": dict(zip(days[-len(nav):], nav.round(8).tolist())),
            "return_pct": pct(nav[-1] - 1), "max_drawdown_pct": drawdown(nav)}


def decision_review(service, symbol="", limit=50):
    if not 1 <= limit <= 200:
        raise ValueError("复盘记录数须为 1 到 200")
    symbol = canonical_symbol(symbol) if symbol.strip() else ""
    turns = service.memory.query_journal(symbol=symbol, limit=limit)
    days = closed_days()
    if not days:
        return {"error": "交易日历不可用"}
    items = []
    starts = []
    for turn in turns:
        for decision in turn.decisions:
            if symbol and decision.symbol != symbol:
                continue
            items.append({
                "turn_id": turn.turn_id, "session_date": turn.session_date, "created_at": turn.created_at,
                "symbol": decision.symbol, "verdict": decision.verdict,
                "conditional": bool(decision.trigger_condition.strip()),
            })
            starts.append(_start(turn, days))
    result = {"as_of": days[-1], "benchmark": BENCHMARK, "adjustment": "hfq",
              "turns_scanned": len(turns), "decisions": items, "by_verdict": [],
              "basis": "next_session_close", "execution_source": "local_snapshots_only"}
    report = service.db.sync_status()
    result["ledger"] = {key: report[key] for key in (
        "status", "stale", "latest_snapshot_date", "last_broker_sync_at", "last_error",
        "missing_accounts", "added_accounts",
    ) if key in report}
    if not symbol:
        result["account_performance"] = _account_performance(service.db, days[-61:])
    first = min((i for i in starts if i is not None), default=len(days))
    symbols = {row["symbol"] for row, i in zip(items, starts) if i is not None and i < len(days)}
    if len(symbols) > 100:
        raise ValueError("涉及标的超过 100 个，请缩小记录数或限定代码")
    days = days[first:]
    if days:
        try:
            panel = price_panel(sorted(symbols), days, adjustment=2)
            result["price_sources"] = panel.attrs["price_sources"]
        except SymbolMismatch as exc:
            return {**result, "error": str(exc)}
        history = trade_history(days[0], days[-1], local=True)
        snapshots = set(history["snapshot_dates"])
        observed = defaultdict(list)
        for t in history["trades"]:
            observed[t["symbol"], t["direction"], t["trade_date"]].append(t)
    for row, i in zip(items, starts):
        if i is None:
            row["status"] = "invalid_date"
            continue
        start = i - first
        if start >= len(days):
            row["status"] = "pending"
            continue
        sym = row["symbol"]
        row["outcomes"] = {f"{n}d": _outcome(panel, sym, start, n) for n in HORIZONS}
        direction = DIRECTIONS.get(row["verdict"])
        if direction:
            window = days[start:start + 5]
            trades = [t for d in window for t in observed[sym, direction, d]]
            evidence = {"direction": direction, "observed_rows": len(trades),
                        "snapshot_dates": sorted(snapshots.intersection(window))}
            if trades:
                day = trades[0]["trade_date"]
                evidence.update(first_date=day, shares=sum(float(t["shares"]) for t in trades),
                                after_first_close_5d=_outcome(panel, sym, days.index(day), 5))
            row["same_direction_trades"] = evidence
    result["by_verdict"] = _by_verdict(items)
    return result
