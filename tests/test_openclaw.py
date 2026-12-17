"""Synthetic single-owner Gateways, no real channels or personal data."""

import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import AuthError, KeyStore
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.openclaw.admission import Admission, Settings, create_lab_app, digest


def key(name):
    return digest("synthetic-" + name)


@pytest.fixture
def settings():
    return Settings(peers=[
        dict(name=name, role="admin" if name.startswith("mod") else "user",
             bot_sha256=digest(key(name))) for name in ("alice", "bob", "mod", "mod2")
    ])


@pytest.fixture
def client(settings):
    with TestClient(create_lab_app(settings), base_url="http://127.0.0.1") as client:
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
    with TestClient(create_lab_app(settings), base_url="http://127.0.0.1") as fresh:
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
