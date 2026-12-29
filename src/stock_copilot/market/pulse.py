"""Independent quote and minute snapshots. No broker or search calls."""

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import requests
from akshare.utils.cons import headers
from bs4 import BeautifulSoup

from ..auth import save_private_json
from .dossier import (
    MarketDossierService, _safe_float, classify_asset_type, minute_bars,
    to_tencent_prefix_code, validated_minutes,
)
from .risk import SymbolMismatch, eastmoney_secid, tencent_page
from .session import CN_TZ, session_at, trading_days
from .sources import failure_reason, is_cooling, record_success, record_transport_failure

INDICES = ("000001.SH", "399001.SZ", "399006.SZ", "000688.SH", "000300.SH")
LIVE = {"MORNING", "AFTERNOON", "LATE_SESSION"}
MISSING = {"error": "数据源不可用或超时"}


def minute_metrics(rows, day, *, series=False):
    bars, complete = validated_minutes(rows, day)
    if not bars:
        return {"error": "当日暂无分钟线"}
    last = bars[-1]
    volume = sum(b["volume"] for b in bars)
    high, low = max(b["high"] for b in bars), min(b["low"] for b in bars)
    vwap = sum(b["amount"] for b in bars) / volume if volume else None
    stamp = datetime.fromisoformat(last["day"]).replace(tzinfo=CN_TZ)
    if not complete or not vwap or not low <= vwap <= high:
        vwap = None
    result = {
        "as_of": stamp.isoformat(), "complete": complete, "high": high, "low": low,
        "vwap": round(vwap, 4) if vwap else None,
        "drawdown_pct": round((last["close"] / high - 1) * 100, 3) if high else None,
        "last_1m": last,
    }
    if series and complete:
        amount = volume = 0
        running_low, running_high = float("inf"), 0
        result["bars"] = []
        for bar in bars:
            amount += bar["amount"]
            volume += bar["volume"]
            running_low = min(running_low, bar["low"])
            running_high = max(running_high, bar["high"])
            average = amount / volume if volume else None
            result["bars"].append({"day": bar["day"], "close": bar["close"],
                                   "vwap": average if average and running_low <= average <= running_high else None})
    by_time = {b["day"]: b for b in bars}
    for n in (5, 15, 30):
        base = by_time.get((stamp - timedelta(minutes=n)).strftime("%Y-%m-%d %H:%M:%S"))
        if base:
            change = (last["close"] / base["close"] - 1) * 100
            result[f"change_{n}m_pct"] = round(change, 3)
            result[f"slope_{n}m_pct_per_min"] = round(change / n, 4)
    if len(bars) >= 5 and stamp - datetime.fromisoformat(bars[-5]["day"]).replace(tzinfo=CN_TZ) == timedelta(minutes=4):
        window = bars[-5:]
        result["rolling_5m"] = {
            "open": window[0]["open"], "close": last["close"],
            "high": max(b["high"] for b in window), "low": min(b["low"] for b in window),
            "volume": sum(b["volume"] for b in window),
        }
        if len(bars) >= 10 and (stamp - timedelta(minutes=9)).strftime("%Y-%m-%d %H:%M:%S") == bars[-10]["day"]:
            prior = sum(b["volume"] for b in bars[-10:-5])
            result["volume_5m_vs_prior"] = round(result["rolling_5m"]["volume"] / prior, 3) if prior else None
    return result


def turnover(now):
    days = trading_days()
    day = now.strftime("%Y%m%d")
    if day not in days or days.index(day) == 0:
        return MISSING
    previous = days[days.index(day) - 1]
    series = []
    for symbol in INDICES[:2]:
        tx = to_tencent_prefix_code(symbol)
        rows = requests.get("https://web.ifzq.gtimg.cn/appstock/app/day/query",
                            params={"code": tx}, timeout=1.2).json()["data"][tx]["data"]
        for date in (day, previous):
            values = next(row["data"] for row in rows if row["date"] == date)
            series.append({r[:4]: float(r.split()[3]) for r in values if r[:4] <= "1500"})
    clock = min(max(series[0]), max(series[2]), now.strftime("%H%M"))
    total = series[0][clock] + series[2][clock]
    prior = series[1][clock] + series[3][clock]
    stamp = datetime.strptime(day + clock, "%Y%m%d%H%M").replace(tzinfo=CN_TZ)
    return {"as_of": stamp.isoformat(), "amount_cny": total, "previous_day": previous,
            "vs_previous_pct": round((total / prior - 1) * 100, 2) if prior > 0 else None}


def breadth():
    page = requests.get("https://legulegu.com/stockdata/market-activity", headers=headers, timeout=1.5)
    page.raise_for_status()
    soup = BeautifulSoup(page.content.decode(), "html.parser")
    cards = soup.select(".ma-metric-card")
    values = {}
    if cards:
        stamp_node = soup.select_one(".ma-meta-line")
        for card in cards:
            label, amount = card.select_one(".ma-metric-label"), card.select_one(".ma-metric-value")
            if not label or not amount or label.get_text(strip=True) in values:
                raise ValueError("广度卡片异常")
            values[label.get_text(strip=True)] = int(amount.get_text(strip=True))
        sample = re.search(r"样本\s*(\d+)\s*家", soup.get_text(" ", strip=True))
        groups = ("上涨", "下跌", "平盘", "停牌")
        if (not sample or not int(sample[1]) or not set(groups) <= values.keys()
                or sum(values[k] for k in groups) != int(sample[1])):
            raise ValueError("广度样本数异常")
    else:
        stamp_node = soup.select_one(".market-activity-time, #market-activity-time")
        table = soup.select_one("table")
        for row in table.select("tr") if table else []:
            cells = [v.get_text(strip=True) for v in row.select("td")]
            for label, amount in zip(cells[::2], cells[1::2]):
                if label in ("上涨", "下跌", "涨停", "跌停"):
                    values[label] = int(amount)
    stamp = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", stamp_node.get_text()) if stamp_node else None
    now = datetime.now(CN_TZ)
    if not stamp or any(k not in values for k in ("上涨", "下跌", "涨停", "跌停")):
        raise ValueError("广度字段缺失")
    when = datetime.fromisoformat(stamp[0]).replace(tzinfo=CN_TZ)
    if (when.date() != now.date() or when > now or when.strftime("%Y%m%d") not in trading_days()
            or (session_at(now) == "CLOSED" and when.hour < 15)):
        raise ValueError("广度时间异常")
    if min(values.values()) < 0 or values["涨停"] > values["上涨"] or values["跌停"] > values["下跌"]:
        raise ValueError("广度家数异常")
    return {"as_of": stamp[0], "up": values["上涨"], "down": values["下跌"],
            "limit_up": values["涨停"], "limit_down": values["跌停"]}


def eastmoney(symbol, kind):
    secid = eastmoney_secid(symbol)
    if kind == "flow":
        if is_cooling("eastmoney_push2_flow"):
            return MISSING
        url = "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
        params = {"secid": secid, "lmt": 0, "klt": 1, "fields1": "f1,f2,f3,f7",
                  "fields2": "f51,f52,f53,f54,f55,f56"}
        try:
            response = requests.get(url, params=params, timeout=1.5)
            response.raise_for_status()
            data = response.json()["data"]
        except Exception as exc:
            record_transport_failure("eastmoney_push2_flow", exc)
            raise
        if f"{data['market']}.{data['code']}" != secid:
            raise ValueError("资金流标的不匹配")
        row = data["klines"][-1].split(",")
        result = {"as_of": datetime.fromisoformat(row[0]).replace(tzinfo=CN_TZ).isoformat(),
                  "main_net_cny": _safe_float(row[1]), "super_large_net_cny": _safe_float(row[5])}
        if result["main_net_cny"] is not None:
            record_success("eastmoney_push2_flow")
        return result
    params = {"secid": secid, "forcect": 1, "spt": 3, "fields": "f12,f14,f3,f62,f124,f128",
              "pi": 0, "pz": 1000, "po": 1, "fid": "f3", "fid0": "f4003", "invt": 2, "fltt": 2}
    data = requests.get("https://push2.eastmoney.com/api/qt/slist/get", params=params, timeout=1.5).json()
    rows = data["data"]["diff"]
    boards = [{"code": r["f12"], "name": r["f14"], "change_pct": _safe_float(r["f3"]),
               "main_net_cny": _safe_float(r.get("f62")), "leader": r.get("f128"),
               "as_of": datetime.fromtimestamp(r["f124"], CN_TZ).isoformat() if r.get("f124") else None}
              for r in (rows.values() if isinstance(rows, dict) else rows)]
    ranked = sorted((b for b in boards if b["main_net_cny"] is not None), key=lambda b: -b["main_net_cny"])
    for rank, board in enumerate(ranked, 1):
        board["flow_rank_among_memberships"] = rank
    return {"top_by_change": boards[:5], "top_by_flow": ranked[:3]} if boards else MISSING


def prior_levels(symbol, day):
    _, rows, basis = tencent_page(symbol, 1, 25, timeout=1.1)
    bars = [r for r in rows if r[0] < day][-20:]
    days = [d for d in trading_days() if d < day.replace("-", "")][-20:]
    if len(bars) != 20 or [r[0].replace("-", "") for r in bars] != days:
        return {}
    highs, lows = [], []
    for row in bars:
        op, close, high, low, volume = map(_safe_float, row[1:6])
        if (None in (op, close, high, low, volume) or volume <= 0
                or not 0 < low <= min(op, close) <= max(op, close) <= high):
            return {}
        highs.append(high)
        lows.append(low)
    levels = {"high": max(highs), "low": min(lows)}
    if basis == "raw_no_actions":
        levels.update(source="tencent", adjustment_basis=basis)
    return levels


def cached(path: Path, ttl: int, phase, day, load, *args):
    try:
        age = time.time() - path.stat().st_mtime
        if 0 <= age < ttl:
            record = json.loads(path.read_text())
            data = record["data"]
            if record["session"] == phase and record["day"] == day and isinstance(data, dict):
                if age < 60 or (data and "error" not in data):
                    return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        data = load(*args)
        json.dumps(data, allow_nan=False)
    except SymbolMismatch as exc:
        return {"error": str(exc)}
    except Exception as exc:
        data = {**MISSING, "reason": failure_reason(exc)}
    try:
        save_private_json(path, {"session": phase, "day": day, "data": data})
    except OSError:
        pass
    return data


def intraday_pulse(cache_dir, symbols, include_market_breadth, watch=False, *, sources=None):
    now = datetime.now(CN_TZ)
    phase = session_at(now)
    day = now.date().isoformat()
    cache_dir = cache_dir / "pulse"
    targets = (list(dict.fromkeys([*INDICES, *symbols])) if sources is None
               else [s for s in symbols if "quote" in sources[s]])
    batch = sha256(",".join(targets).encode()).hexdigest()[:20]
    pool = ThreadPoolExecutor(max_workers=10)
    tasks = {}

    def submit(name, ttl, fn, *args):
        path = cache_dir / f"{name}.json"
        tasks[name] = pool.submit(cached, path, ttl, phase, day, fn, *args)

    def closed_minutes(symbol):
        cutoff = now.strftime("%Y-%m-%d %H:%M:00")
        return minute_metrics([r for r in minute_bars(symbol) if r["day"] <= cutoff], day, series=True)

    key = "quotes_" + batch
    if targets:
        submit(key, 12, MarketDossierService.batch_quotes, targets)
    if include_market_breadth:
        submit("breadth", 60, breadth)
        submit("turnover", 60, turnover, now)
    for kind in (("minute", "levels") if watch else ("minute", "flow", "boards")):
        for symbol in symbols:
            if symbol in INDICES or not symbol.endswith((".SH", ".SZ", ".BJ")):
                continue
            if sources is not None and kind not in sources[symbol]:
                continue
            if kind == "minute":
                if sources is None:
                    submit(kind + symbol, 60, lambda s: minute_metrics(minute_bars(s), day), symbol)
                else:
                    tasks[kind + symbol] = pool.submit(
                        cached, cache_dir / f"closed_minutes_{symbol}.json", 60, phase, day,
                        closed_minutes, symbol,
                    )
            elif kind == "levels":
                tasks[kind + symbol] = pool.submit(
                    cached, cache_dir / f"levels_{symbol}.json", 86400, "prior_v2", day,
                    prior_levels, symbol, day,
                )
            elif kind == "flow" or classify_asset_type(symbol) == "STOCK":
                submit(kind + symbol, 90, eastmoney, symbol, kind)
    done, _ = wait(tasks.values(), timeout=2.6)
    pool.shutdown(wait=False, cancel_futures=True)
    results = {name: task.result() if task in done else {**MISSING, "reason": "timeout"}
               for name, task in tasks.items()}
    quotes = results.get(key, {})
    now = datetime.now(CN_TZ)
    phase = session_at(now)

    def current(data, limit):
        if not data.get("as_of"):
            return False
        stamp = datetime.fromisoformat(data["as_of"])
        age = (now - stamp).total_seconds()
        return phase in LIVE and session_at(stamp) in LIVE and 0 <= age <= limit

    def quote(symbol):
        row = quotes.get(symbol, quotes if "error" in quotes else MISSING)
        return {**row, "fresh": (current(row, 20) and (row.get("price") or 0) > 0
                                   and (row.get("volume_lots") or 0) > 0)}

    instruments = []
    for symbol in symbols:
        q = quote(symbol)
        minute = results.get("minute" + symbol, MISSING)
        flow = results.get("flow" + symbol, MISSING)
        vwap = minute.get("vwap")
        fresh = current(minute, 150) and minute.get("complete", False)
        instruments.append({
            "symbol": symbol, "quote": q,
            **({"levels": results.get("levels" + symbol, MISSING)} if watch else {}),
            "minute": {**minute, "fresh": fresh, "vwap_deviation_pct": (
                round((q["price"] / vwap - 1) * 100, 3) if q["fresh"] and fresh and vwap else None
            )},
            "flow": {**flow, "is_intraday_realtime": current(flow, 180) and flow.get("main_net_cny") is not None},
            "boards": results.get("boards" + symbol, MISSING) if "boards" + symbol in tasks else None,
        })
    return {
        "generated_at": now.isoformat(timespec="seconds"), "session": phase,
        "indices": {s: quote(s) for s in INDICES},
        "breadth": results.get("breadth", MISSING) if include_market_breadth else None,
        "turnover": results.get("turnover", MISSING) if include_market_breadth else None,
        "count": len(instruments), "instruments": instruments,
    }
