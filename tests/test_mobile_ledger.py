"""Simulated Weixin, native MCP OAuth, two separate ASGI apps, no outside traffic."""

import asyncio
import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import AuthError
from stock_copilot.ledger_db import LedgerDatabase
from stock_copilot.openclaw import mobile_ledger as mobile
from stock_copilot.openclaw import relay
from stock_copilot.openclaw.admission import digest
from stock_copilot.openclaw.investor import InvestorSettings, create_investor_app
from stock_copilot.openclaw.ledger import sample_batch
from test_openclaw import ORIGIN, investor_dm, investor_settings, login, rpc


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    site = "https://consent.example.org"
    secret = "s" * 43
    public = dict(origin=site, client_id="test-client")
    settings = InvestorSettings(**investor_settings().model_dump(exclude={"mobile"}),
                                mobile={**public, "secret": secret})
    service = relay.create_relay(relay.RelayConfig(**public, installations=[digest(secret)]))
    case = SimpleNamespace(calls=[], exchanged=[], batch=sample_batch(), fault="",
                           users=tmp_path / "data" / "openclaw-investor" / "users")

    def outbound(req):
        assert req.method == "POST" and str(req.url) == site + req.url.path
        assert req.headers["authorization"] == "Bearer " + secret
        assert b"verifier" not in req.content and b"alice" not in req.content
        case.calls.append(req.url.path)
        if case.fault == "offline":
            raise httpx2.ConnectError("private upstream error")
        res = browser.post(req.url.path, content=req.content, headers=dict(req.headers))
        if case.fault == "state" and req.url.path == "/collect":
            return httpx2.Response(200, json={**res.json(), "state":"foreign"})
        return httpx2.Response(res.status_code, content=res.content)

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return httpx2.AsyncClient(transport=httpx2.MockTransport(outbound), **kwargs)

    def exchange(client_id, **params):
        case.exchanged.append(client_id)
        assert client_id == public["client_id"] and params["grant_type"] == "authorization_code"
        assert params["redirect_uri"] == site + relay.CALLBACK and params["code"] == "broker-code"
        challenge = hashlib.sha256(params["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(challenge).decode().rstrip("=") == case.challenge
        return dict(access_token="private-token", refresh_token="refresh", expires_at=time.time()+600,
                    client_id=client_id)

    async def fetch(token):
        assert token == "private-token"
        if case.fault == "slow":
            case.running.set()
            try:
                await asyncio.sleep(10)
            finally:
                case.stopped.set()
        if case.fault == "query":
            raise ValueError("private upstream error")
        return case.batch

    monkeypatch.setattr(mobile, "httpx2", SimpleNamespace(AsyncClient=client, HTTPError=httpx2.HTTPError))
    monkeypatch.setattr(mobile.oauth, "_exchange", exchange)
    monkeypatch.setattr(mobile.tzzb_adapter, "_fetch", fetch)

    def dm(text, **extra):
        return investor_dm(c, "alice", text, token=case.token, **extra)

    def phone():
        message = dm("授权账本")
        assert "5 分钟" in message and secret not in message
        url = message.splitlines()[-1]
        assert url.startswith(site + "/open?ticket=") and "state" not in url
        jump = browser.post(url, headers={"Origin":site})
        params = parse_qs(urlsplit(jump.headers["location"]).query)
        case.challenge = params["code_challenge"][0]
        res = browser.get(relay.CALLBACK, params={"state":params["state"][0], "code":"broker-code"})
        return re.search(r"核对授权 [0-9]{8}", browser.get(res.headers["location"]).text)[0]

    def progress():
        for _ in range(100):
            result = dm("初始化进度")
            if result != mobile.CHECKING:
                return result
            time.sleep(0.01)
        pytest.fail("verification timed out")

    with TestClient(service, base_url=site, follow_redirects=False) as browser, \
            TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        case.dm, case.phone, case.progress, case.client = dm, phone, progress, c
        case.token = login(c, send=investor_dm)[1]["access_token"]
        assert "投资接入" in dm("授权账本")
        assert "尚未授权" in rpc(c, "alice", case.token).json()["result"]["structuredContent"]["text"]
        assert not case.calls and not case.users.exists()
        yield case


def test_first_ledger_requires_explicit_review(pilot):
    p = pilot
    batch = p.batch
    a, b = batch.accounts
    a.account.account_key = "common:123456789"
    a.account.broker_tag = "private-broker"
    a.last_broker_sync_at = "2020-01-01 15:03:10"
    b.positions.clear()
    b.total_market_value = 0
    assert "投资接入" in investor_dm(p.client, "alice", "授权账本", token="wrong")
    assert not investor_dm(p.client, "bob", "授权账本", token=p.token)
    phrase = p.phone()
    wrong = "核对授权 00000000" if not phrase.endswith("00000000") else "核对授权 00000001"
    assert "核验" in p.dm(wrong)
    assert "不匹配" in p.progress() and not p.exchanged
    assert "核验" in p.dm(phrase, event="unique")
    assert "已处理" in p.dm(phrase, event="unique")
    page = p.progress()
    assert "2 个账户" in page and "尾号 6789" in page and "滞后" in page and "0 项持仓" in page
    assert all(s not in page for s in ("123456789", "510001", "private", "broker-code", "模拟宽基"))
    assert not p.users.exists() and len(p.exchanged) == 1
    assert "无效" in p.dm("确认账本 bad")
    action = re.search(r"确认账本 [0-9a-f]{12}", page)[0]
    assert action not in rpc(p.client, "alice", p.token).text
    assert not p.users.exists()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(p.dm, [action, action]))
    assert sum("已核验并保存" in text for text in results) == 1
    root, = p.users.iterdir()
    token_file = root / "tzzb.json"
    assert token_file.stat().st_mode & 0o077 == 0
    assert json.loads(token_file.read_bytes())["access_token"] == "private-token"
    db = LedgerDatabase(root / "portfolio_ledger.db")
    assert db.get_summary_counts(batch.snapshot_date)["account_snapshots"] == 2
    assert "已保存首批" in p.dm("授权账本")
    assert p.calls == ["/start", "/collect", "/collect"]
    assert not (root / "memory").exists()
    assert not (p.users.parents[1] / "personal").exists()


@pytest.mark.parametrize("failure", ["cancel", "unbind", "reconnect", "expired", "state", "query",
                                      "partial", "empty", "reject", "write", "existing"])
def test_failure_never_publishes(pilot, failure, monkeypatch):
    p = pilot
    phrase = p.phone()
    if failure == "cancel":
        assert "已取消" in p.dm("取消账本")
        assert p.calls == ["/start", "/cancel"]
    elif failure == "unbind":
        action = p.dm("解绑").split()[-1]
        assert "已撤销" in p.dm("确认解绑 " + action)
    elif failure == "reconnect":
        p.token = login(p.client, send=investor_dm)[1]["access_token"]
        assert rpc(p.client, "alice", p.token).status_code == 200
    elif failure == "expired":
        deadline = time.monotonic()+301
        monkeypatch.setattr(mobile, "time", SimpleNamespace(monotonic=lambda:deadline))
    elif failure == "partial":
        p.batch.accounts[0].total_market_value += 200
    elif failure == "empty":
        p.batch.accounts.clear()
    else:
        p.fault = failure
    p.dm(phrase)
    result = p.progress()
    assert "private" not in result
    if failure in {"cancel", "unbind", "reconnect", "expired", "state"}:
        assert not p.exchanged
    if failure in {"reject", "write", "existing"}:
        confirm = re.search(r"确认账本 [0-9a-f]{12}", result)[0]
        if failure == "reject":
            assert "已丢弃" in p.dm(confirm.replace("确认账本", "账户不符"))
        elif failure == "existing":
            db = p.users.parent / "auth.sqlite3"
            with sqlite3.connect(db) as conn:
                uid = conn.execute("SELECT uid FROM applications").fetchone()[0]
            root = p.users / uid
            root.mkdir(parents=True)
            (root / "tzzb.json").write_text("original")
            assert "已停止" in p.dm(confirm)
            assert (root / "tzzb.json").read_text() == "original" and not (root / "portfolio_ledger.db").exists()
            return
        else:
            def fail(*args):
                raise OSError("private disk error")
            monkeypatch.setattr(LedgerDatabase, "save_batch", fail)
            assert "未完成" in p.dm(confirm)
        assert "已核验并保存" not in p.dm(confirm)
    else:
        assert "确认账本" not in result
    assert not p.users.exists() or not list(p.users.iterdir())


def test_outage_never_redirects_to_host(pilot):
    pilot.fault = "offline"
    assert "暂时无法" in pilot.dm("授权账本")
    assert not pilot.users.exists() and not pilot.exchanged


def test_cancel_in_flight_does_not_republish(pilot):
    p = pilot
    p.fault = "slow"
    p.running, p.stopped = threading.Event(), threading.Event()
    assert "核验" in p.dm(p.phone())
    assert p.running.wait(2)
    assert "已取消" in p.dm("取消账本")
    assert p.stopped.wait(2)
    assert "尚未授权" in p.progress()
    assert not p.users.exists()


def test_mobile_secret_requires_private_config(tmp_path):
    info = investor_settings().model_dump()
    info["mobile"] = dict(origin="https://consent.example.org", client_id="mock", secret="a"*43)
    path = tmp_path / "server.json"
    path.write_text(json.dumps(info))
    path.chmod(0o644)
    with pytest.raises(AuthError):
        InvestorSettings.load(path)
    path.chmod(0o600)
    assert InvestorSettings.load(path).mobile.secret == "a"*43
    with pytest.raises(ValueError):
        InvestorSettings(**{**info, "bridge_sha256":digest("a"*43)})


@pytest.mark.parametrize("expired", ["session", "broker"])
def test_expiry_during_staging_blocks_publication(pilot, monkeypatch, expired):
    pilot.dm(pilot.phone())
    confirm = re.search(r"确认账本 [0-9a-f]{12}", pilot.progress())[0]
    save = LedgerDatabase.save_batch

    def expire_after_save(*args):
        report = save(*args)
        if expired == "session":
            monkeypatch.setattr(mobile.MobileLedger, "session", lambda *args: None)
        else:
            monkeypatch.setattr(mobile, "time", SimpleNamespace(
                monotonic=time.monotonic, time=lambda:time.time()+700))
        return report

    monkeypatch.setattr(LedgerDatabase, "save_batch", expire_after_save)
    assert "未完成" in pilot.dm(confirm)
    assert not list(pilot.users.iterdir())
