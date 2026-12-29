"""Event-bound evidence and decision handoff. No generic tool or identity arguments."""

import json
import re
from datetime import datetime
from typing import Literal

from pydantic import Field, StrictInt

from .. import mcp_server as tools
from ..auth import AuthError
from ..context_builder import CopilotContextService, portfolio_result
from ..ledger_db import LedgerDatabase
from ..watch import store
from . import watch_delivery as delivery
from .admission import digest

KIND = "review.requested"
SHORT = "INSUFFICIENT_DATA"


class Review(delivery.Dispatch):
    operation: Literal["review"]


class Resolve(delivery.Dispatch):
    operation: Literal["resolve"]
    revision: StrictInt = Field(gt=0, le=2**63-1)
    result: Literal["CONFIRMED", "WAIT", "INVALIDATED", "INSUFFICIENT_DATA"]
    rationale: str = Field(min_length=1, max_length=400, pattern=r"\S")


def position(symbol):
    # Read only the existing snapshot. The reviewer cannot sync or start a broker flow.
    brief = portfolio_result(CopilotContextService(ledger_db=LedgerDatabase()).get_portfolio_context(
        recent_journal_limit=0), redact_identifiers=True)
    data = {k: brief.get(k) for k in ("snapshot_date", "last_broker_sync_at", "queried_at", "status",
                                     "stale", "positions_recent", "broker_warnings", "sellable_verified")}
    if (data["status"] == "complete" and data["positions_recent"] is True and data["stale"] is False
            and data["broker_warnings"] == [] and not brief.get("unmatched_memos")):
        holding = next((r for r in brief["merged_active_holdings"] if r["symbol"] == symbol), None)
        data["holding"] = {k: holding.get(k) for k in ("total_shares", "weighted_cost_price",
                           "combined_asset_weight_pct", "holding_pnl_pct")} if holding else None
    return data


def fingerprint(data):
    return digest(json.dumps(data, sort_keys=True)) if data else None


def recent(data, seconds):
    if not data.get("as_of") or data.get("error"):
        return False
    now = store.now()
    stamp = datetime.fromisoformat(data["as_of"])
    if not stamp.tzinfo:
        stamp = stamp.replace(tzinfo=now.tzinfo)
    return 0 <= (now - stamp).total_seconds() <= seconds


def evidence(event):
    symbol, question = event["symbol"], event["question"]
    item, = store.plans(event["plan_id"])["plans"]
    plan = item["plan"]
    data = {"symbol": symbol, "question": question, "strategy": plan.get("summary"),
            "guards": plan.get("guards", []), "trigger": event["evidence"]}
    need = (question + " " + (data["strategy"] or "")).lower()
    sellable = re.search("可卖|可售|能卖|卖几|卖多少|卖出|卖掉|清仓|减持|可用股|sell|available shares", need)
    if sellable or re.search("仓|持股|持有|账本|账户|头寸|成本|盈亏|几股|多少股|份额|股数|position|portfolio|holding|shares", need):
        data["position"] = position(symbol)
        holding = data["position"].get("holding")
        if sellable or not holding or not holding["total_shares"]:
            return data, "无法确认持仓时效、账户完整性或可卖数量"
        if (("成本" in need and holding["weighted_cost_price"] is None)
                or ("盈亏" in need and holding["holding_pnl_pct"] is None)):
            return data, "缺少持仓成本或盈亏数据"
    source = plan.get("turn_id")
    history = re.search("记忆|逻辑|历史|上次|此前|原有|thesis|memory|history", need)
    if source or history or re.search("策略|计划|strategy|plan", need):
        memory = CopilotContextService().memory
        thesis = memory.get_thesis(symbol)
        data["theses"] = [thesis.model_dump()] if thesis else []
        data["history"] = [r.discussion_and_rationale[:600] for r in
                           memory.query_journal(symbol=symbol, turn_id=source, limit=3)]
        if not data["history"] and (source or (not thesis and (history or not data["strategy"]))):
            return data, "缺少对应的原策略或历史记忆"
    if re.search("快讯|消息|新闻|公告|催化|news", need):
        flash = tools.copilot_get_flash(keywords=symbol.split(".")[0])
        data["news"] = flash.get("items", [])[:5]
        if not data["news"]:
            return data, "缺少可核实的相关快讯"
    broad = bool(re.search("大盘|广度|市场|涨跌家数|breadth", need))
    pulse = tools.copilot_get_intraday_pulse(symbol, include_market_breadth=broad)
    instrument, = pulse["instruments"]
    price = instrument["quote"]
    if instrument["symbol"] != symbol or not price.get("fresh") or not recent(price, 20):
        return data, "当前标的行情缺失或滞后"
    data["market"] = instrument
    if broad:
        breadth = pulse.get("breadth") or {}
        if not recent(breadth, 180) or breadth.get("up") is None or breadth.get("down") is None:
            return data, "市场广度缺失或滞后"
        data.update(breadth=breadth, indices=pulse.get("indices"))
    if re.search("板块|行业|sector|industry", need):
        boards = (instrument.get("boards") or {}).get("top_by_change", [])
        if not any(b.get("change_pct") is not None and recent(b, 180) for b in boards):
            return data, "板块行情缺失或滞后"
    if re.search("分钟|分时|vwap|量比", need) and not instrument.get("minute", {}).get("fresh"):
        return data, "分钟行情缺失或滞后"
    if re.search("资金流|主力|净流入", need) and not instrument.get("flow", {}).get("is_intraday_realtime"):
        return data, "资金流缺失或滞后"
    return data, None


def begin(service, check, version, job):
    with service.db() as db:
        check(db)
        if not db.execute("""UPDATE watch_inbox SET state='collecting' WHERE version=? AND event_id=?
                AND kind=? AND attempts=? AND state='reserved' AND due>?""",
                (version, job.event_id, KIND, job.attempt, store.now().timestamp())).rowcount:
            return {}
        event = delivery.eligible(db, version, job.event_id, KIND)
        if not event:
            return {}
    try:
        data, missing = evidence(event)
    except AuthError:
        raise
    except Exception:
        data, missing = {}, "复核资料暂不可用"
    with service.db() as db:
        check(db)
        if not delivery.eligible(db, version, job.event_id, KIND):
            return {}
        db.execute("INSERT INTO watch_review_basis VALUES(?,?,?,?)",
                   (version, job.event_id, fingerprint(data.get("position")), missing))
        db.execute("""UPDATE watch_inbox SET state=? WHERE version=? AND event_id=?""",
                   ("limited" if missing else "reviewing", version, job.event_id))
    return {"context": data, "insufficient": missing, "revision": event["revision"], "expires_at": event["expires_at"]}


def record(event, resolution, rationale):
    saved = tools.memory_record_turn(
        user_input_summary=event["question"], discussion_and_rationale=rationale,
        turn_type="STRATEGY_ALIGNMENT", related_symbols=[event["symbol"]], harness="watch-review",
        key_data_anchors={"event_id": event["event_id"], "revision": event["revision"],
                          "occurred_at": event["occurred_at"], "evidence": event["evidence"],
                          "resolution": resolution})
    return (saved.get("status") == "recorded" and bool(saved.get("turn_id"))
            and saved["record"]["key_data_anchors"]["event_id"] == event["event_id"])


def resolve(service, check, version, job):
    with service.db() as db:
        check(db)
        row = db.execute("""SELECT missing,position_digest FROM watch_inbox
            JOIN watch_review_basis USING(version,event_id) WHERE version=? AND event_id=? AND kind=?
            AND attempts=? AND state IN ('reviewing','limited')""", (version, job.event_id, KIND, job.attempt)).fetchone()
        if not row:
            return {}
        event = delivery.eligible(db, version, job.event_id, KIND)
        if not event or event["revision"] != job.revision:
            return {}
        db.execute("UPDATE watch_inbox SET state='resolving' WHERE version=? AND event_id=?", (version, job.event_id))
    result, rationale = job.result, job.rationale
    if row["missing"]:
        result, rationale = SHORT, row["missing"]

    def unchanged():
        try:
            return fingerprint(position(event["symbol"])) == row["position_digest"]
        except AuthError:
            raise
        except Exception:
            return False

    token = store.review_check.set(unchanged if row["position_digest"] and result != SHORT else None)
    try:
        response = tools.copilot_resolve_watch_review(job.event_id, job.revision, result, rationale)
    finally:
        store.review_check.reset(token)
    resolution = response.get("resolution", {})
    effective = resolution.get("effective_result")
    state = "rejected" if not effective else "insufficient"
    if effective and effective != SHORT and result != SHORT:
        try:
            state = "recorded" if record(event, resolution, rationale) else "memory_failed"
        except AuthError:
            raise
        except Exception:
            state = "memory_failed"
    with service.db() as db:
        check(db)
        db.execute("UPDATE watch_inbox SET state=? WHERE version=? AND event_id=?", (state, version, job.event_id))
        delivery.advance(db, version)
    return {"state": state, "resolution": resolution}
