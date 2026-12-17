"""Read-only rule evaluation and optional news lookup, independent of LLMs."""

from datetime import datetime

import akshare as ak

from .pulse import LIVE, cached
from .session import CN_TZ, session_at


def flash(cache_dir, keywords=""):
    def fetch():
        items = ak.stock_news_global_cls().tail(20)
        return {"items": [{"title": str(r["标题"]), "text": str(r["内容"]),
                           "published_at": f"{r['发布日期']} {r['发布时间']}"}
                          for r in reversed(items.to_dict("records"))]}

    data = cached(cache_dir / "flash.json", 60, "news", datetime.now(CN_TZ).date().isoformat(), fetch)
    if "error" in data:
        return data
    terms = [term.strip() for term in keywords.split(",") if term.strip()]
    hits = [r for r in data["items"] if not terms or any(t in r["title"] + r["text"] for t in terms)]
    return {"source": "财联社", "count": len(hits), "items": hits}


def evaluate(row, card, levels):
    quote, minute = row["quote"], row["minute"]
    symbol = row["symbol"]
    if not quote["fresh"] or (card and card.status == "CLEARED"):
        return []
    price = quote["price"]
    events = []

    def add(rule, value, threshold, source=quote):
        events.append({"symbol": symbol, "as_of": source["as_of"], "rule": rule,
                       "value": value, "threshold": threshold})

    if card and card.target_price and price >= card.target_price > 0:
        add("target", price, card.target_price)
    if card and card.stop_loss_price and 0 < price <= card.stop_loss_price < float("inf"):
        add("stop", price, card.stop_loss_price)
    if levels.get("high") and price > levels["high"]:
        add("above_20d", price, levels["high"])
    if levels.get("low") and price < levels["low"]:
        add("below_20d", price, levels["low"])
    premium = quote.get("etf_premium_discount_pct")
    if premium is not None and abs(premium) > 1:
        add("premium" if premium > 0 else "discount", premium, 1)
    if minute["fresh"]:
        for n in (5, 15):
            change = minute.get(f"change_{n}m_pct")
            if change is not None and abs(change) >= 2:
                add(("rise_" if change > 0 else "fall_") + str(n) + "m", change, 2, minute)
        if (minute.get("volume_5m_vs_prior") or 0) >= 2:
            add("volume_5m", minute["volume_5m_vs_prior"], 2, minute)
        vwap = minute.get("vwap")
        if vwap and price != vwap:
            add("above_vwap" if price > vwap else "below_vwap", price, vwap)
    return events


def scan(service):
    now = datetime.now(CN_TZ)
    phase = session_at(now)
    if phase not in LIVE:
        return {"session": phase, "events": []}
    data = service.get_intraday_pulse("ALL", False, watch=True)
    if data.get("status") != "complete" or data.get("stale"):
        return {"error": "持仓快照不可用或同步失败，请先核对账本", "events": []}
    events = []
    missing = []
    pending = {}
    for row in data["instruments"]:
        symbol = row["symbol"]
        if not row["quote"]["fresh"]:
            missing.append(symbol)
            continue
        card = service.memory.get_thesis(symbol)
        if card and card.status == "CLEARED":
            continue
        minute, quote = row["minute"], row["quote"]
        hold = []
        if not minute["fresh"] or not minute.get("vwap") or minute["vwap"] == quote["price"]:
            hold.extend(("above_vwap", "below_vwap"))
        for n in (5, 15):
            if not minute["fresh"] or minute.get(f"change_{n}m_pct") is None:
                hold.extend((f"rise_{n}m", f"fall_{n}m"))
        if not minute["fresh"] or minute.get("volume_5m_vs_prior") is None:
            hold.append("volume_5m")
        if not row["levels"].get("high"):
            hold.extend(("above_20d", "below_20d"))
        if quote.get("etf_premium_discount_pct") is None:
            hold.extend(("premium", "discount"))
        if hold:
            pending[symbol] = hold
        events.extend(evaluate(row, card, row["levels"]))
    return {"session": data["session"], "snapshot_date": data["snapshot_date"],
            "positions_recent": data["positions_recent"], "unavailable": missing,
            "unchanged_rules": pending, "events": events}


def new_events(result, previous):
    """Report threshold entries once. VWAP needs two opposite observations."""
    active = set()
    events = []
    for event in result["events"]:
        symbol, rule = event["symbol"], event["rule"]
        key = (symbol, rule)
        active.add(key)
        if rule in ("above_vwap", "below_vwap"):
            other = "below_vwap" if rule == "above_vwap" else "above_vwap"
            if (symbol, other) not in previous:
                continue
        if key not in previous:
            events.append(event)
    for key in previous:
        if (key[0] in result.get("unavailable", ())
                or key[1] in result.get("unchanged_rules", {}).get(key[0], ())):
            active.add(key)
    previous.clear()
    previous.update(active)
    return {**result, "events": events}
