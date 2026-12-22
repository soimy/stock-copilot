"""Plan validation and three-valued conditions on synthetic observations."""

import json
from datetime import timedelta, timezone

import pytest

from stock_copilot.watch.rules import RESULTS, check, fields, validate_plan
from test_watch_engine import START, example, observed, quote

NOW = START + timedelta(seconds=175)
ABOVE = {"gt": ["quote.price", 9]}
WINDOW = {"time_in": [["10:00", "10:05"]]}


def test_validate_design_and_standalone_price_plan():
    plan = example()
    assert validate_plan(plan) == plan
    assert set(RESULTS) == set(plan["states"]["review"]["on_result"])
    assert validate_plan({**plan, "initial": "review"})["initial"] == "review"
    del plan["guards"]
    plan.update(symbol="sh510300", valid_from="2026-12-21T01:30Z", summary="观察", turn_id="t")
    plan["states"] = {"seek": {"transitions": [{"when": ABOVE, "to": "seek", "notify": "risk"}]}}
    saved = validate_plan(plan)
    assert json.loads(json.dumps(saved, allow_nan=False)) == saved
    assert saved["symbol"] == "510300.SH" and saved["valid_from"] == "2026-12-21T09:30:00+08:00"
    assert plan["symbol"] == "sh510300" and not saved.get("guards")


@pytest.mark.parametrize("change", [
    lambda p: p.update(webhook="https://invalid"),
    lambda p: p.update(symbol="00001.HK"),
    lambda p: p.update(symbol="../600001"),
    lambda p: p.update(valid_from="2026-12-21T09:30:00"),
    lambda p: p.update(valid_until=p["valid_from"]),
    lambda p: p.update(initial=[]),
    lambda p: p.update(initial="missing"),
    lambda p: p.update(guards={}),
    lambda p: p.update(turn_id=34),
    lambda p: p["guards"][0].update(notify="opportunity"),
    lambda p: p["guards"][0].update(to="missing"),
    lambda p: p["states"].update(orphan={"terminal": True}),
    lambda p: p["states"]["done"].update(terminal=1),
    lambda p: p["states"]["done"].update(timeout={"seconds": 1, "to": "seek"}),
    lambda p: p["states"]["seek"].update(transitions=[]),
    lambda p: p["states"]["seek"]["transitions"][0].update(notify="order"),
    lambda p: p["states"]["seek"]["transitions"][0].update(to="missing"),
    lambda p: p["states"]["seek"]["transitions"][0].update(when=WINDOW, notify="risk"),
    lambda p: p["states"]["seek"]["transitions"][0].update(when={"any": [WINDOW, ABOVE]}, notify="risk"),
    lambda p: p["states"]["confirm"]["transitions"][0].update(notify="opportunity"),
    lambda p: p["states"]["review"].update(question="  "),
    lambda p: p["states"]["review"].pop("timeout"),
    lambda p: p["states"]["review"]["on_result"].pop("WAIT"),
    lambda p: p["states"]["review"]["on_result"]["WAIT"].update(notify="opportunity"),
    lambda p: p["states"]["review"]["on_result"]["CONFIRMED"].update(notify="risk"),
    lambda p: p["states"]["cooldown"]["timeout"].update(notify="risk"),
    lambda p: p["states"]["cooldown"]["timeout"].update(seconds=0),
    lambda p: p["states"]["cooldown"]["timeout"].update(seconds=True),
    lambda p: p["states"]["cooldown"]["timeout"].update(seconds=1.1),
    lambda p: p["states"]["cooldown"]["timeout"].update(seconds=10**30),
    lambda p: p["states"]["cooldown"]["timeout"].update(seconds=float("inf")),
])
def test_reject_invalid_plan(change):
    plan = example()
    change(plan)
    with pytest.raises(ValueError):
        validate_plan(plan)


@pytest.mark.parametrize("condition", [
    {}, None, {"shell": "reboot"}, {"not": [ABOVE]}, {"all": []}, {"any": [ABOVE, {}]},
    {"lt": ["quote.price"]}, {"gt": ["quote.price", 10], "and": []},
    {"gt": [12, 10]}, {"gt": ["quote.typo", 10]}, {"gt": ["quote.price", "10"]},
    {"lte": ["quote.price", True]}, {"lte": ["quote.price", float("nan")]},
    {"lte": ["quote.price", 10**500]}, {"gt": ["quote.price", "minute.change_5m_pct"]},
    {"gt": ["quote.change_pct", "minute.volume_5m_vs_prior"]},
    {"between": ["quote.price", 10, 9]}, {"between": ["quote.price", 1, {}]},
    {"time_in": []}, {"time_in": [["9:00", "10:00"]]}, {"time_in": [["13:00", "12:00"]]},
    {"time_in": [["12:00", "24:61"]]}, {"gt": ["bar.close", 1]},
    {"consecutive_1m": [2, ABOVE]}, {"consecutive_1m": [0, {"gt": ["bar.close", 1]}]},
    {"consecutive_1m": [1, {"consecutive_1m": [2, {"gt": ["bar.close", 2]}]}]},
])
def test_reject_invalid_nested_conditions(condition):
    plan = example()
    plan["guards"][0]["when"] = {"not": {"any": [ABOVE, condition]}}
    with pytest.raises(ValueError):
        validate_plan(plan)


def test_reject_deep_nesting():
    plan = example()
    condition = ABOVE
    for _ in range(1000):
        condition = {"not": condition}
    plan["guards"][0]["when"] = condition
    with pytest.raises(ValueError):
        validate_plan(plan)


def test_three_values_and_evidence():
    row = quote(NOW)
    unknown = {"not": {"lte": ["minute.vwap", "quote.price"]}}
    below = {"lt": ["quote.price", 10]}
    assert fields({"any": [WINDOW, unknown]}) == {"quote.price", "minute.vwap"}
    assert check(unknown, row, NOW, START)[0] is None
    for op, condition, expected in [
        ("all", below, False), ("all", ABOVE, None), ("any", below, None), ("any", ABOVE, True),
    ]:
        assert check({op: [unknown, condition]}, row, NOW, START)[0] is expected
    assert check({"any": [unknown, ABOVE]}, row, NOW, START)[1] == [
        {"field": "quote.price", "value": 10, "required": 9, "as_of": NOW.isoformat()}]
    for invalid in (None, True, 0, float("inf"), float("nan"), "12"):
        assert check({"not": ABOVE}, quote(NOW, invalid), NOW, START)[0] is None
    row["quote"]["fresh"] = False
    assert check({"not": ABOVE}, row, NOW, START)[0] is None


def test_price_bounds_and_beijing_time_windows():
    row = {**quote(NOW), "levels": {"high": 10, "low": 9, "as_of": "2026-12-18"}}
    for condition in ({"between": ["quote.price", "levels.low", "levels.high"]},
                      {"between": ["quote.price", 10, 11]}, {"eq": ["quote.price", "levels.high"]},
                      {"gte": ["quote.price", 10]}, {"lte": ["quote.price", 10]}):
        assert check(condition, row, NOW, START)[0] is True
    _, facts = check({"between": ["quote.price", "levels.low", "levels.high"]}, row, NOW, START)
    assert facts == [{"field": "quote.price", "value": 10, "as_of": NOW.isoformat(),
                      "required": [9, 10], "references": {"levels.low": "2026-12-18", "levels.high": "2026-12-18"}}]
    for minute, expected in ((0, True), (4, True), (5, False)):
        utc = NOW.replace(minute=minute, second=0).astimezone(timezone.utc)
        assert check(WINDOW, {}, utc, START)[0] is expected


def test_consecutive_completed_minutes_use_each_bars_own_vwap():
    row = observed(NOW)
    condition = example()["states"]["confirm"]["transitions"][0]["when"]
    assert fields(condition) == {"bar.close", "bar.vwap", "minute.volume_5m_vs_prior"}
    as_of = row["minute"]["as_of"]
    assert check(condition, row, NOW, START) == (True, [
        {"field": "consecutive_1m", "value": 2, "required": 2, "as_of": as_of},
        {"field": "minute.volume_5m_vs_prior", "value": 1.7, "required": 1.5, "as_of": as_of},
    ])
    row["bars"][0]["vwap"] = 10.2
    assert check(condition, row, NOW, START)[0] is False
    row["bars"][0]["vwap"] = None
    assert check({"not": condition}, row, NOW, START)[0] is None


def test_consecutive_ignores_partial_minutes_gaps_lunch_and_stale_rows():
    condition = {"not": {"consecutive_1m": [2, {"gt": ["bar.close", 9]}]}}
    row = observed(NOW)
    entered = NOW.replace(minute=2, second=0)
    assert check(condition, row, NOW, entered)[0] is False
    assert check(condition, row, NOW, entered + timedelta(seconds=1))[0] is None
    row["minute"]["fresh"] = False
    assert check(condition, row, NOW, START)[0] is None
    for first, last in (("10:04", "10:04"), ("10:02", "10:04"), ("11:30", "13:01")):
        row = observed(NOW)
        for bar, clock in zip(row["bars"], [first, last]):
            bar["day"] = f"2026-12-21 {clock}:00"
        row["minute"]["as_of"] = f"2026-12-21T{last}:00+08:00"
        assert check(condition, row, NOW.replace(hour=13, minute=1), START)[0] is None
