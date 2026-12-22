"""Synthetic observations for the documented five-stage plan."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from stock_copilot.market import pulse
from stock_copilot.market.session import CN_TZ

START = datetime(2026, 12, 21, 10, 1, 10, tzinfo=CN_TZ)


def example():
    spec = Path(__file__).parents[1] / "docs/superpowers/specs/2026-12-21-watch-plan-design.md"
    return json.loads(spec.read_text().split("```json")[1].split("```")[0])


def quote(now, price=10):
    return {"quote": {"price": price, "as_of": now.isoformat(), "fresh": True}}


def observed(now, price=10):
    bars = [{"day": f"2026-12-21 10:0{n}:00", "close": 10.1, "vwap": 10} for n in (3, 4)]
    return {**quote(now, price), "bars": bars, "minute": {
        "fresh": True, "volume_5m_vs_prior": 1.7, "as_of": "2026-12-21T10:04:00+08:00"}}


def pending():
    from stock_copilot.watch.engine import advance, initial, needed
    plan = example()
    p = initial(plan, START)
    assert needed(plan, p) == {"quote.price"}
    assert not advance(plan, p, quote(START), START)
    assert p["state"] == "confirm" and "bar.close" in needed(plan, p)
    when = START + timedelta(seconds=175)
    e = advance(plan, p, observed(when), when)
    assert e["type"] == "review.requested" and p["pending"] == e["event_id"]
    assert e["expires_at"] == "2026-12-21T10:06:05+08:00"
    assert needed(plan, p) == {"quote.price"}
    assert "bar.close" in needed(plan, p, "CONFIRMED")
    return plan, p, when


def test_risk_preempts_review_and_no_duplicate():
    from stock_copilot.watch.engine import advance
    plan, p, now = pending()
    later = now + timedelta(seconds=15)
    event = advance(plan, p, quote(later, 9.58), later, {"submitted_result": "CONFIRMED"})
    assert event["reason"] == "risk" and p["status"] == "completed" and not p["pending"]
    assert not advance(plan, p, quote(later, 9.58), later)


@pytest.mark.parametrize("result,expected", [
    ("CONFIRMED", "opportunity"), ("WAIT", None), ("INSUFFICIENT_DATA", None)])
def test_confirm_reuses_source_window(result, expected):
    from stock_copilot.watch.engine import advance
    plan, p, now = pending()
    later = now + timedelta(seconds=10)
    event = advance(plan, p, observed(later), later, {"submitted_result": result})
    if expected:
        assert event["reason"] == expected
    else:
        assert not event and p["state"] == "cooldown"
        assert not advance(plan, p, quote(later), later + timedelta(seconds=301))
        assert p["state"] == "seek"


def test_confirmation_is_rechecked_and_held_on_missing_or_changed_evidence():
    from stock_copilot.watch.engine import advance
    for missing in ("quote", "minute", "changed"):
        plan, p, when = pending()
        row = observed(when)
        if missing == "changed":
            row["minute"]["volume_5m_vs_prior"] = 0.5
        else:
            row[missing]["fresh"] = False
        assert not advance(plan, p, row, when, {"submitted_result": "CONFIRMED"})
        assert p["state"] == "cooldown"


def test_initial_review_closes_at_lunch_and_timeout_is_not_a_confirmation():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["initial"] = "review"
    plan["states"]["review"]["timeout"]["seconds"] = 10800
    now = START.replace(hour=11, minute=29)
    p = initial(plan, now)
    e = advance(plan, p, quote(now), now)
    assert e["expires_at"] == "2026-12-21T11:30:00+08:00"
    afternoon = now.replace(hour=13, minute=0)
    assert not advance(plan, p, quote(afternoon), afternoon)
    assert p["state"] == "cooldown" and not p["pending"]


def test_loop_requires_new_observations_and_guard_reset():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["guards"][0]["to"] = "seek"
    plan["states"]["seek"]["transitions"][0].update(to="seek", notify="opportunity")
    p = initial(plan, START)
    def tick(n, price):
        t = START + timedelta(seconds=n)
        return advance(plan, p, quote(t, price), t)
    assert tick(0, 10)["reason"] == "opportunity"
    assert not tick(0, 10)
    assert tick(2, 9)["reason"] == "risk"
    assert not tick(3, 9)
    assert not tick(1, 10)
    assert not tick(4, 9)
    assert not tick(5, 11)
    assert tick(6, 9)["reason"] == "risk"


def test_only_requested_data_loaded_and_no_in_progress_bar(monkeypatch):
    from stock_copilot.auth import Credentials, local_workspace
    from stock_copilot.watch.market import fetch
    clock = Mock(wraps=datetime)
    clock.now.return_value = START
    monkeypatch.setattr(pulse, "datetime", clock)
    symbol = "600001.SH"
    batch = Mock(return_value={symbol: {**quote(START)["quote"], "volume_lots": 1}})
    monkeypatch.setattr(pulse.MarketDossierService, "batch_quotes", batch)
    rows = [{"day": (START + timedelta(minutes=i, seconds=-10)).strftime("%Y-%m-%d %H:%M:%S"),
             "open": 10, "high": 11, "low": 9, "volume": 100, "amount": 1000, "close": 10.1}
            for i in range(-30, 2)]
    bars = Mock(return_value=rows)
    monkeypatch.setattr(pulse, "minute_bars", bars)
    levels = Mock(return_value={"low": 9, "high": 10})
    monkeypatch.setattr(pulse, "prior_levels", levels)
    with local_workspace(Credentials()):
        row = fetch({symbol: {"quote.price"}})[symbol]
        assert row["quote"]["fresh"] and not bars.called and not levels.called
        row = fetch({symbol: {"bar.close", "levels.low"}})[symbol]
        assert bars.call_count == levels.call_count == 1 and batch.call_count == 1
        assert row["bars"][-1]["day"].endswith("10:01:00")
        assert row["bars"][-1]["vwap"] == 10 and row["levels"]["low"] == 9


def test_review_chain_keeps_original_condition_and_deadline():
    from stock_copilot.watch.engine import advance
    plan, p, now = pending()
    plan["states"]["second"] = plan["states"]["review"]
    plan["states"]["review"] = {**plan["states"]["review"],
                                "on_result": {"CONFIRMED": {"to": "second"}}}
    e = advance(plan, p, observed(now), now, {"submitted_result": "CONFIRMED"})
    assert e["state"] == "second" and p["source"]["state"] == "confirm"
    assert not advance(plan, p, quote(now), now, {"submitted_result": "CONFIRMED"})
    assert p["state"] == "cooldown"


def test_expiration_and_unknown_protection_prevent_opportunities():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["guards"][0]["when"] = {"lt": ["minute.vwap", 9.6]}
    plan["states"]["seek"]["transitions"][0].update(to="done", notify="opportunity")
    p = initial(plan, START)
    assert not advance(plan, p, quote(START), START)
    assert p["missing"] == ["minute.vwap"]
    close = START.replace(hour=14, minute=57)
    assert not advance(plan, p, quote(close), close)
    assert p["status"] == "expired"


def test_batch_bound_and_per_symbol_source_selection(monkeypatch):
    from stock_copilot.auth import Credentials, local_workspace
    from stock_copilot.watch import market
    batches = []

    def fake(cache, symbols, breadth, **kwargs):
        batches.append(symbols)
        assert kwargs["sources"]["600001.SH"] == {"minute"}
        assert kwargs["sources"]["600002.SH"] == {"quote"}
        return {"generated_at": START.isoformat(), "instruments": []}

    monkeypatch.setattr(market, "intraday_pulse", fake)
    with local_workspace(Credentials()):
        symbols = {f"{n}.SH": {"quote.price"} for n in range(600001, 600102)}
        symbols["600001.SH"] = {"bar.vwap"}
        market.fetch(symbols)
    assert list(map(len, batches)) == [100, 1]


def test_bar_vwap_outside_observed_prices_is_not_usable():
    rows = [{"day": "2026-12-21 09:31:00", "open": 10, "high": 11, "low": 9,
             "volume": 1, "amount": 1, "close": 10.1}]
    result = pulse.minute_metrics(rows, "2026-12-21", series=True)
    assert result["vwap"] is None and result["bars"][0]["vwap"] is None


def test_new_data_on_unmatched_or_branch_cannot_repeat_old_signal():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["states"]["seek"]["transitions"] = [
        {"when": {"any": [{"gt": ["quote.price", 9]}, {"gt": ["minute.vwap", 11]}]},
         "to": "seek", "notify": "opportunity"}]
    p = initial(plan, START)
    assert advance(plan, p, quote(START), START)
    row = quote(START)
    row["minute"] = {"fresh": True, "vwap": 10, "as_of": START.isoformat()}
    assert not advance(plan, p, row, START)


def test_terminal_initial_does_not_monitor_guards():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan.update(initial="done", states={"done": {"terminal": True}})
    p = initial(plan, START)
    assert not advance(plan, p, quote(START, 8), START)
    assert p["status"] == "completed"


def test_timed_out_review_chain_keeps_evidence():
    from stock_copilot.watch.engine import advance
    plan, p, now = pending()
    plan["states"]["second"] = plan["states"]["review"]
    plan["states"]["review"] = {**plan["states"]["review"],
                                "timeout": {"seconds": 120, "to": "second"}}
    later = now + timedelta(seconds=121)
    request = advance(plan, p, quote(later), later)
    assert request["state"] == "second" and request["evidence"][0]["value"] == 2
    assert not advance(plan, p, quote(later), later, {"submitted_result": "CONFIRMED"})
    assert p["state"] == "cooldown"


def test_delayed_first_scan_does_not_extend_review():
    from stock_copilot.watch.engine import advance, initial
    plan = dict(example(), initial="review")
    p = initial(plan, START)
    now = START + timedelta(seconds=121)
    assert not advance(plan, p, quote(now), now)
    assert p["state"] == "cooldown"


def test_guard_priority_cannot_replay_one_observation_twice():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["guards"] = [{"when": {"lt": ["quote.price", n]}, "to": "seek", "notify": "risk"}
                      for n in (10, 9)]
    p = initial(plan, START)
    row = quote(START, 8)
    assert advance(plan, p, row, START)["reason"] == "risk"
    assert not advance(plan, p, row, START)


def test_watch_batch_excludes_indices_and_unneeded_quotes(monkeypatch, tmp_path):
    batch = Mock(return_value={})
    monkeypatch.setattr(pulse.MarketDossierService, "batch_quotes", batch)
    symbols = ["600001.SH", "600002.SH"]
    pulse.intraday_pulse(tmp_path, symbols, False, True, sources={s: set() for s in symbols})
    assert not batch.called
    pulse.intraday_pulse(tmp_path, symbols, False, True,
                         sources={symbols[0]: {"quote"}, symbols[1]: set()})
    batch.assert_called_once_with(symbols[:1])


def test_earlier_guard_does_not_hide_later_guard_release():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["guards"] = [{"when": {op: ["quote.price", threshold]}, "to": "seek", "notify": "risk"}
                      for op, threshold in (("gt", 12), ("lt", 10))]
    p = initial(plan, START)
    hits = []
    for i, price in enumerate((9, 13, 9, 9)):
        at = START + timedelta(seconds=30*i)
        hits.append(bool(advance(plan, p, quote(at, price), at)))
    assert hits == [True, True, True, False]


def test_cached_true_branch_does_not_hide_new_matching_quote():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["guards"][0]["when"] = {"all": [
        {"time_in": [["10:01", "10:30"]]},
        {"any": [{"lt": ["minute.vwap", 10]}, {"lt": ["quote.price", 9]}]},
    ]}
    before = START - timedelta(seconds=30)
    p = initial(plan, before)
    minute = {"fresh": True, "vwap": 9.9, "as_of": "2026-12-21T10:00:00+08:00"}
    assert not advance(plan, p, dict(quote(before, 10.5), minute=minute), before)
    result = advance(plan, p, dict(quote(START, 8.9), minute=minute), START)
    assert result and result["reason"] == "risk"


def test_unrequested_shared_feeds_are_not_consumed_before_stage_entry():
    from stock_copilot.watch.engine import advance, initial
    plan = example()
    plan["states"]["confirm"] = {"transitions": [
        {"when": {"lt": ["minute.vwap", 10]}, "to": "done", "notify": "risk"}
    ]}
    p = initial(plan, START)
    minute = {"fresh": True, "vwap": 9.9, "as_of": "2026-12-21T10:01:00+08:00"}
    assert not advance(plan, p, dict(quote(START), minute=minute), START)
    assert "minute" not in p["seen"]
    later = START + timedelta(seconds=30)
    assert advance(plan, p, dict(quote(later), minute=minute), later)["reason"] == "risk"


def test_cached_transition_does_not_hide_risk_on_a_new_quote():
    from stock_copilot.watch.engine import advance, initial
    from stock_copilot.watch.rules import validate_plan
    plan = validate_plan(dict(example(), guards=[], states={
        "seek": {"transitions": [
            {"when": {"gt": ["minute.vwap", 9]}, "to": "seek", "notify": "opportunity"},
            {"when": {"lt": ["quote.price", 9]}, "to": "done", "notify": "risk"},
        ]},
        "done": {"terminal": True},
    }))
    p = initial(plan, START)
    minute = {"vwap": 10, "fresh": True, "as_of": START.replace(second=0).isoformat()}
    assert advance(plan, p, dict(quote(START), minute=minute), START)["reason"] == "opportunity"
    later = START + timedelta(seconds=12)
    event = advance(plan, p, dict(quote(later, 8), minute=minute), later)
    assert event and event["reason"] == "risk"


@pytest.mark.parametrize("price,notify,other,expected", [
    (8, False, False, "done"), (10, False, False, "seek"),
    (8, True, False, "cooldown"), (8, False, True, "cooldown"),
    (None, False, False, "cooldown"),
])
def test_review_can_confirm_its_own_guard_without_bypassing_protection(price, notify, other, expected):
    from stock_copilot.watch.engine import advance, initial
    from stock_copilot.watch.rules import validate_plan
    plan = example()
    plan["guards"] = [{"when": {"lt": ["quote.price", 9]}, "to": "review"}]
    if other:
        plan["guards"].append({"when": {"lt": ["minute.vwap", 9]}, "to": "done", "notify": "risk"})
    review = plan["states"]["review"]
    review["on_result"]["WAIT"] = {"to": "seek"}
    if not notify:
        del review["on_result"]["CONFIRMED"]["notify"]
    plan = validate_plan(plan)
    p = initial(plan, START)
    assert advance(plan, p, quote(START, 8), START)["type"] == "review.requested"
    later = START + timedelta(seconds=12)
    resolution = {"submitted_result": "CONFIRMED"}
    assert not advance(plan, p, quote(later, price) if price else {}, later, resolution)
    if notify:
        assert resolution["reason"] == "guard_blocked" and resolution["guards"][0]["matched"]
    assert p["state"] == expected
