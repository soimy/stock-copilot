"""Close-to-close estimates for mainland instruments. All returns are decimals internally."""

import json
import re
import time
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import requests
from bs4 import BeautifulSoup

from ..config import iso_date
from .session import CN_TZ, session_at, trading_days
from .sources import (
    is_cooling, read_cache, record_success, record_transport_failure, save_cache,
    AdjustmentUnavailable, failure_reason, tushare_query, tushare_token,
    workspace_market_cache_dir,
)

BENCHMARK = "000300.SH"
TENCENT_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
_TENCENT_PAGE_SIZE = 640
_TENCENT_MARKETS = {"SH": ("sh", "1"), "SZ": ("sz", "51"), "BJ": ("bj", "62"), "HK": ("hk", "100")}
_TENCENT_ADJUST = {0: "", 1: "qfq", 2: "hfq"}
EASTMONEY_KLINE_FIELDS = dict(zip(
    (f"f{i}" for i in range(51, 62)), "日期 开盘 收盘 最高 最低 成交量 成交额 振幅 涨跌幅 涨跌额 换手率".split()
))
_KLINE_COLUMNS = [*EASTMONEY_KLINE_FIELDS.values(), "股票名称"]
_FINALIZED_PHASES = {"CLOSED", "NON_TRADING_DAY"}


class SymbolMismatch(ValueError):
    def __init__(self, symbol):
        super().__init__(f"日线标的不匹配 ({symbol})")


class DailyUnavailable(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("日线数据源均不可用")


def is_index(symbol: str) -> bool:
    code, market = symbol.split(".")
    return (market == "SH" and code.startswith("000")) or (market == "SZ" and code.startswith("399"))


def is_etf(symbol: str) -> bool:
    code, _, market = symbol.partition(".")
    return ((market in ("", "SH") and code.startswith(("51", "52", "53", "56", "58")))
            or (market in ("", "SZ") and code.startswith(("158", "159", "16"))))


def _start_iso(start: str) -> str:
    return date.fromisoformat(start).isoformat()


def _ts_history(api, symbol, start, fields, end_date):
    # Split long reviews into windows below even the 5,000-row fund_daily limit.
    first = date.fromisoformat(start)
    today = date.fromisoformat(end_date) if end_date else datetime.now(CN_TZ).date()
    rows = {}
    while first <= today:
        end = min(today, first + timedelta(days=3999))
        params = {"ts_code": symbol, "start_date": first.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d")}
        page = tushare_query(api, params, fields=fields)
        if any(row.get("ts_code") != symbol for row in page):
            raise SymbolMismatch(symbol)
        for row in page:
            day = row["trade_date"]
            if (not isinstance(day, str) or len(day) != 8 or not day.isdigit()
                    or not first <= date.fromisoformat(day) <= end or day in rows):
                raise ValueError("日线日期异常")
            rows[day] = row
        first = end + timedelta(days=1)
    return rows


def _tushare_daily_history(symbol, start, *, adjustment=1, end_date=None):
    index = is_index(symbol)
    fund = is_etf(symbol)
    api = "index_daily" if index else ("fund_daily" if fund else "daily")
    prices = _ts_history(api, symbol, start, "ts_code,trade_date,open,high,low,close,pre_close,change,pct_chg,vol,amount", end_date)
    if not prices:
        raise ValueError("日线数据为空")
    dates = sorted(prices)
    factors = None
    if adjustment in (1, 2) and not index:
        adj_rows = _ts_history("fund_adj" if fund else "adj_factor", symbol, start, "ts_code,trade_date,adj_factor", end_date)
        factors = {day: float(row["adj_factor"]) for day, row in adj_rows.items()}
        if not prices.keys() <= factors.keys() or any(not np.isfinite(f) or f <= 0 for f in factors.values()):
            raise AdjustmentUnavailable("复权因子不完整")
        latest_factor = factors[dates[-1]]

    records = []
    for d in dates:
        r = prices[d]
        scale = 1.0
        if factors is not None:
            scale = factors[d] / latest_factor if adjustment == 1 else factors[d]
        o = float(r["open"]) * scale
        c = float(r["close"]) * scale
        h = float(r["high"]) * scale
        lo = float(r["low"]) * scale
        pre = float(r["pre_close"]) * scale if r.get("pre_close") not in (None, "") else np.nan
        amp = round((h - lo) / pre * 100, 2) if np.isfinite(pre) and pre > 0 else np.nan
        amt = float(r["amount"]) * 1000.0 if r.get("amount") not in (None, "") else np.nan
        records.append({
            "日期": f"{d[:4]}-{d[4:6]}-{d[6:8]}",
            "开盘": round(o, 4),
            "收盘": round(c, 4),
            "最高": round(h, 4),
            "最低": round(lo, 4),
            "成交量": float(r["vol"]) if r.get("vol") not in (None, "") else np.nan,
            "成交额": amt,
            "振幅": amp,
            "涨跌幅": float(r["pct_chg"]) if r.get("pct_chg") not in (None, "") else np.nan,
            "涨跌额": round(float(r["change"]) * scale, 4) if r.get("change") not in (None, "") else np.nan,
            "换手率": np.nan,
            "股票名称": symbol.split(".")[0],
        })
    return pd.DataFrame(records)[_KLINE_COLUMNS]


def _validated_daily(frame, cutoff):
    if frame.empty or not set(_KLINE_COLUMNS) <= set(frame):
        raise ValueError("日线数据为空或字段不完整")
    dates = [iso_date(d) for d in frame["日期"]]
    if dates != sorted(set(dates)):
        raise ValueError("日线日期异常")
    if cutoff:
        frame = frame.loc[frame["日期"] <= cutoff].reset_index(drop=True)
    if frame.empty:
        raise ValueError("尚无已收盘日线")
    prices = frame[["开盘", "收盘", "最高", "最低"]].to_numpy(dtype=float)
    op, close, high, low = prices.T
    valid = (np.isfinite(prices).all(axis=1) & (low > 0)
             & (np.minimum(op, close) >= low) & (np.maximum(op, close) <= high))
    if not valid.any():
        raise ValueError("日线价格异常")
    if not valid.all():
        # Preserve isolated gaps for aligned_close without certifying a corrupt response for reuse.
        frame = frame.loc[valid].reset_index(drop=True)
        frame.attrs["incomplete"] = True
    return frame


def closed_days(now=None) -> list[str]:
    now = now or datetime.now(CN_TZ)
    day = now.strftime("%Y%m%d")
    days = trading_days()
    if not days or not days[0] <= day <= days[-1]:
        return []
    end = bisect_right(days, day) if now.hour >= 15 else bisect_left(days, day)
    return [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in days[:end]]


def eastmoney_secid(symbol):
    code, market = symbol.split(".")
    return f"{dict(SH=1, SZ=0, BJ=0, HK=116)[market]}.{code}"


def eastmoney_klines(symbol, start, *, adjustment, interval=101):
    secid = eastmoney_secid(symbol)
    response = requests.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={"secid": secid, "beg": start.replace("-", ""), "end": "20500101",
                "klt": interval, "fqt": adjustment, "rtntype": 6, "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": ",".join(EASTMONEY_KLINE_FIELDS)},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=4,
    )
    response.raise_for_status()
    data = response.json()["data"]
    if not data:
        raise ValueError("无行情")
    if f"{data['market']}.{data['code']}" != secid:
        raise SymbolMismatch(symbol)
    rows = [line.split(",") for line in data["klines"]]
    if not rows or any(len(row) != len(EASTMONEY_KLINE_FIELDS) for row in rows):
        raise ValueError("行情字段不完整")
    frame = pd.DataFrame(rows, columns=EASTMONEY_KLINE_FIELDS.values())
    frame["股票名称"] = data["name"]
    return frame


def _etf_without_actions(symbol, timeout):
    code = symbol.split(".")[0]
    response = requests.get(f"https://fundf10.eastmoney.com/fhsp_{code}.html",
                            headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
    response.raise_for_status()
    soup = BeautifulSoup(response.content.decode("utf-8"), "html.parser")
    title = soup.title.get_text() if soup.title else ""
    match = re.search(r"\((\d{6})\)基金分红送配", title)
    if match and match[1] != code:
        raise SymbolMismatch(symbol)
    if not match or "ETF" not in title.upper():
        return False
    # An empty response or a changed layout is not evidence of an event-free history.
    for header, empty in (("除息日", "暂无分红信息!"), ("拆分折算日", "暂无拆分信息!")):
        tables = [t for t in soup.select("table") if header in [h.get_text(strip=True) for h in t.select("th")]]
        if len(tables) != 1 or [v.get_text(strip=True) for v in tables[0].select("td")] != [empty]:
            return False
    return True


def tencent_page(symbol, adjustment, size, *, end_date="", timeout=4):
    code, market = symbol.split(".")
    prefix, market_id = _TENCENT_MARKETS[market]
    tx = prefix + code
    adj = _TENCENT_ADJUST[adjustment]
    response = requests.get(
        TENCENT_KLINE_URL, params={"param": f"{tx},day,,{end_date},{size},{adj}"}, timeout=timeout,
    )
    response.raise_for_status()
    instruments = response.json()["data"]
    if instruments and tx not in instruments:
        raise SymbolMismatch(symbol)
    data = instruments[tx]
    qt = data.get("qt", {}).get(tx)
    if not isinstance(qt, list) or len(qt) < 3 or str(qt[0]) != market_id or str(qt[2]) != code:
        raise SymbolMismatch(symbol)
    key = f"{adj}day"
    if key not in data and is_index(symbol):
        key = "day"
    basis = "raw" if key == "day" else adj
    if key not in data:
        if not (adjustment == 1 and is_etf(symbol) and data.get("day")):
            raise AdjustmentUnavailable("腾讯缺少指定复权日线")
        key, basis = "day", "raw_no_actions"
    page = data[key]
    if not isinstance(page, list) or any(not isinstance(row, list) or len(row) < 6 for row in page):
        raise ValueError("日线字段异常")
    dates = [iso_date(row[0]) for row in page]
    if dates != sorted(set(dates)):
        raise ValueError("日线日期异常")
    if basis == "raw_no_actions" and (any(len(row) < 7 or row[6] != {} for row in page)
                                      or not _etf_without_actions(symbol, timeout)):
        raise AdjustmentUnavailable("无法核实 ETF 复权事件")
    return str(qt[1]), page, basis


def _tencent_daily_history(symbol, start, *, adjustment=1):
    start_iso = _start_iso(start)
    name, rows, basis = tencent_page(symbol, adjustment, _TENCENT_PAGE_SIZE)
    if not rows:
        raise ValueError("日线数据为空")
    page_len = len(rows)
    while rows[0][0] > start_iso and page_len >= _TENCENT_PAGE_SIZE:
        cutoff = (date.fromisoformat(rows[0][0]) - timedelta(days=1)).isoformat()
        _, older, older_basis = tencent_page(symbol, adjustment, _TENCENT_PAGE_SIZE, end_date=cutoff)
        page_len = len(older)
        if not older:
            break
        if older_basis != basis:
            raise AdjustmentUnavailable("腾讯日线分页复权口径不一致")
        older = [row for row in older if row[0] < rows[0][0]]
        if not older:
            raise ValueError("腾讯日线分页未向前推进")
        rows = older + rows

    def opt_float(row, idx, scale=1.0):
        if len(row) <= idx or row[idx] in ("", None):
            return np.nan
        return float(row[idx]) * scale

    frame = pd.DataFrame({
        "日期": [row[0] for row in rows],
        "开盘": [float(row[1]) for row in rows],
        "收盘": [float(row[2]) for row in rows],
        "最高": [float(row[3]) for row in rows],
        "最低": [float(row[4]) for row in rows],
        "成交量": [float(row[5]) for row in rows],
        "成交额": [opt_float(row, 8, 10000.0) for row in rows],
        "换手率": [opt_float(row, 7) for row in rows],
    })
    prev = frame["收盘"].shift(1)
    # Without an ex-rights reference, a raw price gap is not a trading return.
    if adjustment == 0 and not is_index(symbol):
        events = [len(row) <= 6 or bool(row[6]) for row in rows]
        prev = prev.mask(events)
    valid_prev = prev.where(prev > 0)
    frame["振幅"] = ((frame["最高"] - frame["最低"]) / valid_prev * 100).round(2)
    frame["涨跌幅"] = ((frame["收盘"] / valid_prev - 1) * 100).round(2)
    frame["涨跌额"] = (frame["收盘"] - prev).round(4)
    frame["股票名称"] = name
    frame = frame[frame["日期"] >= start_iso].reset_index(drop=True)
    frame.attrs["adjustment_basis"] = basis
    return frame[_KLINE_COLUMNS]


def daily_history(symbol, start, *, adjustment=1, use_cache=True, cache_dir=None, now=None):
    started = time.time_ns()
    now = now or datetime.now(CN_TZ)
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)|[0-9]{5}\.HK", symbol) or adjustment not in _TENCENT_ADJUST:
        raise ValueError("无效的证券代码或复权方式")
    start_iso = _start_iso(start)
    mainland = symbol.endswith((".SH", ".SZ", ".BJ"))
    days = closed_days(now) if mainland else []
    # Unknown calendars (including HK) cannot certify today's bar as closed.
    cutoff = days[-1] if days else (now.date() - timedelta(days=1)).isoformat()
    finalized = days and start_iso <= cutoff and session_at(now) in _FINALIZED_PHASES
    path = None
    if finalized:
        cache_dir = cache_dir or workspace_market_cache_dir()
        if cache_dir is not None:
            path = cache_dir / "daily" / f"{symbol}_adj{adjustment}.json"
            saved = read_cache(path)
            if saved.get("_started_ns") and saved.get("as_of") == cutoff:
                try:
                    cached = _validated_daily(pd.DataFrame(saved["rows"]), None)
                    first = cached["日期"].iloc[0]
                    if (not cached.attrs.get("incomplete") and cached["日期"].iloc[-1] == cutoff
                            and first <= days[bisect_left(days, start_iso)]):
                        if use_cache:
                            cached.attrs.update(saved.get("metadata") or {})
                            return cached[cached["日期"] >= start_iso].reset_index(drop=True)
                        start = first  # Refresh the full cached range to keep a single adjustment basis.
                except (KeyError, ValueError, TypeError, IndexError):
                    pass

    feeds, errors = [], {}
    if mainland and tushare_token():
        if is_cooling("tushare"):
            errors["tushare"] = "cooldown"
        else:
            feeds.append(("tushare", _tushare_daily_history))
    if is_cooling("eastmoney_push2his"):
        errors["eastmoney"] = "cooldown"
    else:
        feeds.append(("eastmoney", eastmoney_klines))
    feeds.append(("tencent", _tencent_daily_history))
    best = None
    for name, fetch in feeds:
        try:
            kwargs = {"end_date": cutoff} if name == "tushare" else {}
            frame = _validated_daily(fetch(symbol, start, adjustment=adjustment, **kwargs), cutoff)
            frame.attrs["source"] = name
            frame.attrs.setdefault("adjustment_basis", "raw" if is_index(symbol) else _TENCENT_ADJUST[adjustment] or "raw")
            if name == "eastmoney" and not frame.attrs.get("incomplete"):
                record_success("eastmoney_push2his")
        except SymbolMismatch:
            raise
        except (OSError, RuntimeError, KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError) as exc:
            errors[name] = failure_reason(exc)
            if name == "eastmoney":
                record_transport_failure("eastmoney_push2his", exc)
            continue
        if not frame.attrs.get("incomplete") and frame["日期"].iloc[-1] == cutoff:
            best = frame
            break
        errors[name] = "incomplete" if frame.attrs.get("incomplete") else "stale"
        if best is None or frame["日期"].iloc[-1] > best["日期"].iloc[-1]:
            best = frame

    if best is None:
        raise DailyUnavailable(errors)
    if errors:
        best.attrs["source_errors"] = errors
    if path is not None and best["日期"].iloc[-1] == cutoff and not best.attrs.get("incomplete"):
        rows = json.loads(best[_KLINE_COLUMNS].to_json(orient="records", force_ascii=False, double_precision=15))
        save_cache(path, {"as_of": cutoff, "start": best["日期"].iloc[0], "rows": rows,
                          "metadata": best.attrs}, started)
    return best[best["日期"] >= start_iso].reset_index(drop=True)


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
    cache_dir = workspace_market_cache_dir()
    now = datetime.now(CN_TZ)

    targets = list(dict.fromkeys([*symbols, BENCHMARK]))
    pool = ThreadPoolExecutor(max_workers=4)
    tasks = {s: pool.submit(daily_history, s, days[0], adjustment=adjustment, cache_dir=cache_dir, now=now)
             for s in targets if s.endswith((".SH", ".SZ", ".BJ"))}
    done, _ = wait(tasks.values(), timeout=30)
    pool.shutdown(wait=False, cancel_futures=True)
    frames, sources = {}, {}
    for symbol in targets:
        task = tasks.get(symbol)
        frame = None
        if task not in done:
            sources[symbol] = {"reason": "timeout" if task else "unsupported_market"}
        else:
            try:
                frame = task.result()
                sources[symbol] = frame.attrs
            except SymbolMismatch:
                raise
            except DailyUnavailable as exc:
                sources[symbol] = {"source_errors": exc.errors}
            except Exception as exc:
                sources[symbol] = {"reason": failure_reason(exc)}
        frames[symbol] = aligned_close(frame, days)
    panel = pd.DataFrame(frames)
    panel.attrs["price_sources"] = sources
    return panel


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
        "broker_warnings", "sellable_verified", "unmatched_memos", "last_error", "missing_accounts", "added_accounts",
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
    try:
        panel = price_panel(symbols, days)
    except SymbolMismatch as exc:
        return {**out, "error": str(exc)}
    missing = {s: int(panel[s].isna().sum()) for s in panel if panel[s].isna().any()}
    out["price_sources"] = panel.attrs["price_sources"]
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
