"""Workspace isolation, event replay, optimistic concurrency and review lifecycle."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from stock_copilot.auth import Credentials, KeyStore, local_workspace
from test_watch_engine import START, example, observed, quote


@pytest.fixture
def watch(monkeypatch):
    from stock_copilot.watch import store
    with local_workspace(Credentials()):
        clock = [START]
        monkeypatch.setattr(store, "now", lambda: clock[0])
        monkeypatch.setattr(store.market, "fetch", lambda needs: {s: observed(clock[0]) for s in needs})
        yield store, clock


def test_idempotent_creation_control_and_replacement(watch):
    store, clock = watch
    req = store.put("one", example())
    assert store.put("one", example()) == req
    pid = req["plan_id"]
    assert req["revision"] == 1 and len(store.plans()["plans"]) == 1
    with pytest.raises(ValueError):
        store.put("one", dict(example(), symbol="600002"))
    assert store.control(pid, 1, "pause")["status"] == "paused"
    assert store.scan()["events"] == []
    store.control(pid, 1, "resume")
    store.scan()
    assert store.plans(pid)["plans"][0]["state"] == "confirm"
    changed = store.put("two", dict(example(), symbol="600002"), pid, 1)
    assert changed["revision"] == 2 and changed["state"] == "seek"
    with pytest.raises(ValueError):
        store.control(pid, 1, "cancel")
    store.control(pid, 2, "cancel")
    with pytest.raises(ValueError):
        store.control(pid, 2, "resume")


def review(watch):
    store, clock = watch
    pid = store.put("one", example())["plan_id"]
    assert store.scan()["events"] == []
    clock[0] += timedelta(seconds=175)
    e, = store.scan()["events"]
    assert e["type"] == "review.requested" and e["plan_id"] == pid
    assert store.scan()["events"] == []
    return e


def test_resolve_idempotency_pagination_and_replay(watch):
    store, clock = watch
    e = review(watch)
    args = (e["event_id"], 1, "CONFIRMED", "合成证据")
    result = store.resolve(*args)
    assert store.resolve(*args) == result
    assert result["events"][0]["reason"] == "opportunity"
    audit = result["resolution"]
    assert audit["submitted_result"] == audit["effective_result"] == "CONFIRMED"
    assert audit["reason"] is None and audit["next_state"] == "done"
    assert audit["evidence"] == e["evidence"]
    assert "resolution" not in result["events"][0]
    with pytest.raises(ValueError):
        store.resolve(e["event_id"], 1, "WAIT", "no")
    page = store.events(0, 1)
    assert page["has_more"] and not page["events"][0]["active"]
    assert page["next_cursor"] == e["cursor"]
    page = store.events(page["next_cursor"])
    assert not page["has_more"] and page["events"][0]["active"]
    clock[0] += timedelta(minutes=3)
    assert not store.events(e["cursor"])["events"][0]["active"]


def test_confirmation_rechecks_price_and_keeps_the_original_decision(watch, monkeypatch):
    store, clock = watch
    plan = example()
    plan["states"]["seek"]["transitions"][0]["to"] = "review"
    del plan["states"]["confirm"]
    store.put("price", plan)
    e, = store.scan()["events"]
    clock[0] += timedelta(seconds=12)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 10.3) for s in needs})
    args = e["event_id"], 1, "CONFIRMED", "合成复核意见"
    result = store.resolve(*args)
    assert not result["events"]
    audit = result["resolution"]
    assert audit["submitted_result"] == "CONFIRMED" and audit["effective_result"] == "WAIT"
    assert audit["reason"] == "condition_not_met" and audit["next_state"] == "cooldown"
    assert audit["resolved_at"] == clock[0].isoformat() and not audit["missing"]
    assert audit["evidence"] == [{"field": "quote.price", "value": 10.3,
                                  "as_of": clock[0].isoformat(), "required": [9.8, 10.1]}]
    clock[0] += timedelta(minutes=5)
    monkeypatch.setattr(store.market, "fetch", lambda needs: pytest.fail("unexpected replay fetch"))
    assert store.resolve(*args) == result
    history, = store.events()["events"]
    assert history["resolution"] == audit and history["evidence"] == e["evidence"]
    assert args[-1] not in str(history) and not history["active"]


@pytest.mark.parametrize("missing,reason", [
    ("minute", "condition_unknown"), ("quote", "guard_blocked"),
])
def test_incomplete_recheck_explains_which_data_blocked_confirmation(watch, monkeypatch, missing, reason):
    store, clock = watch
    e = review(watch)
    row = observed(clock[0])
    del row[missing]
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: row for s in needs})
    audit = store.resolve(e["event_id"], 1, "CONFIRMED", "ok")["resolution"]
    assert audit["effective_result"] == "INSUFFICIENT_DATA" and audit["reason"] == reason
    assert store.plans(e["plan_id"])["plans"][0]["last_missing_at"] is None
    assert any(name.startswith(missing + ".") for name in audit["missing"])
    if missing == "quote":
        assert audit["guards"] == [{"index": 0, "matched": None, "evidence": []}]


def test_legacy_resolution_replays_without_inferring_a_result(watch):
    store, clock = watch
    e = review(watch)
    args = e["event_id"], 1, "WAIT", "ok"
    answer = store.resolve(*args)
    assert answer.pop("resolution")["effective_result"] == "WAIT"
    with store._db() as db, db:
        db.execute("UPDATE watch_events SET resolution=json_remove(resolution,'$.response.resolution')")
    assert store.resolve(*args) == answer
    assert "resolution" not in store.events()["events"][0]


def test_clock_rollback_during_review_leaves_request_retryable(watch, monkeypatch):
    store, clock = watch
    store.put("one", dict(example(), initial="review", valid_from=START.isoformat()))
    e, = store.scan()["events"]
    args = e["event_id"], 1, "WAIT", "ok"
    original = store.market.fetch

    def rollback(needs):
        clock[0] -= timedelta(seconds=1)
        return original(needs)

    monkeypatch.setattr(store.market, "fetch", rollback)
    with pytest.raises(ValueError, match="复核已失效"):
        store.resolve(*args)
    pending, = store.events()["events"]
    assert pending["active"] and "resolution" not in pending
    clock[0] = START
    monkeypatch.setattr(store.market, "fetch", original)
    assert store.resolve(*args)["resolution"]["effective_result"] == "WAIT"


@pytest.mark.parametrize("delay,reason", [(119, "risk"), (120, "expired"), (121, "expired")])
def test_risk_only_withdraws_live_opportunities(watch, monkeypatch, delay, reason):
    store, clock = watch
    plan = dict(example(), states={
        "seek": {"transitions": [{"when": {"gte": ["quote.price", 10]},
                                  "to": "seek", "notify": "opportunity"}]},
        "done": {"terminal": True},
    })
    pid = store.put("same", plan)["plan_id"]
    other = store.put("other", dict(plan, guards=[], states={"seek": plan["states"]["seek"]}))["plan_id"]
    store.scan()
    clock[0] += timedelta(seconds=delay)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 9) for s in needs})
    risk, = store.scan()["events"]
    assert risk["plan_id"] == pid and risk["reason"] == "risk"
    store.control(pid, 1, "cancel")
    first, second, last = store.events()["events"]
    assert first["inactive_reason"] == reason
    assert second["plan_id"] == other and second["active"] == (delay < 120)
    assert last["inactive_reason"] == "cancel"


@pytest.mark.parametrize("action", ["pause", "cancel", "replace", "timeout"])
def test_expired_review_keeps_its_first_inactive_reason(watch, action):
    store, clock = watch
    request = review(watch)
    clock[0] += timedelta(seconds=120)
    if action == "timeout":
        store.scan()
    elif action == "replace":
        store.put("next", example(), request["plan_id"], 1)
    else:
        store.control(request["plan_id"], 1, action)
    event, = store.events()["events"]
    assert event["inactive_reason"] == "expired"


def test_expiry_and_cancel_disallow_old_reviews(watch):
    store, clock = watch
    e = review(watch)
    clock[0] += timedelta(seconds=120)
    with pytest.raises(ValueError):
        store.resolve(e["event_id"], 1, "CONFIRMED", "too late")
    assert store.scan()["events"] == []
    assert store.plans()["plans"][0]["state"] == "cooldown"
    store.control(e["plan_id"], 1, "cancel")
    assert not store.events()["events"][0]["active"]


def test_preview_has_no_storage_dependency_and_reports_expiry(watch, monkeypatch):
    store, clock = watch
    monkeypatch.setattr(store, "_db", lambda: pytest.fail("preview touched the ledger"))
    plan = dict(example(), summary="放量", guards=[], states={
        "seek": {"transitions": [{"when": {"all": [{"gt": ["quote.price", 11]},
                {"gte": ["minute.volume_5m_vs_prior", 1.5]}]}, "to": "done", "notify": "opportunity"}]},
        "done": {"terminal": True},
    })
    clock[0] = START.replace(hour=15)
    preview = store.preview(plan)
    assert preview["expired"] and not preview["stage_notifications"][0]["warnings"]


@pytest.mark.parametrize("waiting", ["review", "cooldown"])
def test_independent_opportunity_supersedes_old_review_and_survives_cooldown(watch, monkeypatch, waiting):
    store, clock = watch
    spec = Path(__file__).parents[1] / "docs/superpowers/specs/2026-12-21-watch-plan-design.md"
    sample = spec.read_text().split("### 独立直推", 1)[1].split("```json", 1)[1].split("```", 1)[0]
    strong, normal = json.loads(sample)
    direct = store.put("direct", strong)["plan_id"]
    other = store.put("review", normal)["plan_id"]
    request, = store.scan()["events"]
    assert request["plan_id"] == other and request["type"] == "review.requested"
    if waiting == "cooldown":
        store.resolve(request["event_id"], 1, "WAIT", "test")
    assert store.plans(other)["plans"][0]["state"] == waiting
    clock[0] += timedelta(seconds=15)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 11) for s in needs})
    alert, = store.scan()["events"]
    assert alert["plan_id"] == direct and alert["reason"] == "opportunity"
    assert not store.events()["events"][0]["active"] and not store.scan()["events"]
    assert store.plans(other)["plans"][0]["status"] == "completed"


def test_readme_risk_plan_stays_active_while_user_decides(watch, monkeypatch):
    store, clock = watch
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    demo = readme.split("watchlist put --stdin <<'JSON'\n", 1)[1].split("\nJSON", 1)[0]
    risk = store.put(**json.loads(demo))
    short = example()
    when = risk["plan"]["states"]["observe"]["transitions"][0]["when"]
    short["guards"] = [{"when": when, "to": "done"}]  # Only the independent plan alerts.
    pid = store.put("short", short)["plan_id"]
    store.scan()
    clock[0] += timedelta(seconds=175)
    request, = store.scan()["events"]
    assert request["plan_id"] == pid and request["type"] == "review.requested"
    assert store.control(pid, 1, "pause")["pending"] is None
    with pytest.raises(ValueError, match="复核已失效"):
        store.resolve(request["event_id"], 1, "WAIT", "stale")

    def tick(price):
        clock[0] += timedelta(seconds=12)
        monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], price) for s in needs})
        return store.scan()["events"]

    alert, = tick(9)
    assert alert["plan_id"] == risk["plan_id"] and alert["reason"] == "risk"
    assert not tick(9) and store.plans(pid)["plans"][0]["status"] == "paused"
    assert store.control(pid, 1, "resume")["state"] == "seek"
    assert not tick(10)
    again, = tick(9.6)
    assert again["plan_id"] == risk["plan_id"] and again["event_id"] != alert["event_id"]
    assert store.plans(pid)["plans"][0]["status"] == "completed"


def test_unheld_shared_symbol_scan_and_cross_workspace(watch, monkeypatch):
    store, clock = watch
    e = review(watch)
    store.put("two", example())
    calls = []
    def crash(needs):
        calls.append(needs)
        return {s: quote(clock[0], 9) for s in needs}
    monkeypatch.setattr(store.market, "fetch", crash)
    clock[0] += timedelta(seconds=15)
    result = store.scan()
    assert len(result["events"]) == 2 and all(x["reason"] == "risk" for x in result["events"])
    assert len(calls) == 1 and list(calls[0]) == ["600001.SH"]
    with pytest.raises(ValueError):
        store.resolve(e["event_id"], 1, "CONFIRMED", "too late")
    with local_workspace(Credentials(KeyStore().issue()["api_key"])):
        assert not store.events()["events"] and not store.plans()["plans"]
        assert store.plans()["scan_stats"] is None
        with pytest.raises(ValueError):
            store.control(e["plan_id"], 1, "pause")
        with pytest.raises(ValueError):
            store.resolve(e["event_id"], 1, "WAIT", "other")


def test_out_of_order_scan_loses_to_newer_nontriggering_observation(watch, monkeypatch):
    store, clock = watch
    store.put("one", example())
    calls = []
    def fetch(needs):
        calls.append(1)
        if len(calls) == 1:
            clock[0] += timedelta(seconds=5)
            store.scan()
            return {"600001.SH": quote(START, 9)}
        return {"600001.SH": quote(clock[0], 11)}
    monkeypatch.setattr(store.market, "fetch", fetch)
    assert store.scan()["events"] == []
    assert store.plans()["plans"][0]["state"] == "seek"
    assert store.events()["events"] == []


def test_non_trading_and_outside_validity_skip_fetch(watch, monkeypatch):
    store, clock = watch
    store.put("one", example())
    monkeypatch.setattr(store.market, "fetch", lambda n: pytest.fail("unexpected request"))
    for hour in (8, 12, 16):
        clock[0] = START.replace(hour=hour)
        assert store.scan()["events"] == []
    assert store.plans()["plans"][0]["status"] == "expired"
    assert store.plans()["scan_stats"] is None


def test_scan_stats_count_committed_checks_by_day_and_revision(watch, monkeypatch):
    store, clock = watch
    plan = dict(example(), valid_until="2026-12-22T14:57:00+08:00")
    pid = store.put("one", plan)["plan_id"]
    store.put("two", plan)
    assert store.plans()["scan_stats"] is None
    ticks = iter([1, 1.125, 2, 2.375, 3, 3.25])
    monkeypatch.setattr(store, "monotonic", lambda: next(ticks))
    first = store.scan()
    assert (first["duration_ms"], first["missing_plans"]) == (125, 0)
    store.control(pid, 1, "pause")
    clock[0] += timedelta(seconds=30)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: {} for s in needs})
    second = store.scan()
    assert (second["duration_ms"], second["scanned"], second["missing_plans"]) == (375, 1, 1)
    store.control(pid, 1, "resume")
    data = store.plans(pid)
    assert data["scan_stats"] == {
        "day": "2026-12-21", "rounds": 2, "plan_checks": 3, "missing_checks": 1,
        "missing_rate_pct": 33.33, "avg_duration_ms": 250, "max_duration_ms": 375,
        "last_duration_ms": 375, "last_scan_at": clock[0].isoformat(),
        "first_scan_at": START.isoformat(), "max_scan_gap_seconds": 30,
    }
    assert data["plans"][0]["scan_count"] == 1
    store.put("changed", plan, pid, 1)
    assert store.plans(pid)["plans"][0]["scan_count"] == 0
    clock[0] += timedelta(days=1)
    assert store.plans()["scan_stats"] is None
    store.scan()
    stats = store.plans()["scan_stats"]
    assert (stats["rounds"], stats["plan_checks"], stats["missing_rate_pct"]) == (1, 2, 100)
    item, = store.plans(pid)["plans"]
    assert item["scan_count"] == item["missing_scan_count"] == 1 and item["last_scan"] is None


def test_missing_history_survives_recovery_but_resets_with_revision(watch, monkeypatch):
    store, clock = watch
    pid = store.put("new", example())["plan_id"]
    market = store.market.fetch

    def scan(missing):
        clock[0] += timedelta(seconds=15)
        monkeypatch.setattr(store.market, "fetch", (lambda needs: {s: {} for s in needs}) if missing else market)
        store.scan()
        return store.plans(pid)["plans"][0]

    scan(True)
    last = scan(True)
    assert last["max_consecutive_missing"] == 2
    assert last["last_missing_at"] == clock[0].isoformat()
    assert last["last_missing_fields"] == ["quote.price"]
    recovered = scan(False)
    assert not recovered["missing"] and recovered["last_missing_at"] == last["last_missing_at"]
    assert recovered["last_missing_fields"] == last["last_missing_fields"]
    current = scan(True)
    assert current["max_consecutive_missing"] == 2 and current["missing_scan_count"] == 3
    assert "bar.close" in current["last_missing_fields"]
    reset = store.put("replace", example(), pid, 1)
    assert reset["max_consecutive_missing"] == 0
    assert reset["last_missing_at"] is None and not reset["last_missing_fields"]


def test_older_missing_quote_preserves_most_recent_fields_and_time(watch, monkeypatch):
    store, clock = watch
    pid = store.put("one", example())["plan_id"]
    store.scan()
    clock[0] += timedelta(seconds=30)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: {} for s in needs})
    store.scan()
    latest = store.plans(pid)["plans"][0]
    clock[0] -= timedelta(seconds=1)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0]) for s in needs})
    store.scan()
    current = store.plans(pid)["plans"][0]
    assert current["last_missing_at"] == latest["last_missing_at"]
    assert current["last_missing_fields"] == latest["last_missing_fields"]
    assert current["max_consecutive_missing"] == 2


def test_scan_gaps_exclude_lunch_and_reset_on_a_new_day(watch):
    store, clock = watch
    store.put("one", dict(example(), valid_until="2026-12-22T14:57:00+08:00"))
    clock[0] = START.replace(hour=11, minute=29, second=50)
    store.scan()
    assert store.plans()["scan_stats"]["max_scan_gap_seconds"] is None
    clock[0] = START.replace(hour=12)
    assert not store.scan()["scanned"]
    clock[0] = START.replace(hour=13, minute=0, second=5)
    store.scan()
    assert store.plans()["scan_stats"]["max_scan_gap_seconds"] == 15
    clock[0] += timedelta(seconds=45, milliseconds=250)
    store.scan()
    clock[0] += timedelta(seconds=15)
    store.scan()
    assert store.plans()["scan_stats"]["max_scan_gap_seconds"] == 45.25
    clock[0] = START + timedelta(days=1)
    store.scan()
    stats = store.plans()["scan_stats"]
    assert stats["first_scan_at"] == clock[0].isoformat() and stats["max_scan_gap_seconds"] is None


def test_legacy_scanner_between_missing_checks_preserves_gap_and_breaks_streak(watch, monkeypatch):
    store, clock = watch
    pid = store.put("one", example())["plan_id"]
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: {} for s in needs})
    store.scan()
    clock[0] += timedelta(seconds=60)
    # A running older host updates only the original progress fields and daily counters.
    with store._db() as db, db:
        db.execute("""UPDATE watch_plans SET seq=seq+1, progress=json_set(progress,
                      '$.scan_count',2,'$.last_scan',?,'$.missing',json('[]'),'$.last_error',NULL)
                      WHERE plan_id=?""", (clock[0].isoformat(), pid))
        db.execute("""UPDATE watch_scan_stats SET rounds=2,plan_checks=2,last_scan_at=?
                      WHERE day=?""", (clock[0].isoformat(), clock[0].date().isoformat()))
    clock[0] += timedelta(seconds=15)
    store.scan()
    result = store.plans(pid)
    assert result["plans"][0]["max_consecutive_missing"] == 1
    assert result["scan_stats"]["max_scan_gap_seconds"] == 60
    assert result["scan_stats"]["first_scan_at"] == START.isoformat()


def test_upgrading_midday_does_not_invent_first_scan_or_lose_counts(watch):
    store, clock = watch
    store.put("one", example())
    store.scan()
    clock[0] += timedelta(seconds=30)
    store.scan()
    with store._db() as db, db:
        db.execute("DROP TABLE watch_scan_timing")
    assert store.plans()["scan_stats"]["first_scan_at"] is None
    clock[0] += timedelta(seconds=20)
    store.scan()
    stats = store.plans()["scan_stats"]
    assert stats["first_scan_at"] is None and stats["rounds"] == 3
    assert stats["max_scan_gap_seconds"] == 20


@pytest.mark.parametrize("delay", [1, 13 * 3600])
def test_empty_retry_does_not_move_scan_into_lunch_or_the_next_day(watch, monkeypatch, delay):
    store, clock = watch
    before_lunch = START.replace(hour=11, minute=29, second=59)
    clock[0] = before_lunch
    store.put("one", example())
    pid = store.put("two", example())["plan_id"]

    def replace_then_delay(needs):
        if "600001.SH" in needs:
            store.put("changed", dict(example(), symbol="600002.SH"), pid, 1)
        else:
            clock[0] += timedelta(seconds=delay)
        return {s: quote(clock[0], 12) for s in needs}

    monkeypatch.setattr(store.market, "fetch", replace_then_delay)
    assert store.scan()["scanned"] == 1
    if clock[0].date() != before_lunch.date():
        assert store.plans()["scan_stats"] is None
    clock[0] = before_lunch
    assert store.plans()["scan_stats"]["last_scan_at"] == before_lunch.isoformat()


def test_older_check_cannot_overwrite_latest_time_and_duration(watch, monkeypatch):
    store, clock = watch
    store.put("one", example())
    ticks = iter([1, 1.125, 2, 2.375])
    monkeypatch.setattr(store, "monotonic", lambda: next(ticks))
    store.scan()
    clock[0] -= timedelta(seconds=1)
    store.scan()
    stats = store.plans()["scan_stats"]
    assert stats["last_scan_at"] == START.isoformat() and stats["last_duration_ms"] == 125
    assert stats["max_scan_gap_seconds"] is None
    assert stats["rounds"] == 2 and stats["max_duration_ms"] == 375


def test_100_quiet_scans_do_no_extra_work(watch, monkeypatch):
    store, clock = watch
    store.put("one", example())
    store.put("two", example())
    calls = []
    def fetch(needs):
        assert needs == {"600001.SH": {"quote.price"}}
        calls.append(1)
        return {"600001.SH": quote(clock[0], 12)}
    monkeypatch.setattr(store.market, "fetch", fetch)
    for _ in range(100):
        assert not store.scan()["events"]
        clock[0] += timedelta(seconds=15)
    assert len(calls) == 100 and store.plans()["latest_cursor"] == 0


def test_cancel_during_scan_and_pending_revision_revocation(watch, monkeypatch):
    store, clock = watch
    event = review(watch)
    pid = event["plan_id"]
    store.put("replace", example(), pid, 1)
    assert not store.events()["events"][0]["active"]
    with pytest.raises(ValueError):
        store.resolve(event["event_id"], 1, "CONFIRMED", "stale")
    def fetch(needs):
        store.control(pid, 2, "cancel")
        return {"600001.SH": quote(clock[0], 9)}
    monkeypatch.setattr(store.market, "fetch", fetch)
    assert not store.scan()["events"]
    assert store.plans(pid)["plans"][0]["status"] == "cancelled"


def test_revoke_during_scan(watch, monkeypatch):
    from stock_copilot.auth import AuthError
    store, clock = watch
    keys = KeyStore()
    who = keys.issue()
    with local_workspace(Credentials(who["api_key"])):
        store.put("one", example())
        def revoke(needs):
            keys.revoke(who["user_id"])
            return {"600001.SH": quote(clock[0], 9)}
        monkeypatch.setattr(store.market, "fetch", revoke)
        with pytest.raises(AuthError):
            store.scan()


def test_duplicate_resolution_during_fetch_is_idempotent(watch, monkeypatch):
    store, clock = watch
    event = review(watch)
    args = event["event_id"], 1, "CONFIRMED", "same"
    nested = []
    original = store.market.fetch
    def fetch(needs):
        monkeypatch.setattr(store.market, "fetch", original)
        nested.append(store.resolve(*args))
        return original(needs)
    monkeypatch.setattr(store.market, "fetch", fetch)
    assert store.resolve(*args) == nested[0]
    assert len(store.events()["events"]) == 2


def test_expired_plan_cannot_be_silently_reenabled(watch):
    store, clock = watch
    pid = store.put("one", example())["plan_id"]
    clock[0] = START.replace(hour=15)
    with pytest.raises(ValueError):
        store.put("renew", dict(example(), valid_until="2026-12-22T15:00:00+08:00"), pid, 1)


def test_shared_symbol_future_start_and_stale_scan_clock(watch, monkeypatch):
    store, clock = watch
    pid = store.put("one", example())["plan_id"]
    later = store.put("two", dict(example(), valid_from="2026-12-21T10:30:00+08:00"))
    assert store.scan()["scanned"] == 1
    assert store.plans(later["plan_id"])["plans"][0]["last_scan"] is None
    stamp = store.plans(pid)["plans"][0]["last_scan"]
    assert stamp == START.isoformat()
    clock[0] += timedelta(seconds=30)
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: {} for s in needs})
    store.scan()
    current = store.plans(pid)["plans"][0]
    assert current["last_scan"] == stamp and current["last_error"]


def test_conflict_retry_must_not_return_other_cancelled_event(watch, monkeypatch):
    store, clock = watch
    first = store.put("first", example())["plan_id"]
    second = store.put("second", example())["plan_id"]
    calls = []
    def fetch(needs):
        if not calls:
            store.put("update", example(), second, 1)
        else:
            store.control(first, 1, "cancel")
        calls.append(1)
        return {s: quote(clock[0], 9 if len(calls) == 1 else 12) for s in needs}
    monkeypatch.setattr(store.market, "fetch", fetch)
    assert not store.scan()["events"]
    assert not store.events()["events"][0]["active"]


def test_duplicate_resolution_between_preflight_reads(watch, monkeypatch):
    store, clock = watch
    event = review(watch)
    args = event["event_id"], 1, "CONFIRMED", "same"
    original = store._get
    nested = []
    def during_read(*a, **kw):
        monkeypatch.setattr(store, "_get", original)
        nested.append(store.resolve(*args))
        return original(*a, **kw)
    monkeypatch.setattr(store, "_get", during_read)
    assert store.resolve(*args) == nested[0]


def test_resume_preserves_guard_latch_and_consumed_quotes(watch, monkeypatch):
    store, clock = watch
    plan = example()
    plan["guards"][0]["to"] = "seek"
    pid = store.put("loop", plan)["plan_id"]
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(START, 9) for s in needs})
    assert store.scan()["events"]
    store.control(pid, 1, "pause")
    clock[0] += timedelta(seconds=10)
    store.control(pid, 1, "resume")
    assert not store.scan()["events"]
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 9) for s in needs})
    assert not store.scan()["events"]


@pytest.mark.parametrize("result", ["WAIT", "INVALIDATED", "INSUFFICIENT_DATA", "CONFIRMED"])
def test_only_confirmation_fetches_source_but_all_results_check_risk(watch, monkeypatch, result):
    store, clock = watch
    e = review(watch)
    clock[0] += timedelta(seconds=12)
    requests = []
    def fetch(needs):
        requests.append(needs)
        return {s: quote(clock[0], 9) for s in needs}
    monkeypatch.setattr(store.market, "fetch", fetch)
    response = store.resolve(e["event_id"], 1, result, "合成证据")
    alert, = response["events"]
    audit = response["resolution"]
    assert audit["submitted_result"] == result and audit["effective_result"] is None
    assert audit["reason"] == "guard_preempted" and audit["next_state"] == "done"
    assert audit["guards"] == [{"index": 0, "matched": True, "evidence": alert["evidence"]}]
    assert alert["reason"] == "risk"
    fields = {"quote.price"}
    if result == "CONFIRMED":
        fields.update({"bar.close", "bar.vwap", "minute.volume_5m_vs_prior"})
    assert requests == [{e["symbol"]: fields}]
    if result != "CONFIRMED":
        assert not store.plans(e["plan_id"])["plans"][0]["missing"]


def test_quiet_scan_decodes_each_snapshot_once_without_per_plan_reads(watch, monkeypatch):
    from unittest.mock import Mock
    store, clock = watch
    for i in range(100):
        store.put(str(i), example())
    monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 12) for s in needs})
    reads = Mock(wraps=store._get)
    codec = Mock(wraps=json)
    monkeypatch.setattr(store, "_get", reads)
    monkeypatch.setattr(store, "json", codec)
    summary = store.scan()
    assert summary["scanned"] == 100 and not summary["events"]
    assert (codec.loads.call_count, reads.call_count) == (200, 0)


def test_stale_expiry_cannot_close_replacement_event(watch, monkeypatch):
    store, clock = watch
    plan = dict(example(), valid_until=(START + timedelta(seconds=10)).isoformat())
    pid = store.put("old", plan)["plan_id"]
    fetch = store.market.fetch
    def replace(needs):
        monkeypatch.setattr(store.market, "fetch", fetch)
        store.put("new", dict(example(), initial="review"), pid, 1)
        clock[0] += timedelta(seconds=12)
        assert store.scan()["events"][0]["revision"] == 2
        return fetch(needs)
    monkeypatch.setattr(store.market, "fetch", replace)
    assert not store.scan()["events"]
    event, = store.events()["events"]
    assert event["active"] and event["revision"] == 2
    assert store.plans(pid)["plans"][0]["pending"] == event["event_id"]


def test_replacement_can_start_while_another_symbol_is_being_fetched(watch, monkeypatch):
    store, clock = watch
    store.put("current", example())
    plan = dict(example(), symbol="600002.SH")
    future = dict(plan, valid_from=(START + timedelta(hours=1)).isoformat())
    pid = store.put("future", future)["plan_id"]
    requests = []
    def fetch(needs):
        requests.append(list(needs))
        if len(requests) == 1:
            store.put("immediate", plan, pid, 1)
        return {s: quote(clock[0], 9 if s == plan["symbol"] else 12) for s in needs}
    monkeypatch.setattr(store.market, "fetch", fetch)
    result = store.scan()
    assert requests == [["600001.SH"], ["600002.SH"]]
    assert result["scanned"] == 2 and not result["conflicts"]
    stats = store.plans()["scan_stats"]
    assert (stats["rounds"], stats["plan_checks"]) == (1, 2)
    event, = result["events"]
    assert (event["plan_id"], event["revision"], event["reason"]) == (pid, 2, "risk")
