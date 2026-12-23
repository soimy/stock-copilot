"""Close-to-close estimates for mainland instruments. All returns are decimals internally."""

from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime

import numpy as np
import pandas as pd
import requests
from efinance.common.config import EASTMONEY_KLINE_FIELDS, EASTMONEY_REQUEST_HEADERS

from .session import CN_TZ, trading_days

BENCHMARK = "000300.SH"


def closed_days() -> list[str]:
    now = datetime.now(CN_TZ)
    day = now.strftime("%Y%m%d")
    days = trading_days()
    if not days or not days[0] <= day <= days[-1]:
        return []
    end = bisect_right(days, day) if now.hour >= 15 else bisect_left(days, day)
    return [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in days[:end]]


def daily_history(symbol, start, *, adjustment=1):
    code, market = symbol.split(".")
    # Explicit exchange IDs avoid e.g. confusing 000001.SZ with the Shanghai index.
    prefix = {"SH": 1, "SZ": 0, "BJ": 0, "HK": 116}[market]
    # efinance's shared HTTP session retries with a timeout longer than the remote CLI.
    response = requests.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={"secid": f"{prefix}.{code}", "beg": start.replace("-", ""), "end": "20500101",
                "klt": 101, "fqt": adjustment, "rtntype": 6, "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": ",".join(EASTMONEY_KLINE_FIELDS)},
        headers=EASTMONEY_REQUEST_HEADERS, timeout=4,
    )
    response.raise_for_status()
    data = response.json()["data"]
    if data["code"] != code or str(data["market"]) != str(prefix):
        raise ValueError("日线标的不匹配")
    rows = [line.split(",") for line in data["klines"]]
    if any(len(row) != len(EASTMONEY_KLINE_FIELDS) for row in rows):
        raise ValueError("日线字段不完整")
    frame = pd.DataFrame(rows, columns=EASTMONEY_KLINE_FIELDS.values())
    frame["股票名称"] = data["name"]
    return frame


def aligned_close(frame, days):
    """Leave gaps in place so a suspension never becomes a one-day return."""
    missing = pd.Series(index=days, dtype=float)
    if frame is None or frame.empty or not {"日期", "收盘"} <= set(frame):
        return missing
    dates = pd.Index(frame["日期"].astype(str))
    if not dates.is_unique or not dates.is_monotonic_increasing:
        return missing
    close = pd.to_numeric(frame["收盘"], errors="coerce").astype(float)
    close.index = dates
    return close.where(np.isfinite(close) & (close > 0)).reindex(days)


def price_panel(symbols, days, *, adjustment=1):
    def fetch(symbol):
        if not symbol.endswith((".SH", ".SZ", ".BJ")):
            return None
        try:
            return daily_history(symbol, days[0], adjustment=adjustment)
        except Exception:
            return None

    targets = list(dict.fromkeys([*symbols, BENCHMARK]))
    pool = ThreadPoolExecutor(max_workers=4)
    tasks = {s: pool.submit(fetch, s) for s in targets}
    done, _ = wait(tasks.values(), timeout=30)
    pool.shutdown(wait=False, cancel_futures=True)
    return pd.DataFrame({s: aligned_close(task.result() if task in done else None, days)
                         for s, task in tasks.items()})


def pct(value):
    return round(float(value) * 100, 6)


def drawdown(prices):
    return pct(1 - np.min(prices / np.maximum.accumulate(prices)))


def beta(returns, market):
    centered = market - market.mean()
    denom = centered @ centered
    if denom > 1e-24:
        return float((returns - returns.mean()) @ centered / denom)
    return None


def instrument_risk(symbol, frame, benchmark, days):
    if not days or not symbol.endswith((".SH", ".SZ", ".BJ")):
        return {"error": "交易日历不可用或市场不支持"}
    close = aligned_close(frame, days)
    index = aligned_close(benchmark, days)
    out = {"as_of": days[-1], "benchmark": BENCHMARK, "adjustment": "qfq"}
    for n in (20, 60):
        prices = close.tail(n + 1).to_numpy()
        if len(prices) != n + 1 or np.isnan(prices).any():
            out[f"{n}d"] = {"error": "标的日线缺失或无效"}
            continue
        returns = np.diff(prices) / prices[:-1]
        ref = index.tail(n + 1).to_numpy()
        b = beta(returns, np.diff(ref) / ref[:-1])
        out[f"{n}d"] = {
            "daily_volatility_pct": pct(returns.std(ddof=1)),
            "max_drawdown_pct": drawdown(prices),
            "beta": round(b, 6) if b is not None else None,
            "capm_alpha_rf0_pct": pct(prices[-1] / prices[0] - 1 - b * (ref[-1] / ref[0] - 1))
            if b is not None else None,
        }
    vol = close.pct_change(fill_method=None).rolling(20).std().dropna()
    out["volatility_20d_percentile_vs_prior_60"] = (
        pct((vol.iloc[:-1] <= vol.iloc[-1]).mean()) if len(vol) == 61 else None
    )
    return out


def portfolio_risk(context):
    if "error" in context:
        return context
    out = {key: context[key] for key in (
        "status", "stale", "issues", "snapshot_date", "last_broker_sync_at", "positions_recent",
        "unmatched_memos", "last_error", "missing_accounts", "added_accounts",
    ) if key in context}
    holdings = context["merged_active_holdings"]
    if context["stale"] or context["status"] != "complete":
        return {**out, "error": "最近同步不完整，未计算组合风险"}
    if not holdings:
        return {**out, "risk": None, "reason": "空仓"}
    assets = context["combined_portfolio_overview"]["total_asset_cny"]
    if (assets is None or assets <= 0 or any(a["total_asset"] is None for a in context["accounts"])
            or any(h["total_market_value"] <= 0 or h["total_shares"] <= 0 for h in holdings)):
        return {**out, "error": "资产或持仓市值无效"}
    days = closed_days()[-61:]
    if len(days) < 61:
        return {**out, "error": "交易日历不足"}
    symbols = [h["symbol"] for h in holdings]
    weights = np.array([h["total_market_value"] / assets for h in holdings])
    out.update(as_of=days[-1], start=days[0], benchmark=BENCHMARK, adjustment="qfq",
               model="fixed_snapshot_weights", weights_pct=dict(zip(symbols, map(pct, weights))))
    panel = price_panel(symbols, days)
    missing = {s: int(panel[s].isna().sum()) for s in panel if panel[s].isna().any()}
    out["missing_closes"] = missing
    if missing.keys() & set(symbols):
        return {**out, "error": "持仓日线不完整，未剔除缺失标的或重分配权重"}
    returns = panel.pct_change(fill_method=None).iloc[1:]
    stock = returns[symbols]
    portfolio = stock.to_numpy() @ weights
    variance = portfolio.var(ddof=1)
    contribution = None
    if variance > 1e-24:
        shares = weights * (stock.cov().to_numpy() @ weights) / variance
        contribution = dict(zip(symbols, map(pct, shares)))
    b = beta(portfolio, returns[BENCHMARK].to_numpy())
    out["risk"] = {
        "daily_volatility_pct": pct(np.sqrt(variance)),
        "beta": round(b, 6) if b is not None else None,
        "risk_contribution_pct": contribution,
        "correlations": stock.corr().round(6).replace({np.nan: None}).to_dict(),
    }
    return out
