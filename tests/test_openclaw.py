"""Synthetic single-owner Gateways, no real channels or personal data."""

import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import AuthError, KeyStore
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.openclaw.admission import Admission, Settings, digest
from stock_copilot.openclaw.server import create_lab_app


def key(name):
    return digest("synthetic-" + name)


@pytest.fixture
def settings():
    return Settings(peers=[
        dict(name=name, role="admin" if name.startswith("mod") else "user",
             bot_sha256=digest(key(name)),
             **({} if name.startswith("mod") else {
                 "gateway_port": 31941 if name == "alice" else 31961,
                 "transport_sha256": digest(key(name + "-transport")),
             })) for name in ("alice", "bob", "mod", "mod2")
    ])


@pytest.fixture
def client(settings):
    with TestClient(create_lab_app(settings), base_url="http://127.0.0.1:31940") as client:
        yield client


def bot(client, name, text, **overrides):
    event = dict(event=str(uuid4()), timestamp=int(time.time()), text=text)
    response = client.post("/bot", headers={"Authorization": "Bearer " + key(name)},
                           json={**event, **overrides})
    assert response.status_code == 200
    return response.json()["text"]


def enroll(client, name="alice"):
    ref = bot(client, name, "确认申请").split()[1]
    assert "已通过" in bot(client, "mod", "通过 " + ref)
    return ref


def test_lab_admission_and_persistence(client, settings):
    db = Admission(settings)
    assert "合成数据" in bot(client, "alice", "开通")
    assert "暂无" in bot(client, "mod", "待处理")
    ref = bot(client, "alice", "确认申请").split()[1]
    assert ref in bot(client, "alice", "确认申请")
    assert "alice" in bot(client, "mod", "待处理")
    assert ref not in bot(client, "bob", "待处理")
    assert "已通过" not in bot(client, "alice", "通过 " + ref)
    assert "已撤回" not in bot(client, "bob", "撤回 " + ref)
    assert "已撤回" in bot(client, "alice", "撤回 " + ref)
    assert "已通过" not in bot(client, "mod", "通过 " + ref)
    ref = enroll(client)
    with TestClient(create_lab_app(settings), base_url="http://127.0.0.1:31940") as fresh:
        assert "已通过" in bot(fresh, "alice", "进度")
        assert "已停用" in bot(fresh, "mod", "停用 " + ref)
        assert "停用" in bot(fresh, "alice", "确认申请")
    assert not KeyStore().path.exists()
    assert not (db.root / "users").exists()
    assert key("alice").encode() not in db.path.read_bytes()


def test_replay_and_concurrent_approval(client, settings):
    event = str(uuid4())
    ref = bot(client, "alice", "确认申请", event=event).split()[1]
    assert "已处理" in bot(client, "alice", "撤回 " + ref, event=event)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda n: bot(client, n, "通过 " + ref), ("mod", "mod2")))
    assert sum("已通过" in result for result in results) == 1
    with Admission(settings).db() as db:
        assert db.execute("SELECT count(uid) FROM applications").fetchone()[0] == 1


def test_return_reject_and_expire(client, settings):
    ref = bot(client, "bob", "确认申请").split()[1]
    assert "已退回" in bot(client, "mod", "退回 " + ref)
    second = bot(client, "bob", "确认申请").split()[1]
    assert second != ref
    assert "已通过" not in bot(client, "mod", "通过 " + ref)
    assert "已拒绝" in bot(client, "mod", "拒绝 " + second)
    assert "未通过" in bot(client, "bob", "进度")
    ref = bot(client, "bob", "确认申请").split()[1]
    with Admission(settings).db() as db:
        db.execute("UPDATE applications SET created=0")
    assert "已通过" not in bot(client, "mod", "通过 " + ref)
    assert "过期" in bot(client, "bob", "进度")


def test_empty_lab_config_never_selects_regular_service(monkeypatch):
    KeyStore().issue()
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: pytest.fail("started HTTP"))
    with pytest.raises(AuthError, match="试点配置"):
        dispatch(build_parser().parse_args(["mcp", "--transport", "http", "--openclaw-lab", ""]))


def test_command_boundary(client, settings):
    assert "过期" in bot(client, "alice", "确认申请", timestamp=0)
    header = {"Authorization": "Bearer " + key("alice")}
    assert client.post("/bot", json={}).status_code == 401
    assert client.post("/bot", headers={**header, "Origin": "https://example.org"}).status_code == 401
    assert client.post("/bot", headers=header, json={
        "text": "待处理", "event": str(uuid4()), "timestamp": int(time.time()), "actor": "mod"
    }).status_code == 400
    assert client.post("/bot", headers=header, content=b"x"*5000).status_code == 413
    assert client.post("/bot", headers={**header,"host":"example.org"}).status_code == 400
    assert client.post("/bot", headers={"Authorization":"Bearer " + KeyStore().issue()["api_key"]}).status_code == 401
    with pytest.raises(ValueError):
        Settings(peers=[*settings.peers, settings.peers[0]])
    with pytest.raises(AuthError):
        dispatch(build_parser().parse_args([
            "mcp", "--transport", "http", "--openclaw-lab", "no", "--host", "0.0.0.0"
        ]))


ORIGIN = "http://127.0.0.1:31940"
RESOURCE = ORIGIN + "/mcp"


def proof(name):
    return {"X-Stock-Transport": key(name + "-transport")}


def rpc(client, name, token, tool="copilot_status"):
    return client.post("/mcp", headers={
        **proof(name), "Authorization": "Bearer " + token,
        "Accept": "application/json, text/event-stream",
    }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": tool, "arguments": {}}})


def login(client, name="alice", send=bot, *, bridge="wx", gateway_port=None, scope="portfolio.read memory.read"):
    import re
    from urllib.parse import parse_qs, urlsplit
    from mcp.client.auth.oauth2 import PKCEParameters

    redirect = "http://127.0.0.1:%s/oauth/mcp/callback" % (gateway_port or (31941 if name == "alice" else 31961))
    registration = {"redirect_uris": [redirect], "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"]}
    if scope == "workspace":
        registration["scope"] = scope
    assert client.post("/register", json=registration).status_code == 401
    assert client.post("/register", json={**registration, "redirect_uris": ["https://example.org"]},
                       headers=proof(name)).status_code == 400
    cid = client.post("/register", json=registration, headers=proof(name)).json()["client_id"]
    pkce = PKCEParameters.generate()
    params = dict(response_type="code", state="test", client_id=cid, resource=RESOURCE,
                  redirect_uri=redirect, code_challenge_method="S256",
                  code_challenge=pkce.code_challenge, scope=scope)
    assert "error=access_denied" in client.get(
        "/authorize", params=params, follow_redirects=False
    ).headers["location"]
    started = send(client, name, "连接")
    for invalid in ({"resource": "https://other.example.org/"}, {"code_challenge": "invalid"},
                    {"scope": "admin"}, {"redirect_uri": "https://other.example.org"}):
        bad = client.get("/authorize", params={**params, **invalid}, follow_redirects=False)
        assert bad.status_code == 400 or "error=" in bad.headers["location"]
    other = "alice" if name == "bob" else "bob"
    if send is not bot:
        location = client.get("/authorize", params=params, follow_redirects=False).headers["location"]
        assert client.get(location).status_code == 401
        auth = {"Authorization": "Bearer " + key(bridge), "X-Stock-Attempt": started["connect"]}
        assert client.post(location, headers={**auth,"Origin":ORIGIN}).status_code == 401
        assert client.post(location, headers={**auth,"X-Stock-Attempt":"other"}).status_code == 403
        text = client.post(location, headers=auth).json()["text"]
        assert "http" not in text
        assert client.post(location, headers=auth).status_code == 403
        phrase = re.fullmatch(r"确认连接 ([a-f0-9]{8})", text.splitlines()[-1])[1]
        assert not send(client, other, "确认连接 " + phrase)
        assert "无效" in send(client, name, "确认连接 错误")
        ret = send(client, name, "确认连接 " + phrase)["callback"]
        assert "无效" in send(client, name, "确认连接 " + phrase)
    else:
        page = client.get("/authorize", params=params)
        assert page.url.path == "/consent"
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "strict-origin"
        phrase = re.search(r"确认连接 ([a-f0-9]+)", page.text)[1]
        assert client.post(page.url, headers={"Origin": ORIGIN}).status_code == 403
        assert "同意连接" not in send(client, other, "确认连接 " + phrase)
        assert "同意连接" in send(client, name, "确认连接 " + phrase)
        assert client.post(page.url).status_code == 403
        assert client.post(page.url, headers={"Origin": "null"}).status_code == 403
        assert client.post(page.url, headers={"Origin": "https://other.example.org"}).status_code == 403
        saved = client.cookies.get("stock_consent")
        client.cookies.clear()
        assert client.post(page.url, headers={"Origin": ORIGIN}).status_code == 403
        client.cookies.set("stock_consent", saved)
        response = client.post(page.url, headers={"Origin": ORIGIN}, follow_redirects=False)
        client.cookies.clear()
        assert response.status_code == 303
        assert response.headers["referrer-policy"] == "no-referrer"
        ret = response.headers["location"]
    assert ret.startswith(redirect + "?")
    values = parse_qs(urlsplit(ret).query)
    assert values["state"] == ["test"] and values["iss"] == [ORIGIN]
    if send is bot:
        assert client.post(page.url, headers={"Origin": ORIGIN}).status_code == 400
    payload = dict(grant_type="authorization_code", code=values["code"][0], client_id=cid,
                   code_verifier=pkce.code_verifier, redirect_uri=redirect, resource=RESOURCE)
    for bad in ({"code_verifier": "x"*60}, {"resource": "https://other.example.org"}):
        assert client.post("/token", data={**payload, **bad}, headers=proof(name)).status_code == 400
    assert client.post("/token", data=payload, headers=proof(other)).status_code in (400, 401)
    response = client.post("/token", data=payload, headers=proof(name))
    assert response.status_code == 200
    assert client.post("/token", data=payload, headers=proof(name)).status_code == 400
    return cid, response.json()


def test_oauth_isolation(client, settings):
    assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == RESOURCE
    assert client.get("/.well-known/oauth-authorization-server").json()["issuer"] == ORIGIN
    assert "resource_metadata" in client.get("/mcp").headers["www-authenticate"]
    ref = enroll(client)
    enroll(client, "bob")
    _, a = login(client)
    _, b = login(client, "bob")
    for who, mine, other in (("alice", a, b), ("bob", b, a)):
        token = mine["access_token"]
        assert rpc(client, who, other["access_token"]).status_code == 401
        assert rpc(client, who, KeyStore().issue()["api_key"]).status_code == 401
        assert rpc(client, who, token).json()["result"]["structuredContent"]["connected"]
        assert rpc(client, who, token, "memory_update_profile").json()["result"]["isError"]
        assert client.post("/mcp/broker", headers=proof(who)).status_code == 404
        assert token.encode() not in Admission(settings).path.read_bytes()
    bot(client, "mod", "停用 " + ref)
    assert rpc(client, "alice", a["access_token"]).status_code == 401
    assert rpc(client, "bob", b["access_token"], "memory_query").status_code == 200


def test_refresh_reuse_and_disconnect(client):
    ref = enroll(client)
    cid, first = login(client)
    payload = dict(grant_type="refresh_token", client_id=cid, resource=RESOURCE,
                   refresh_token=first["refresh_token"])
    r = client.post("/token", data=payload, headers=proof("alice"))
    second = r.json()
    assert first["refresh_token"] != second["refresh_token"]
    assert rpc(client, "alice", first["access_token"]).status_code == 401
    assert rpc(client, "alice", second["access_token"]).status_code == 200
    assert client.post("/token", data=payload, headers=proof("alice")).status_code == 400
    assert rpc(client, "alice", second["access_token"]).status_code == 401
    _, new = login(client)
    assert "已撤销" not in bot(client, "alice", "确认解绑 " + ref)
    action = bot(client, "alice", "解绑").split()[-1]
    assert "已撤销" in bot(client, "alice", "确认解绑 " + action)
    assert rpc(client, "alice", new["access_token"]).status_code == 401


def test_rotating_transport_invalidates_grant(client, settings):
    enroll(client)
    _, grant = login(client)
    settings.peers[0] = settings.peers[0].model_copy(update={"transport_sha256": digest(key("changed"))})
    with TestClient(create_lab_app(settings), base_url=ORIGIN) as restarted:
        headers = {"Authorization": "Bearer " + grant["access_token"], "X-Stock-Transport": key("changed")}
        assert restarted.get("/mcp", headers=headers).status_code == 401


def test_concurrent_oauth_workspace_reads(client, settings):
    from stock_copilot.auth import bind_workspace
    from stock_copilot.memory.store import MemoryStore
    from stock_copilot.openclaw.provider import Provider

    provider = Provider(settings, ORIGIN)
    tokens = {}
    for name in ["alice", "bob"]:
        enroll(client, name)
        _, grant = login(client, name)
        tokens[name] = grant["access_token"]
        ws = provider.resolve(name, tokens[name])
        with bind_workspace(lambda: ws):
            MemoryStore().update_profile({"notes": name})

    def read(name):
        result = rpc(client, name, tokens[name], "memory_query").json()["result"]
        assert result["structuredContent"]["investor_profile"]["notes"] == name

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(read, ["alice", "bob"] * 8))


def action(text, verb):
    return text.split("/stock " + verb + " ")[1].split()[0]


def preview(client):
    request = bot(client, "alice", "授权账本")
    approval = action(request, "同意只读")
    return bot(client, "alice", "同意只读 " + approval)


def status(client, token):
    return rpc(client, "alice", token).json()["result"]["structuredContent"]


def test_ledger_preview_is_private_and_requires_verified_connection(client):
    enroll(client)
    enroll(client, "bob")
    _, auth = login(client)
    _, bob = login(client, "bob")
    token = auth["access_token"]
    assert "先连接" in bot(client, "alice", "授权账本")
    assert not status(client, token)["lab_ledger_connected"]
    rpc(client, "bob", bob["access_token"])
    page = preview(client)
    ref = action(page, "确认账本")
    assert "2 个账户" in page and "券商更新" in page
    assert not status(client, token)["snapshot_date"]
    assert "无效" in bot(client, "bob", "确认账本 " + ref)
    assert "已取消" in bot(client, "alice", "账户不符 " + ref)
    assert "无效" in bot(client, "alice", "确认账本 " + ref)
    ref = action(preview(client), "确认账本")
    assert "已核验" in bot(client, "alice", "确认账本 " + ref)
    assert "无效" in bot(client, "alice", "确认账本 " + ref)
    assert status(client, token)["lab_ledger_connected"]
    brief = rpc(client, "alice", token, "copilot_get_daily_brief").json()["result"]
    data = brief["structuredContent"]["brief"]
    assert data["snapshot_date"] and data["source"] == "lab"
    assert "harness_writeback_reminder" not in data
    assert data["combined_portfolio_overview"]["active_unique_symbols_count"] == 1
    assert not rpc(client, "bob", bob["access_token"]).json()["result"]["structuredContent"]["snapshot_date"]
    disconnect = action(bot(client, "alice", "断开账本"), "确认断开")
    bot(client, "alice", "确认断开 " + disconnect)
    assert status(client, token)["historical_only"]
    historic = rpc(client, "alice", token, "copilot_get_daily_brief").json()["result"]
    data = historic["structuredContent"]["brief"]
    assert data["source"] == "lab" and data["stale"] and not data["positions_recent"]


def test_account_loss_changed_data_and_crash_rollback(client, monkeypatch):
    from stock_copilot.openclaw import ledger

    enroll(client)
    _, auth = login(client)
    token = auth["access_token"]
    status(client, token)
    ref = action(preview(client), "确认账本")
    bot(client, "alice", "确认账本 " + ref)
    partial = ledger.sample_batch()
    partial.accounts.pop()
    monkeypatch.setattr(ledger, "sample_batch", lambda: partial.model_copy(deep=True))
    page = preview(client)
    assert "缺少 lab:乙" in page
    ref = action(page, "确认账本")
    partial.accounts[0].positions[0].cost_price = Decimal(3)
    changed = bot(client, "alice", "确认账本 " + ref)
    assert "差异已改变" in changed
    new_ref = action(changed, "确认账本")
    with monkeypatch.context() as scoped:
        def crash(*args):
            raise RuntimeError("synthetic failure")
        scoped.setattr(ledger.LedgerDatabase, "_record", crash)
        with pytest.raises(RuntimeError, match="synthetic failure"):
            bot(client, "alice", "确认账本 " + new_ref)
    assert new_ref in bot(client, "alice", "账本")
    assert "已核验" in bot(client, "alice", "确认账本 " + new_ref)
    partial.accounts[0].total_market_value = Decimal(99999)
    assert "校验失败" in preview(client)
    assert status(client, token)["lab_ledger_connected"]


def test_missing_account_vs_zero_holdings(client, monkeypatch):
    from stock_copilot.openclaw import ledger

    enroll(client)
    _, auth = login(client)
    status(client, auth["access_token"])
    batch = ledger.sample_batch()
    account = batch.accounts[0]
    batch.accounts.clear()
    monkeypatch.setattr(ledger, "sample_batch", lambda: batch.model_copy(deep=True))
    assert "未读到股票账户" in preview(client)
    account.last_broker_sync_at = "2025-01-01T11:00:00+08:00"
    account.positions.clear()
    account.total_market_value = Decimal(0)
    batch.accounts.append(account)
    summary = preview(client)
    assert "0 项持仓" in summary and "滞后" in summary
    assert "已核验" in bot(client, "alice", "确认账本 " + action(summary, "确认账本"))


def test_user_interview_restart_edit_and_thesis(client, settings):
    enroll(client)
    _, auth = login(client)
    token = auth["access_token"]
    assert "先连接" in bot(client, "alice", "画像")
    status(client, token)
    ref = action(preview(client), "确认账本")
    bot(client, "alice", "确认账本 " + ref)
    assert "用途" in bot(client, "alice", "画像")
    bot(client, "alice", "回答 三年")
    bot(client, "alice", "稍后继续")
    with TestClient(create_lab_app(settings), base_url=ORIGIN) as restarted:
        assert "风险承受" in bot(restarted, "alice", "继续初始化")
    for reply in ("跳过", "回答 先复核", "回答 乙用途", "回答 甲用途"):
        page = bot(client, "alice", reply)
    old = action(page, "确认保存")
    new = action(bot(client, "alice", "修改 1 五年"), "确认保存")
    assert "失效" in bot(client, "alice", "确认保存 " + old)
    def memory():
        return rpc(client, "alice", token, "memory_query").json()["result"]["structuredContent"]
    assert not memory()["investor_profile"]["notes"]
    assert "已保存" in bot(client, "alice", "确认保存 " + new)
    assert "已保存" not in bot(client, "alice", "确认保存 " + new)
    data = memory()["investor_profile"]
    assert data["notes"] == "五年" and data["standing_rules"] == ["先复核"]
    assert "未设定" in data["risk_tolerance"]
    assert data["account_strategies"] == {"模拟账户甲": "甲用途", "模拟账户乙": "乙用途"}
    assert "510001.SH" in bot(client, "alice", "继续建卡")
    assert "请从" in bot(client, "alice", "建卡 600001.SH")
    assert "最初" in bot(client, "alice", "建卡 510001.SH")
    for reply in ("回答 分散配置", "回答 指数规则变化", "回答 乙长期", "跳过"):
        page = bot(client, "alice", reply)
    assert not memory()["thesis_cards"]
    assert "已保存" in bot(client, "alice", "确认保存 " + action(page, "确认保存"))
    assert "暂无" in bot(client, "alice", "建卡 510001.SH")
    data = memory()
    card, = data["thesis_cards"]
    assert card["thesis_health"] == "UNASSESSED" and card["asset_type"] == "ETF"
    assert "模拟账户乙 · 乙长期" in card["core_thesis"] and card["bear_risks"] == ["指数规则变化"]
    assert not card["target_price"] and not card["stop_loss_price"] and not card["next_action_plan"]
    assert len(data["decision_journal"]) == 2
    assert all(not r["decisions"] for r in data["decision_journal"])


def test_interview_mirror_recovery(client, settings, monkeypatch):
    from pathlib import Path
    enroll(client)
    _, grant = login(client)
    token = grant["access_token"]
    status(client, token)
    for command in ("画像", "回答 五年", "跳过", "跳过"):
        page = bot(client, "alice", command)
    confirm = "确认保存 " + action(page, "确认保存")
    original = Path.open
    def fail_markdown(path, *args, **kwargs):
        if path.parent.name == "journal" and path.suffix == ".md":
            raise OSError("synthetic mirror fault")
        return original(path, *args, **kwargs)
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", fail_markdown)
        assert "尚未全部" in bot(client, "alice", confirm)
    assert "已保存" in bot(client, "alice", confirm)
    root = Admission(settings).root
    journal, = root.glob("users/*/memory/journal/*.jsonl")
    assert len(journal.read_text().splitlines()) == 1
    assert journal.with_suffix(".md").read_text().count("记录ID") == 1


def test_interview_rebind_and_concurrent_profile_change(client, settings):
    from stock_copilot.auth import bind_workspace
    from stock_copilot.memory.store import MemoryStore
    from stock_copilot.openclaw.provider import Provider

    enroll(client)
    _, first = login(client)
    status(client, first["access_token"])
    for cmd in ("画像", "回答 一年", "跳过", "跳过"):
        summary = bot(client, "alice", cmd)
    old = action(summary, "确认保存")
    _, second = login(client)
    token = second["access_token"]
    assert "先连接" in bot(client, "alice", "确认保存 " + old)
    status(client, token)
    restored = bot(client, "alice", "确认保存 " + old)
    new = action(restored, "确认保存")
    assert old != new
    assert "失效" in bot(client, "alice", "确认保存 " + old)
    ws = Provider(settings, ORIGIN).resolve("alice", token)
    with bind_workspace(lambda: ws):
        MemoryStore().update_profile({"notes": "保留这条记录"})
    assert "未覆盖" in bot(client, "alice", "确认保存 " + new)
    assert "已清除" in bot(client, "alice", "放弃草稿")
    result = rpc(client, "alice", token, "memory_query").json()["result"]["structuredContent"]
    assert result["investor_profile"]["notes"] == "保留这条记录"
    assert not result["decision_journal"]


def test_failed_card_write_rechecks_holdings_and_can_discard(client, monkeypatch):
    from stock_copilot.memory.store import MemoryStore
    enroll(client)
    _, grant = login(client)
    token = grant["access_token"]
    status(client, token)
    bot(client, "alice", "确认账本 " + action(preview(client), "确认账本"))
    for cmd in ("建卡 510001.SH", "回答 分散", "跳过", "跳过", "跳过"):
        page = bot(client, "alice", cmd)
    confirm = "确认保存 " + action(page, "确认保存")
    with monkeypatch.context() as scoped:
        def fail(*args, **kwargs):
            raise OSError("synthetic pre-write failure")
        scoped.setattr(MemoryStore, "upsert_thesis", fail)
        assert "尚未全部" in bot(client, "alice", confirm)
    disconnect = action(bot(client, "alice", "断开账本"), "确认断开")
    bot(client, "alice", "确认断开 " + disconnect)
    assert "未覆盖" in bot(client, "alice", confirm)
    assert "已清除" in bot(client, "alice", "放弃草稿")
    assert not rpc(client, "alice", token, "memory_query").json()["result"]["structuredContent"]["thesis_cards"]


def test_partial_jsonl_and_committed_profile_retry(client, settings, monkeypatch):
    import json
    from stock_copilot.memory.store import MemoryStore
    enroll(client)
    _, grant = login(client)
    status(client, grant["access_token"])
    for cmd in ("画像", "回答 期限五年", "跳过", "跳过"):
        page = bot(client, "alice", cmd)
    confirm = "确认保存 " + action(page, "确认保存")

    def partial(memory, record, **kw):
        path = memory.journal_dir / f"{record.session_date}.jsonl"
        content = record.model_dump_json().encode()
        path.write_bytes(content[:content.index("本人".encode()) + 1])
        md = (f"# {record.session_date} 投顾沟通与决策日志\n\n" +
              memory._render_turn_md(record)).encode()
        path.with_suffix(".md").write_bytes(md[:md.index("本人".encode()) + 1])
        raise OSError("synthetic partial write")

    with monkeypatch.context() as scoped:
        scoped.setattr(MemoryStore, "_write_turn_mirrors", partial)
        assert "尚未全部" in bot(client, "alice", confirm)
    monkeypatch.setattr(MemoryStore, "update_profile", lambda *a, **kw: pytest.fail("replayed write"))
    assert "已保存" in bot(client, "alice", confirm)
    journal, = Admission(settings).root.glob("users/*/memory/journal/*.jsonl")
    assert json.loads(journal.read_text())["user_input_summary"] == "本人确认投资画像"
    assert journal.read_bytes().endswith(b"\n")
    md = journal.with_suffix(".md").read_text()
    assert md.count("记录ID") == 1 and md.count("本人确认投资画像") == 1


def investor_settings():
    from stock_copilot.openclaw.investor import InvestorSettings
    return InvestorSettings(account_sha256=digest("one-bot"), sender_sha256=digest("alice"),
                            bridge_sha256=digest(key("wx")), gateway_port=31941,
                            transport_sha256=digest(key("alice-transport")))


def investor_dm(client, name, text, *, token=None, **other):
    data = dict(kind="direct", account="one-bot", sender=name, timestamp=int(time.time()),
                text="投资接入" if text == "连接" else text, event=str(uuid4()))
    headers = {"Authorization": "Bearer " + key("wx")}
    if token:
        headers["X-Stock-Access-SHA256"] = digest(token)
    rsp = client.post("/weixin", headers=headers, json={**data, **other})
    if name != "alice" or "account" in other:
        assert rsp.status_code == 403
        return ""
    assert rsp.status_code == 200
    body = rsp.json()
    return body.get("text") or body


def test_real_investor_uses_separate_pinned_oauth_only(tmp_path):
    from stock_copilot.openclaw.investor import create_investor_app
    settings = investor_settings()
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        assert c.post("/bot").status_code == 404
        assert c.post("/weixin").status_code == 401
        assert c.post("/weixin",headers={"Authorization":"Bearer "+key("alice-transport")}).status_code==401
        assert not investor_dm(c, "Alice", "投资接入")
        assert not investor_dm(c, "alice", "投资接入", account="wrong")
        assert "过期" in investor_dm(c, "alice", "投资接入", timestamp=1)
        assert "connect" not in investor_dm(c, "alice", "管理员接入")
        assert "投资接入" in investor_dm(c, "alice", "授权账本")
        assert "投资接入" in investor_dm(c, "alice", "初始化进度", event="1")
        assert "已处理" in investor_dm(c, "alice", "投资接入", event="1")
        _, a = login(c, send=investor_dm)
        token = a["access_token"]
        s = rpc(c, "alice", token).json()["result"]["structuredContent"]
        assert "尚未开放" in investor_dm(c, "alice", "授权账本", token=token)
        assert s["connected"] and s["environment"] == "weixin" and s["mode"] == "server"
        assert rpc(c, "bob", token).status_code == 401
        assert rpc(c, "alice", token, "copilot_sync_portfolio").json()["result"]["isError"]
    with TestClient(create_investor_app(settings, 31940), base_url=ORIGIN) as c:
        assert rpc(c, "alice", token).status_code == 200
        action = investor_dm(c, "alice", "解绑").split()[-1]
        assert "已撤销" in investor_dm(c, "alice", "确认解绑 "+action)
        assert rpc(c, "alice", token).status_code == 401
    assert not KeyStore().path.exists()
    assert not (tmp_path/"data"/"personal").exists()
    assert not (tmp_path/"data"/"openclaw-lab").exists()
