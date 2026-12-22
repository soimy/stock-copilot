"""Simulated Weixin, native MCP OAuth, isolated relay, no outside traffic."""

import asyncio
import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx2
import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import AuthError, Workspace
from stock_copilot.ledger_db import LedgerDatabase
from stock_copilot.openclaw import mobile_ledger as mobile
from stock_copilot.openclaw import relay
from stock_copilot.openclaw.admission import digest
from stock_copilot.openclaw.investor import InvestorSettings, create_investor_app
from stock_copilot.openclaw.ledger import sample_batch
from test_openclaw import ORIGIN, investor_dm, investor_settings, key, login, rpc


@pytest.fixture
def pilot(tmp_path, monkeypatch, request):
    cloudflare = os.environ.get("STOCK_TEST_CLOUDFLARE") == "1"
    if cloudflare:
        from cloudflare_relay import SITE, cloudflare_client
        site = SITE
    else:
        site = "https://consent.example.org"
    secret = "s" * 43
    options = getattr(request, "param", {})
    verify = options == "verify"
    public = dict(origin=site, client_id="test-client", verify_only=verify)
    settings = InvestorSettings(**{**investor_settings().model_dump(),
        **({} if verify else options), "mobile": {**public, "secret": secret}})
    if cloudflare:
        relay_client = cloudflare_client("--verify") if verify else cloudflare_client()
    else:
        service = relay.create_relay(relay.RelayConfig(**public, installations=[digest(secret)]))
        relay_client = TestClient(service, base_url=site, follow_redirects=False)
    case = SimpleNamespace(settings=settings, challenges={}, calls=[], exchanged=[], batch=sample_batch(), fault="",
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
        assert params["redirect_uri"] == site + relay.CALLBACK and params["code"] in case.challenges
        challenge = hashlib.sha256(params["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(challenge).decode().rstrip("=") == case.challenges[params["code"]]
        token = "private-token" if params["code"] == "broker-code" else "other-token"
        return dict(access_token=token, refresh_token="refresh", expires_at=time.time()+600,
                    client_id=client_id)

    async def fetch(token):
        if token == "other-token":
            batch = sample_batch()
            batch.accounts.pop()
            return batch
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

    def phone(send=dm, code="broker-code"):
        message = send("授权账本")
        assert "5 分钟" in message and secret not in message
        assert "整条指令" in message and "短信验证码" in message and message.count("https://") == 1
        url = message.splitlines()[-1]
        assert url.startswith(site + "/open?ticket=") and "state" not in url
        if verify:
            assert "不查询或保存账本" in message and "真实登录" in browser.get(url).text
        jump = browser.post(url, headers={"Origin":site})
        params = parse_qs(urlsplit(jump.headers["location"]).query)
        case.challenges[code] = params["code_challenge"][0]
        res = browser.get(relay.CALLBACK, params={"state":params["state"][0], "code":code})
        page = browser.get(res.headers["location"]).text
        if verify:
            assert "不查询或保存账本" in page and "复制整条指令" in page
        return re.search(r"核对授权 [0-9]{8}", page)[0]

    def progress(send=dm):
        for _ in range(100):
            result = send("初始化进度")
            if result.removeprefix("【独立测试账本】") != mobile.CHECKING and not result.startswith("正在验证授权"):
                return result
            time.sleep(0.01)
        pytest.fail("verification timed out")

    with relay_client as browser, \
            TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        case.dm, case.phone, case.progress, case.client = dm, phone, progress, c
        case.token = login(c, send=investor_dm)[1]["access_token"]
        assert "投资接入" in dm("授权账本")
        hint = "仅验证授权" if verify else "尚未授权"
        assert hint in rpc(c, "alice", case.token).json()["result"]["structuredContent"]["text"]
        assert not case.calls and not case.users.exists()
        yield case


@pytest.mark.parametrize("pilot", ["verify"], indirect=True)
@pytest.mark.parametrize("fields,expected", [
    ({"scope": "tools.read"}, "已确认只读权限"), ({}, "未返回权限字段"),
    ({"scope": "tools.read tools.write"}, "未通过"), ({"expires_in": 0}, "未通过"),
    ({"scope": ""}, "未通过"), ({"scope": None}, "未通过"),
])
def test_verify_only_never_reads_or_saves_ledger(pilot, monkeypatch, fields, expected):
    p = pilot
    with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
        uid = db.execute("SELECT uid FROM applications").fetchone()[0]
    root = p.users / uid
    root.mkdir(parents=True)
    old = {"tzzb.json": b"untouched", "portfolio_ledger.db": b"untouched"}
    for name, data in old.items():
        (root / name).write_bytes(data)

    def forbidden(*args):
        pytest.fail("verification must not run the ledger flow")

    def token(request):
        assert str(request.url) == mobile.oauth.ORIGIN + "/oauth2/token"
        assert request.method == "POST" and "authorization" not in request.headers
        params = {k:v[0] for k,v in parse_qs(request.content.decode()).items()}
        assert params.pop("resource") == mobile.oauth.MCP_URL
        client_id = params.pop("client_id")
        check_pkce(client_id, **params)
        return httpx2.Response(200, json={"access_token":"private", "refresh_token":"private", **fields})

    check_pkce = mobile.oauth._exchange
    client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: client(transport=httpx2.MockTransport(token), **kw))
    monkeypatch.setattr(mobile.oauth, "exchange_code", forbidden)
    monkeypatch.setattr(mobile.tzzb_adapter, "_fetch", forbidden)
    monkeypatch.setattr(mobile, "publish", forbidden)
    phrase = p.phone()
    assert "不保存账本" in p.dm("确认账本 0123456789ab")
    assert "投资接入" in investor_dm(p.client, "alice", phrase, token="wrong")
    assert not p.exchanged
    p.dm(phrase)
    result = p.progress()
    assert expected in result and "private" not in result and "确认账本" not in result
    assert "不保存账本" in p.dm("确认账本 0123456789ab")
    assert "验证已结束" in p.dm(phrase)
    assert p.exchanged == ["test-client"] and p.calls == ["/start", "/collect"]
    assert {f.name:f.read_bytes() for f in root.iterdir()} == old


@pytest.mark.parametrize("pilot", ["verify"], indirect=True)
def test_verification_cancel_and_wrong_state_never_exchange(pilot, monkeypatch):
    def forbidden(*args):
        pytest.fail("wrong state must not reach the broker")

    monkeypatch.setattr(mobile.oauth, "verify_code_scope", forbidden)
    phrase = pilot.phone()
    assert "已取消" in pilot.dm("取消账本")
    assert "未完成" in pilot.dm(phrase)
    pilot.fault = "state"
    assert "未通过" in pilot.dm(pilot.phone())
    assert not pilot.users.exists()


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
    assert "不匹配" in p.dm(wrong)
    assert "不匹配" in p.progress() and not p.exchanged
    immediate = p.dm(phrase, event="unique")
    assert "已处理" in p.dm(phrase, event="unique")
    page = p.progress()
    assert immediate == page == p.dm("账本进度")
    assert "只发一行" in page and "不确定" in page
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


def test_unfinished_and_invalid_authorization_give_distinct_next_steps(pilot):
    p = pilot
    assert "授权账本" in p.dm("核对授权 00000000")
    assert "https://" in p.dm("授权账本")
    assert "先在手机" in p.dm("核对授权 00000000")
    assert "已取消" in p.dm("取消账本")
    phrase = p.phone()
    wrong = "核对授权 00000000" if not phrase.endswith("00000000") else "核对授权 00000001"
    for _ in range(5):
        assert "不匹配" in p.dm(wrong)
    assert "已失效" in p.dm(phrase)
    assert "https://" in p.dm("授权账本")
    assert not p.exchanged and not p.users.exists()


def test_cancel_before_immediate_reply_does_not_release_accounts(pilot):
    p = pilot
    p.fault = "slow"
    p.running, p.stopped = threading.Event(), threading.Event()
    with ThreadPoolExecutor() as pool:
        reply = pool.submit(p.dm, p.phone())
        assert p.running.wait(1)
        assert "已取消" in p.dm("取消账本")
        assert "本次授权已结束" in reply.result(timeout=2)
    assert p.stopped.is_set() and not p.users.exists()


def test_cancel_in_flight_does_not_republish(pilot):
    p = pilot
    p.fault = "slow"
    p.running, p.stopped = threading.Event(), threading.Event()
    assert p.dm(p.phone()) == mobile.CHECKING
    assert p.dm("账本进度") == mobile.CHECKING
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


FRIEND = dict(account_sha256=digest("bob-bot"), sender_sha256=digest("bob"),
              bridge_sha256=digest(key("bob-wx")), transport_sha256=digest(key("bob-transport")))
INVITES = dict(invites_sha256=digest(key("invites")), friends=[FRIEND])


def test_investor_routes_must_be_independent():
    owner = investor_settings()
    assert InvestorSettings(**{**owner.model_dump(), **INVITES}).peers[0] == owner.peers[0]
    for bad in (dict(invites_sha256=None), dict(invites_sha256=owner.bridge_sha256),
                dict(friends=[FRIEND, FRIEND]),
                dict(friends=[{**FRIEND, "account_sha256": owner.account_sha256}]),
                dict(friends=[{**FRIEND, "sender_sha256": owner.sender_sha256}]),
                dict(friends=[{**FRIEND, "bridge_sha256": owner.transport_sha256}])):
        with pytest.raises(ValueError):
            InvestorSettings(**{**owner.model_dump(), **INVITES, **bad})


def admission(c, who, text):
    return c.post("/weixin", headers={"Authorization": "Bearer " + key("invites")}, json=dict(
        kind="direct", account="one-bot" if who == "alice" else "bob-bot", sender=who,
        event=str(uuid4()), timestamp=int(time.time()), text=text)).json()


def friend_dm(c, who, text, token=None, **extra):
    headers = {"Authorization": "Bearer " + key("bob-wx")}
    if token:
        headers["X-Stock-Access-SHA256"] = digest(token)
    res = c.post("/weixin", headers=headers, json=dict(
        kind="direct", account="bob-bot", sender=who, timestamp=int(time.time()),
        event=extra.get("event", str(uuid4())), text="投资接入" if text == "连接" else text))
    if who != "bob":
        assert res.status_code == 403
        return ""
    assert res.status_code == 200
    return res.json().get("text") or res.json()


def approve_friend(c):
    assert "未开通" in friend_dm(c, "bob", "投资接入")
    assert "已接入" in admission(c, "alice", "管理员接入")["text"]
    session = admission(c, "alice", "邀请")["start"]["session"]
    scan = dict(kind="bound", account="bob-bot", sender="bob", session=session)
    auth = {"Authorization": "Bearer " + key("invites")}
    assert c.post("/weixin", headers=auth, json=scan).json()["bound"]
    assert not c.post("/weixin", headers=auth, json=scan).json()["bound"]
    assert "本人连接" in admission(c, "bob", "申请")["text"]
    submitted = admission(c, "bob", "确认申请")["text"]
    ref, word = re.fullmatch(r"申请号 ([a-f0-9]{12}) 核对词 ([a-f0-9]{8})", submitted.splitlines()[-1]).groups()
    assert "未开通" in friend_dm(c, "bob", "投资接入")
    assert "不符" in admission(c, "alice", f"通过 {ref} wrong")["text"]
    assert "已通过" in admission(c, "alice", f"通过 {ref} {word}")["text"]
    result = admission(c, "bob", "进度")["text"]
    assert "已通过" in result and "投资接入" in result and "初始化进度" in result and "账本" not in result
    assert "投资接入" in friend_dm(c, "bob", "授权账本")
    _, grant = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941)
    return ref, grant["access_token"]


@pytest.mark.parametrize("pilot", [INVITES], indirect=True)
@pytest.mark.parametrize("end", ["save", "disable", "restart"])
def test_interleaved_approved_weixin_investors(pilot, end):
    p, c = pilot, pilot.client
    ref, token = approve_friend(c)
    assert rpc(c, "alice", token).status_code == rpc(c, "bob", p.token).status_code == 401
    assert rpc(c, "bob", token).status_code == 200
    assert "投资接入" in friend_dm(c, "bob", "授权账本", p.token)
    assert "投资接入" in investor_dm(c, "alice", "授权账本", token=token)

    def friend(text, **extra):
        return friend_dm(c, "bob", text, token, **extra)

    a, b = p.phone(), p.phone(friend, "friend-code")
    assert "不匹配" in p.dm(b, event="same")
    assert "不匹配" in friend(a, event="same")
    assert "不匹配" in p.progress() and "不匹配" in p.progress(friend)
    assert not p.exchanged and not p.users.exists()
    assert "1 个账户" in friend(b) and "2 个账户" in p.dm(a)
    first, second = p.progress(), p.progress(friend)
    assert "2 个账户" in first and "1 个账户" in second
    mine, other = (re.search(r"确认账本 [a-f0-9]{12}", page)[0] for page in (first, second))
    assert "无效" in friend(mine) and "无效" in p.dm(other) and not p.users.exists()
    if end == "disable":
        assert "已停用" in admission(c, "alice", "停用 " + ref)["text"]
        assert "未开通" in friend(other) and rpc(c, "bob", token).status_code == 401
        assert "已核验并保存" in p.dm(mine)
        assert len(list(p.users.iterdir())) == 1
    elif end == "save":
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(p.dm, mine), pool.submit(friend, other)]
            assert all("已核验并保存" in result.result() for result in results)
        with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
            rows = dict(db.execute("SELECT actor,uid FROM applications WHERE status='approved'"))
        assert len(set(rows.values())) == 2
        assert "账本" not in admission(c, "bob", "进度")["text"]
        notices = c.post("/weixin", headers={"Authorization": "Bearer " + key("invites")},
                         json={"kind": "poll"}).json()["notices"]
        assert len(notices) == 1 and "账本" not in notices[0]["body"]
        for actor, expected, count in [(p.settings.actor, "private-token", 2),
                                       (p.settings.friends[0].actor, "other-token", 1)]:
            root = p.users / rows[actor]
            assert json.loads((root / "tzzb.json").read_bytes())["access_token"] == expected
            saved = LedgerDatabase(root / "portfolio_ledger.db")
            assert saved.get_summary_counts(p.batch.snapshot_date)["account_snapshots"] == count
    with TestClient(create_investor_app(p.settings, 31940), base_url=ORIGIN) as fresh:
        assert rpc(fresh, "alice", p.token).status_code == 200
        assert rpc(fresh, "bob", token).status_code == (401 if end == "disable" else 200)
        if end == "restart":
            assert "无效" in friend_dm(fresh, "bob", other, token)
            assert "无效" in investor_dm(fresh, "alice", mine, token=p.token)
            assert not p.users.exists()


def test_existing_owner_survives_invitation_rollout_and_invalid_admin(pilot):
    p = pilot
    p.dm(p.phone())
    action = re.search(r"确认账本 [0-9a-f]{12}", p.progress())[0]
    assert "已核验并保存" in p.dm(action)
    before = {f: f.read_bytes() for f in p.users.glob("*/*") if f.is_file()}
    assert len(before) >= 2
    settings = InvestorSettings(**{**p.settings.model_dump(), **INVITES})
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        assert "已保存首批" in investor_dm(c, "alice", "初始化进度", token=p.token)
        ref, token = approve_friend(c)
        assert rpc(c, "bob", token).status_code == 200
        link = friend_dm(c, "bob", "授权账本", token)
        assert "/open?ticket=" in link
        assert "已停用" in admission(c, "alice", "停用 " + ref)["text"]
        assert p.calls[-1] == "/cancel"
    with pytest.raises(AuthError):
        create_investor_app(settings.model_copy(update={"sender_sha256": digest("other")}), 31940)
    with TestClient(create_investor_app(p.settings, 31940), base_url=ORIGIN) as c:
        assert rpc(c, "alice", p.token).status_code == 200
        assert rpc(c, "bob", token).status_code == 401
        assert not admission(c, "alice", "管理员接入")
        assert {f: f.read_bytes() for f in p.users.glob("*/*") if f.is_file()} == before


def test_publish_closes_staging_connections_before_rename(tmp_path, monkeypatch):
    ws = Workspace(tmp_path / "users" / "alice", "alice")
    batch = sample_batch()
    report = {"last_broker_sync_at": {s.account.account_key: s.last_broker_sync_at for s in batch.accounts}}
    flow = mobile.Pending(ws, "family", time.monotonic() + 60, record={"expires_at": None},
                          batch=batch, report=report)
    connect, held = sqlite3.connect, []

    def hold(path):
        held.append(connect(path))  # Keep the connections alive independently of garbage collection.
        return held[-1]

    def before_rename():
        assert held and not ws.root.exists()
        for conn in held:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                conn.execute("SELECT 1")
        return True

    monkeypatch.setattr(sqlite3, "connect", hold)
    mobile.publish(flow, before_rename)
    with closing(connect(ws.db_path.as_uri() + "?immutable=1", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM daily_account_snapshots").fetchone() == (len(batch.accounts),)


@pytest.mark.parametrize("pilot", [{"trial_workspace": True}], indirect=True)
def test_owner_trial_preserves_identity_and_daily_data(pilot):
    p = pilot
    with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
        uid = db.execute("SELECT uid FROM applications WHERE status='approved'").fetchone()[0]
    daily = p.users / uid
    daily.mkdir(parents=True)
    original = {"tzzb.json": b"daily", "portfolio_ledger.db": b"original"}
    for name, value in original.items():
        (daily / name).write_bytes(value)
    trial = p.users.parent / "trial-users" / uid
    badge = "【独立测试账本】"
    status = rpc(p.client, "alice", p.token).json()["result"]["structuredContent"]["text"]
    assert status.startswith(badge) and "尚未授权" in status
    assert "投资接入" in investor_dm(p.client, "alice", "授权账本", token="wrong")
    assert not p.calls
    phrase = p.phone()
    p.dm(phrase)
    summary = p.progress()
    assert summary.startswith(badge) and not trial.exists()
    action = re.search(r"确认账本 [0-9a-f]{12}", summary)[0]
    assert "无效" in p.dm("确认账本 bad") and not trial.exists()
    assert p.dm(action).startswith(badge + "已核验并保存")
    assert json.loads((trial / "tzzb.json").read_text())["access_token"] == "private-token"
    assert LedgerDatabase(trial / "portfolio_ledger.db").sync_status()["status"] == "complete"
    assert {f.name:f.read_bytes() for f in daily.iterdir()} == original
    assert "已保存首批" in p.dm("授权账本")
    for enabled in (True, False):
        settings = InvestorSettings(**{**p.settings.model_dump(), "trial_workspace":enabled})
        with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
            text = investor_dm(c, "alice", "账本进度", token=p.token)
            assert ("已保存首批" in text) and text.startswith(badge) == enabled
            assert rpc(c, "alice", p.token).status_code == 200
    assert p.calls == ["/start", "/collect"]
    assert {f.name:f.read_bytes() for f in daily.iterdir()} == original


@pytest.mark.parametrize("pilot", [{"trial_workspace": True}], indirect=True)
def test_trial_never_follows_a_link_to_daily_users(pilot):
    p = pilot
    p.users.mkdir()
    (p.users.parent / "trial-users").symlink_to(p.users, target_is_directory=True)
    assert rpc(p.client, "alice", p.token).status_code == 401
    assert "投资接入" in p.dm("授权账本")
    assert not p.calls and not list(p.users.iterdir())


def test_trial_requires_a_private_owner_only_mobile_service():
    settings = {**investor_settings().model_dump(), "trial_workspace":True}
    mobile_config = dict(origin="https://consent.example.org", client_id="test-client", secret="s"*43)
    for extra in [{}, {"mobile":mobile_config, **INVITES}, {"mobile":{**mobile_config, "verify_only":True}},
                  {"mobile":mobile_config, "trial_workspace":"true"}]:
        with pytest.raises(ValueError):
            InvestorSettings(**{**settings, **extra})


def test_drill_is_not_an_investor_config():
    info = investor_settings().model_dump()
    info["mobile"] = dict(origin="https://stock.nanoo.app", client_id="stock-copilot-drill-v1", secret="s"*43)
    with pytest.raises(ValueError, match="演练配置"):
        InvestorSettings(**info)


def test_drill_key_is_private(tmp_path, monkeypatch, capsys):
    import runpy
    import sys
    from cloudflare_relay import ROOT

    drill = runpy.run_path(str(ROOT / "drill.py"))
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".stock-nano-drill.key"
    assert drill["installation"](path, True) == drill["installation"](path, False)
    original = tmp_path / "investor.json"
    original.write_text("{}")
    monkeypatch.setattr(sys, "argv", ["drill.py", "weixin", "--investor-file", str(original)])
    drill["main"]()
    pilot = tmp_path / "investor.json.drill.json"
    assert json.loads(pilot.read_bytes()) == {"drillKey": path.read_text()}
    assert pilot.stat().st_mode & 0o777 == 0o600 and original.read_text() == "{}"
    with pytest.raises(SystemExit):
        drill["main"]()
    assert capsys.readouterr().out == ""
    with pytest.raises(FileExistsError):
        drill["installation"](path, True)
    path.chmod(0o644)
    with pytest.raises(ValueError):
        drill["installation"](path, False)


CONTACTS = dict(contacts=dict(enrollment_sha256=digest(key("enroll")), channels=[
    {k: FRIEND[k] for k in ("bridge_sha256", "transport_sha256")}]))


def enroll(c, sender="bob", account="bob-bot", secret="enroll", **headers):
    return c.post("/weixin/contact", headers={"Authorization": "Bearer " + key(secret), **headers},
                  json={"account": account, "sender": sender})


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_added_contact_needs_no_other_approval_but_still_needs_consent(pilot):
    c = pilot.client
    for bad in ("bob-wx", "wx", "invites", "bob-transport"):
        assert enroll(c, secret=bad).status_code == 401
    assert enroll(c, Origin="https://example.org").status_code == 401
    assert enroll(c, sender="alice").status_code == 403
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: enroll(c).json(), range(2)))
    assert replies == [{"bridge": FRIEND["bridge_sha256"]}] * 2
    assert enroll(c, account="wrong-bot").status_code == 403
    assert enroll(c, sender="another").status_code == 409
    assert "投资接入" in friend_dm(c, "bob", "授权账本", pilot.token)
    assert not pilot.calls and not pilot.users.exists()
    _, grant = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941)
    assert rpc(c, "alice", grant["access_token"]).status_code == 401
    with TestClient(create_investor_app(pilot.settings, 31940), base_url=ORIGIN) as fresh:
        assert enroll(fresh).json() == replies[0]
        assert rpc(fresh, "bob", grant["access_token"]).status_code == 200
        assert rpc(fresh, "alice", pilot.token).status_code == 200
    with sqlite3.connect(pilot.users.parent / "auth.sqlite3") as db:
        assert db.execute("SELECT count(DISTINCT uid) FROM applications").fetchone() == (2,)
        db.execute("UPDATE applications SET status='disabled' WHERE consent='weixin-contact-v1'")
    assert enroll(c).status_code == 403
    assert rpc(c, "bob", grant["access_token"]).status_code == 401


@pytest.mark.parametrize("pilot", [INVITES], indirect=True)
def test_contacts_cannot_replace_old_approval_routes(pilot):
    assert enroll(pilot.client).status_code == 404
    _, token = approve_friend(pilot.client)
    with pytest.raises(ValueError):
        InvestorSettings(**{**pilot.settings.model_dump(), **CONTACTS})
    changed = InvestorSettings(**{**pilot.settings.model_dump(), "friends": [], "invites_sha256": None, **CONTACTS})
    with pytest.raises(AuthError):
        create_investor_app(changed, 31940)
    assert rpc(pilot.client, "bob", token).status_code == 200


def guided(p, text):
    return p.client.post("/weixin", headers={"Authorization": "Bearer " + key("wx"),
        "X-Stock-Access-SHA256": digest(p.token), "X-Stock-Guided":"1"}, json=dict(
        kind="direct", account="one-bot", sender="alice", text=text,
        timestamp=int(time.time()), event=str(uuid4()))).json()


@pytest.mark.parametrize("decision", ["confirm", "cancel", "interrupt"])
def test_guided_delivery_keeps_actions_out_of_weixin(pilot, decision):
    p = pilot
    assert guided(p, "准备好了") == {"connected": True}
    assert not p.calls
    phrase = p.phone(lambda text: guided(p, text)["text"])
    if decision == "interrupt":
        p.fault = "slow"
        p.running, p.stopped = threading.Event(), threading.Event()
        with ThreadPoolExecutor() as pool:
            result = pool.submit(guided, p, phrase)
            assert p.running.wait(2)
            assert "已取消" in guided(p, "取消账本")["text"]
            assert "action" not in result.result(timeout=2)
        assert p.stopped.wait(2) and not p.users.exists()
        return
    reply = guided(p, phrase)
    assert reply["action"] not in reply["text"] and "账本进度" not in reply["text"]
    assert "「确认」" in reply["text"] and "「取消」" in reply["text"]
    assert not p.users.exists()
    assert "无效" in guided(p, "确认账本 bad")["text"]
    if decision == "confirm":
        assert "已核验并保存" in guided(p, "确认账本 " + reply["action"])["text"]
    else:
        assert "已取消" in guided(p, "取消账本")["text"]
        assert "无效" in guided(p, "确认账本 " + reply["action"])["text"]
        assert not p.users.exists()


@pytest.mark.parametrize("pilot", ["verify"], indirect=True)
def test_guided_verification_still_returns_phone_step(pilot, monkeypatch):
    monkeypatch.setattr(mobile.oauth, "verify_code_scope", lambda *args: True)
    def begin(text):
        reply = guided(pilot, text)
        assert reply["phone"] and "不查询或保存" in reply["text"]
        return reply["text"]

    reply = guided(pilot, pilot.phone(begin))
    assert "验证通过" in reply["text"] and "账本进度" not in reply["text"]
    assert "action" not in reply and not pilot.users.exists()


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_memory_opt_in_bound_to_grant_and_separate_from_first_ledger(pilot):
    p = pilot
    c = p.client

    def lookup(sender="alice", account="one-bot"):
        return c.post("/weixin/contact?lookup=memory", headers={"Authorization": "Bearer " + key("enroll")},
                      json={"sender": sender, "account": account}).json()

    root = p.users.parent / "memory-users"
    assert not lookup("other", "two-bot") and enroll(c).status_code == 200
    _, bob = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941)
    token = bob["access_token"]
    assert rpc(c, "bob", token).status_code == 200
    assert "投资接入" in friend_dm(c, "bob", "开启记忆", p.token)
    assert "未开启" in friend_dm(c, "bob", "我的记忆", token)
    consent = guided(p, "开启记忆")
    assert "自动提炼" in consent["text"] and consent["memoryAction"] not in consent["text"]
    assert "未开启" in p.dm("偏好 低风险") and not lookup() and not root.exists()
    confirm = "确认记忆 " + consent["memoryAction"]
    assert "失效" in friend_dm(c, "bob", confirm, token)
    assert "已开启" in p.dm(confirm) and "失效" in p.dm(confirm)
    epoch = lookup()["epoch"]
    assert not lookup("alice", "bob-bot") and not lookup("bob", "bob-bot")
    assert "已更新" in p.dm("偏好 低风险")
    assert "敏感" in p.dm("偏好 验证码12345678")
    assert "已关注" in p.dm("关注 510300")
    note = f"自动摘要 {epoch} 510300 定投\n留意回撤"
    assert "已记录" in p.dm(note, event="first")
    assert "已处理" in p.dm(note, event="first")
    view = p.dm("我的记忆")
    assert "低风险" in view and "510300.SH" in view and view.count("留意回撤") == 1
    assert "已取消关注" in p.dm("取消关注 510300")
    assert "未开启" in friend_dm(c, "bob", "我的记忆", token)
    assert not p.calls and not p.users.exists()
    phone = guided(p, p.phone(lambda text: guided(p, text)["text"]))
    assert "已核验并保存" in guided(p, "确认账本 " + phone["action"])["text"]
    assert "低风险" in p.dm("我的记忆")
    assert "已关闭" in p.dm("关闭记忆") and not lookup()
    assert "未开启" in p.dm(note)
    assert "已开启" in p.dm("确认记忆 " + guided(p, "开启记忆")["memoryAction"])
    assert "未记录" in p.dm(note) and lookup()["epoch"] != epoch
    assert "低风险" in p.dm("我的记忆")
    with sqlite3.connect(p.users.parent / "auth.sqlite3") as db:
        db.execute("DELETE FROM grants")
    assert not lookup() and "投资接入" in p.dm("我的记忆")


def onboard_portfolio(p):
    proof = p.phone(lambda text: guided(p, text)["text"])
    card = guided(p, proof)
    assert "交给模型" in card["text"] and "关闭账本分析" in card["text"]
    assert "已核验并保存" in guided(p, "确认账本 " + card["action"])["text"]


def guided_friend(c, token, text):
    return c.post("/weixin", headers={"Authorization": "Bearer " + key("bob-wx"),
        "X-Stock-Access-SHA256": digest(token), "X-Stock-Guided":"1"}, json=dict(
        kind="direct", account="bob-bot", sender="bob", text=text,
        timestamp=int(time.time()), event=str(uuid4()))).json()


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_independent_weixin_portfolios_no_memory_required(pilot):
    from stock_copilot.models import TradeItem

    p, c = pilot, pilot.client
    enroll(c)
    _, grant = login(c, "bob", friend_dm, bridge="bob-wx", gateway_port=31941)
    token = grant["access_token"]
    assert rpc(c, "bob", token).status_code == 200

    def friend(text):
        return guided_friend(c, token, text)

    def lookup(kind):
        return c.post("/weixin/contact?lookup="+kind, headers={"Authorization": "Bearer " + key("enroll")},
                      json={"sender": "bob", "account": "bob-bot"}).json()

    assert not lookup("portfolio")
    assert "首次接入" in friend("账本分析")["text"]
    phrase = p.phone(lambda text: friend(text)["text"], "friend-code")
    onboard_portfolio(p)
    assert "投资接入" in friend_dm(c, "bob", "账本分析", p.token)
    card = friend(phrase)
    assert "1 个账户" in card["text"] and not lookup("portfolio")
    assert "已核验并保存" in friend("确认账本 " + card["action"])["text"]
    assert lookup("portfolio") and not lookup("memory")
    p.batch.accounts[1].today_trades = [TradeItem(trade_id="private-trade", trade_date=p.batch.snapshot_date,
        direction="BUY", shares=100, price=2, amount=200, symbol="510888.SH", code="510888", name="private-name")]
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(guided, p, "盘后复盘"), pool.submit(friend, "账本分析")
        mine, other = a.result()["text"], b.result()["text"]
    assert "2 个账户" in mine and "1 个账户" in other
    assert other.count("总资产 400.00 元 · 可用资金 0.00 元") == 1 and "合计" not in other
    assert "510888.SH 买入" in mine and "510888" not in other
    assert "成本 2" in mine and "集中度提醒" in mine
    for secret in ("private", "lab:", "模拟账户", "other-token"):
        assert secret not in mine + other
    assert "持仓 1 项" not in p.dm("今日流水") and "买入" not in p.dm("我的持仓")
    p.batch.accounts[0].last_broker_sync_at = None
    assert "仅供历史参考" in p.dm("我的持仓")
    assert "已关闭" in friend("关闭账本分析")["text"] and not lookup("portfolio")
    assert "未开启" in friend("账本分析")["text"]
    prompt = friend("开启账本分析")
    assert "交给模型" in prompt["text"] and prompt["analysisAction"] not in prompt["text"]
    assert "已开启" in friend("确认分析 "+prompt["analysisAction"])["text"]
    assert lookup("portfolio") and not lookup("memory")
    assert not (p.users.parent / "memory-users").exists()


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_weixin_balances_use_reported_funds_and_keep_partial_totals_unknown(pilot):
    p = pilot
    first, second = p.batch.accounts
    first.total_asset = Decimal("1510.26")
    first.cash_balance = Decimal("110.25")
    second.total_asset = Decimal("200.01")
    assert "总资产" not in guided(p, "我的持仓")["text"]
    onboard_portfolio(p)
    for command in ("我的持仓", "同步账本", "盘后复盘", "账本分析"):
        text = guided(p, command)["text"]
        assert "合计 · 总资产 1,710.27 元 · 可用资金 110.25 元" in text
        assert "总资产 1,510.26 元 · 可用资金 110.25 元" in text
        assert "总资产 200.01 元 · 可用资金 0.00 元" in text
    trades = guided(p, "今日流水")["text"]
    assert "总资产" not in trades and "可用资金" not in trades
    second.cash_balance = None
    text = guided(p, "我的持仓")["text"]
    assert "合计 · 总资产 1,710.27 元 · 可用资金 未知" in text
    assert "总资产 200.01 元 · 可用资金 未知" in text
    second.total_asset = None
    second.cash_balance = Decimal("0")
    assert "合计 · 总资产 未知 · 可用资金 110.25 元" in guided(p, "账本分析")["text"]
    p.fault = "query"
    assert "110.25" not in guided(p, "我的持仓")["text"]


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_account_change_requires_specific_dm_confirmation(pilot):
    p = pilot
    p.batch.accounts[1].account.account_key = "common:123456789012"
    onboard_portfolio(p)
    db = LedgerDatabase(next(p.users.iterdir()) / "portfolio_ledger.db")
    p.batch.accounts.pop()
    assert "核对" in p.dm("账本分析")
    assert db.get_summary_counts(p.batch.snapshot_date)["account_snapshots"] == 2
    change = guided(p, "同步账本")
    assert "尾号 9012" in change["text"] and "12345678" not in change["text"]
    action = change["changeAction"]
    assert action not in change["text"] and "已取消" in p.dm("取消变更")
    assert "失效" in p.dm("确认变更 "+action)
    assert db.get_summary_counts(p.batch.snapshot_date)["account_snapshots"] == 2
    change = guided(p, "同步账本")
    assert "1 个账户" in p.dm("确认变更 "+change["changeAction"])
    assert db.get_summary_counts(p.batch.snapshot_date)["account_snapshots"] == 1
    assert "失效" in p.dm("确认变更 "+change["changeAction"])


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_portfolio_revoked_during_fetch_never_releases_or_saves(pilot, monkeypatch):
    p = pilot
    onboard_portfolio(p)
    db = LedgerDatabase(next(p.users.iterdir()) / "portfolio_ledger.db")
    p.fault = "query"
    assert "保留原快照" in p.dm("我的持仓")
    assert db.sync_status()["stale"]
    running, release = threading.Event(), threading.Event()

    def delayed():
        running.set()
        assert release.wait(3)
        return sample_batch()

    monkeypatch.setattr(mobile.tzzb_adapter, "_authorized_fetch", delayed)
    with ThreadPoolExecutor() as pool:
        result = pool.submit(p.dm, "账本分析")
        assert running.wait(2)
        assert "已关闭" in p.dm("关闭账本分析")
        release.set()
        assert "失效" in result.result()
    assert db.sync_status()["stale"]
    assert "未开启" in p.dm("账本分析")


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_preexisting_ledger_needs_new_consent_and_disabled_deployment_stays_closed(pilot):
    p = pilot
    p.dm(p.phone())
    command = re.search(r"确认账本 [a-f0-9]{12}", p.progress())[0]
    assert "已核验并保存" in p.dm(command)
    assert "未开启" in p.dm("我的持仓")
    consent = guided(p, "开启账本分析")
    assert "已取消" in p.dm("取消变更")
    assert "失效" in p.dm("确认分析 " + consent["analysisAction"])
    assert "未开启" in p.dm("账本分析")
    assert "已开启" in p.dm("确认分析 " + guided(p, "开启账本分析")["analysisAction"])
    assert "2 个账户" in p.dm("我的持仓")
    settings = p.settings.model_copy(update={"mobile":None})
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        assert "2 个账户" not in investor_dm(c, "alice", "账本分析", token=p.token)
        assert c.post("/weixin/contact?lookup=portfolio", headers={"Authorization":"Bearer "+key("enroll")},
                      json={"sender":"alice","account":"one-bot"}).status_code == 400


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_owner_portfolio_without_mobile_rejects_even_previously_authorized_friend(pilot):
    p = pilot
    p.dm(p.phone())
    assert "已核验并保存" in p.dm(re.search(r"确认账本 [a-f0-9]{12}", p.progress())[0])
    enroll(p.client)
    _, grant = login(p.client, "bob", friend_dm, bridge="bob-wx", gateway_port=31941)
    token = grant["access_token"]
    assert rpc(p.client, "bob", token).status_code == 200
    c = p.client

    def bob(text):
        return guided_friend(c, token, text)

    card = bob(p.phone(lambda text: bob(text)["text"], "friend-code"))
    assert "已核验并保存" in bob("确认账本 " + card["action"])["text"]
    assert "1 个账户" in bob("账本分析")["text"]
    p.calls.clear()
    config = p.settings.model_dump()
    config["contacts"]["owner_portfolio"] = True
    with pytest.raises(ValueError, match="不能同时开放手机授权"):
        InvestorSettings(**config)
    config["mobile"] = None
    settings = InvestorSettings(**config)
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        owner = SimpleNamespace(client=c, token=p.token)

        def lookup(sender, account):
            return c.post("/weixin/contact?lookup=portfolio", headers={"Authorization":"Bearer "+key("enroll")},
                          json={"sender":sender, "account":account}).json()

        assert "未开启" in guided(owner, "我的持仓")["text"]
        assert not lookup("alice", "one-bot") and not lookup("bob", "bob-bot")
        action = guided(owner, "开启账本分析")["analysisAction"]
        for command in ("我的持仓", "开启账本分析", "确认分析 " + action, "账本分析"):
            assert "暂未开放" in bob(command)["text"]
        assert "已开启" in guided(owner, "确认分析 " + action)["text"]
        assert lookup("alice", "one-bot")["bridge"] == settings.bridge_sha256
        assert "2 个账户" in guided(owner, "账本分析")["text"]
        assert "投资接入" in investor_dm(c, "alice", "我的持仓", token=token)
        assert "未开启" in bob("我的记忆")["text"]
        assert "phone" not in bob("授权账本") and "phone" not in guided(owner, "授权账本")
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        owner.client = c
        assert "2 个账户" in guided(owner, "盘后复盘")["text"]
        assert "已关闭" in guided(owner, "关闭账本分析")["text"]
        assert "未开启" in guided(owner, "账本分析")["text"]
    assert not p.calls


@pytest.mark.parametrize("pilot", [CONTACTS], indirect=True)
def test_closing_analysis_invalidates_first_ledger_card(pilot):
    proof = pilot.phone(lambda text: guided(pilot, text)["text"])
    card = guided(pilot, proof)
    assert "已关闭" in guided(pilot, "关闭账本分析")["text"]
    assert "无效" in guided(pilot, "确认账本 "+card["action"])["text"]
    assert not pilot.users.exists()
