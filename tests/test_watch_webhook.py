"""No outbound network. Synthetic per-workspace destination and signing secret."""

import base64
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock

import pytest

from stock_copilot.auth import Credentials, KeyStore, local_workspace, save_private_json, workspace
from test_watch_engine import START
from test_watch_store import watch, review

KEY = b"test-only-synthetic-key-for-signature"
CONFIG = {"url": "https://example.org/alerts", "secret": "whsec_" + base64.b64encode(KEY).decode()}


def configure(**kwargs):
    save_private_json(workspace().root / "watch-webhook.json", {**CONFIG, **kwargs})


@pytest.fixture
def hooks(monkeypatch):
    from stock_copilot.watch import webhook
    monkeypatch.setattr(webhook, "schedule", lambda: None)
    send = Mock(return_value=204)
    monkeypatch.setattr(webhook, "post", send)
    return webhook, send


def test_restart_retry_signed_envelope_and_no_duplicates(watch, hooks):
    store, clock = watch
    hook, send = hooks
    configure()
    event = review(watch)
    send.side_effect = [TimeoutError, 204]
    hook.drain()
    assert send.call_count == 1
    _, body, headers = send.call_args.args
    assert json.loads(body) == event
    assert headers["webhook-id"] == event["event_id"]
    prefix = f'{event["event_id"]}.{headers["webhook-timestamp"]}.'.encode()
    signature = base64.b64encode(hmac.new(KEY, prefix + body, hashlib.sha256).digest()).decode()
    assert headers["webhook-signature"] == f"v1,{signature}"
    assert store.plans()["plans"][0]["delivery_error"]
    hook.drain()
    assert send.call_count == 1
    clock[0] += timedelta(seconds=30)
    hook.drain()
    hook.drain()
    assert send.call_count == 2
    assert send.call_args.args[1] == body
    assert not store.plans()["plans"][0]["delivery_error"]
    assert CONFIG["secret"] not in json.dumps(store.events())


@pytest.mark.parametrize("change", ["cancel", "expire", "redirect", "no_config", "removed", "permissions"])
def test_no_late_or_rerouted_delivery(change, watch, hooks):
    store, clock = watch
    hook, send = hooks
    if change != "no_config":
        configure()
    e = review(watch)
    if change == "cancel":
        store.control(e["plan_id"], 1, "cancel")
    elif change == "expire":
        clock[0] += timedelta(minutes=2)
    elif change == "redirect":
        configure(url="https://example.org/other")
    elif change == "no_config":
        configure()
    elif change == "removed":
        (workspace().root / "watch-webhook.json").unlink()
    elif change == "permissions":
        (workspace().root / "watch-webhook.json").chmod(0o644)
    hook.drain()
    assert not send.called


def test_server_revocation_and_rotation_prevent_retries(watch, hooks):
    from stock_copilot.auth import bind_workspace
    hook, send = hooks
    keys = KeyStore()
    who = keys.issue()
    ws = keys.authenticate(who["api_key"])
    with bind_workspace(lambda: ws):
        configure()
        review(watch)
        keys.revoke(ws.user_id)
        hook.drain()
        rotated = keys.issue(rotate=ws.user_id)
    with local_workspace(Credentials(rotated["api_key"])):
        hook.drain()
    assert not send.called


def test_blocking_http_does_not_block_risk_scan(watch, monkeypatch):
    from stock_copilot.watch import webhook
    from test_watch_engine import quote
    store, clock = watch
    configure()
    started, release, finished = Event(), Event(), Event()
    def post(*args, **kwargs):
        started.set()
        release.wait(5)
        finished.set()
        return 204
    monkeypatch.setattr(webhook, "post", post)
    with ThreadPoolExecutor(max_workers=4) as pool:
        monkeypatch.setattr(webhook, "_POOL", pool)
        try:
            review(watch)
            assert started.wait(2)
            monkeypatch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 9) for s in needs})
            clock[0] += timedelta(seconds=12)
            alert, = store.scan()["events"]
            assert alert["reason"] == "risk" and not finished.is_set()
        finally:
            release.set()
    assert finished.is_set()


def test_rotated_worker_cannot_claim_new_generation(watch, hooks):
    from stock_copilot.auth import bind_workspace
    from test_watch_engine import quote
    store, clock = watch
    hook, send = hooks
    keys = KeyStore()
    old = keys.issue()
    ws = keys.authenticate(old["api_key"])
    rotated = []

    def rotate(*args, **kwargs):
        new = keys.issue(rotate=ws.user_id)
        rotated.append(new)
        with local_workspace(Credentials(new["api_key"])):
            clock[0] += timedelta(seconds=5)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(store.market, "fetch", lambda needs: {s: quote(clock[0], 9) for s in needs})
                assert store.scan()["events"][0]["reason"] == "risk"
        return 204

    with bind_workspace(lambda: ws):
        configure()
        review(watch)
        send.side_effect = rotate
        hook.drain()
        assert send.call_count == 1
    with local_workspace(Credentials(rotated[0]["api_key"])):
        send.side_effect = None
        hook.drain()
        assert send.call_count == 2
        assert json.loads(send.call_args.args[1])["reason"] == "risk"


def test_expired_delivery_no_longer_claims_retry(watch, hooks):
    store, clock = watch
    hook, send = hooks
    configure()
    event = review(watch)
    store.resolve(event["event_id"], 1, "CONFIRMED", "ok")
    send.return_value = 503
    hook.drain()
    assert "重试" in store.plans()["plans"][0]["delivery_error"]
    clock[0] += timedelta(minutes=3)
    hook.drain()
    assert "重试" not in (store.plans()["plans"][0]["delivery_error"] or "")
    with store._db() as db:
        assert not db.execute("SELECT 1 FROM watch_deliveries WHERE due IS NOT NULL").fetchone()


def test_concurrent_claim_in_one_workspace_and_independent_second_workspace(watch, hooks):
    from stock_copilot.auth import bind_workspace
    store, clock = watch
    hook, send = hooks
    keys = KeyStore()
    users = [keys.authenticate(keys.issue()["api_key"]) for _ in range(2)]
    deliveries = {}
    for i, ws in enumerate(users):
        with bind_workspace(lambda: ws):
            url = f"https://example.org/alerts/{i}"
            configure(url=url)
            clock[0] = START
            deliveries[url] = review(watch)["event_id"]
    def drain(ws):
        with bind_workspace(lambda: ws):
            hook.drain()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(drain, users * 4))
    assert send.call_count == 2
    assert {c.args[0]: c.args[2]["webhook-id"] for c in send.call_args_list} == deliveries
