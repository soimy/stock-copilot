"""No Weixin login, real sender, or outbound network is used here."""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from stock_copilot.auth import KeyStore
from stock_copilot.openclaw.admission import Admission, Settings, digest
from stock_copilot.openclaw.server import create_lab_app

URL = "http://127.0.0.1:31940"
KEY = digest("bridge-only")
AUTH = {"Authorization": "Bearer " + KEY}
PEERS = [dict(name=n, role=r, bot_sha256=digest(digest(n))) for n, r in
         (("moderator", "admin"), ("tui", "user"))]


def settings():
    return Settings(peers=PEERS, weixin=dict(
        bridge_sha256=digest(KEY), admin_account_sha256=digest("owner-bot"),
        admin_sender_sha256=digest("owner@im.wechat")))


@pytest.fixture
def client():
    with TestClient(create_lab_app(settings()), base_url=URL) as c:
        assert "已接入" in dm(c, "owner", "管理员接入")["text"]
        yield c


def post(c, **data):
    r = c.post("/weixin", headers=AUTH, json=data)
    assert r.status_code == 200
    return r.json()


def dm(c, name, text, **kw):
    data = dict(kind="direct", sender=name + "@im.wechat", account=name + "-bot",
                timestamp=int(time.time()), event=str(uuid4()), text=text)
    return post(c, **{**data, **kw})


def scan(c, session, name, account=None):
    return post(c, kind="bound", session=session, sender=name+"@im.wechat",
                account=account or name+"-bot")["bound"]


def invite(c, command="邀请"):
    reply = dm(c, "owner", command)
    assert reply["start"]["session"] not in reply["text"]
    return reply["text"].split()[1].split("，")[0], reply["start"]["session"]


def apply(c, name):
    ref, session = invite(c)
    assert scan(c, session, name)
    assert "阅读说明" in dm(c, name, "确认申请")["text"]
    assert "确认申请" in dm(c, name, "申请")["text"]
    body = dm(c, name, "确认申请")["text"]
    assert ref in body
    return ref, re.search(r"核对词 ([a-f0-9]+)", body)[1]


def test_admin_activation_bound_to_both_weixin_ids():
    with TestClient(create_lab_app(settings()), base_url=URL) as c:
        for name, account in [("alice", "owner-bot"), ("owner", "another-bot")]:
            assert "已接入" not in dm(c, name, "管理员接入", account=account)["text"]
        assert "start" not in dm(c, "owner", "邀请")
        assert "已接入" not in dm(c, "owner", "管理员接入", timestamp=1)["text"]
        first = dm(c, "owner", "管理员接入")
        assert "待审核 0 人" in first["text"]
        assert dm(c, "owner", "管理员接入") == first
    with TestClient(create_lab_app(settings()), base_url=URL) as restarted:
        assert dm(restarted, "owner", "管理员状态") == first
        assert "start" in dm(restarted, "owner", "邀请")
        assert not KeyStore().path.exists()


def test_default_closed_and_credentials(client):
    with TestClient(create_lab_app(Settings(peers=PEERS)), base_url=URL) as disabled:
        assert disabled.post("/weixin", headers=AUTH, json={"kind": "poll"}).status_code == 404
    for h in [{}, {"Authorization": "Bearer " + digest("moderator")}, {**AUTH, "Origin": URL}]:
        assert client.post("/weixin", headers=h, json={"kind": "poll"}).status_code == 401
    assert client.post("/bot", headers=AUTH, json={}).status_code == 401
    for extra in [dict(role="admin"), dict(kind="group"), dict(sender=""), dict(actor="owner")]:
        assert client.post("/weixin", headers=AUTH, json={"kind": "poll", **extra}).status_code == 400
    assert "start" not in dm(client, "owner", "邀请", account="wrong")
    assert "start" not in dm(client, "alice", "邀请", account="owner-bot")
    assert "start" not in dm(client, "owner", "邀请", timestamp=0)
    event = str(uuid4())
    assert "start" in dm(client, "owner", "邀请", event=event)
    assert "start" not in dm(client, "owner", "邀请", event=event)
    with pytest.raises(ValueError):
        Settings(peers=PEERS, weixin=settings().weixin.model_copy(
            update={"bridge_sha256": PEERS[0]["bot_sha256"]}))


def test_one_scan_reissue_and_expiry(client):
    first, old = invite(client)
    ref, current = invite(client, "重发 " + first)
    assert not scan(client, old, "alice")
    assert not scan(client, current, "owner")
    assert not scan(client, current, "alice", "owner-bot")
    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(lambda n: scan(client, current, n), ["alice", "bob"]))
    assert sum(results) == 1
    assert not scan(client, current, "mallory")
    name = "alice" if results[0] else "bob"
    assert "没有有效" in dm(client, name, "申请", account="other-bot")["text"]
    assert "没有有效" in dm(client, "mallory", "申请", account=name+"-bot")["text"]
    assert "已取消" in dm(client, "owner", "取消邀请 "+ref)["text"]
    assert "过期" in dm(client, name, "申请")["text"]
    ref, code = invite(client)
    with Admission(settings()).db() as db:
        db.execute("UPDATE wx_invites SET expires=1 WHERE ref=?", (ref,))
    assert not scan(client, code, name)
    assert scan(client, invite(client, "重发 "+ref)[1], name)


def test_review_delivery_and_isolation(client):
    ref, phrase = apply(client, "alice")
    assert "待审核" in dm(client, "alice", "确认申请")["text"]
    assert phrase not in dm(client, "owner", "待处理")["text"]
    assert "start" not in dm(client, "alice", "邀请")
    assert ref not in dm(client, "bob", "通过 "+ref+" "+phrase)["text"]
    pending, = post(client, kind="poll")["notices"]
    assert ref in pending["body"] and phrase not in pending["body"]
    assert pending == post(client, kind="poll")["notices"][0]
    assert post(client, kind="poll", ack=pending["delivery"])["notices"] == []
    assert ref in dm(client, "owner", "待处理")["text"]
    assert "不符" in dm(client, "owner", f"通过 {ref} 错误")["text"]
    for cmd in ["待处理", "通过 "+ref, "拒绝 "+ref]:
        r = client.post("/bot", headers={"Authorization": "Bearer "+digest("moderator")},
                        json=dict(event=str(uuid4()), timestamp=int(time.time()), text=cmd))
        assert ref not in r.json()["text"]
    with Admission(settings()).db() as db:
        assert db.execute("SELECT uid FROM applications").fetchone()[0] is None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: dm(client, "owner", f"通过 {ref} {phrase}")["text"], range(2)))
    assert sum("已通过" in x for x in results) == 1
    assert "已通过" in dm(client, "alice", "进度")["text"]
    assert not scan(client, invite(client)[1], "alice")
    second, word = apply(client, "bob")
    assert "已通过" in dm(client, "owner", f"通过 {second} {word}")["text"]
    with TestClient(create_lab_app(settings()), base_url=URL) as restarted:
        notices = post(restarted, kind="poll")["notices"]
        assert len(notices) == len({x["recipient"] for x in notices}) == 2
        assert all(x["recipient"] != pending["recipient"] for x in notices)
        assert "暂无" in dm(restarted, "owner", "待处理")["text"]
        assert "已停用" in dm(restarted, "owner", "停用 "+ref)["text"]
        assert "停用" in dm(restarted, "alice", "进度")["text"]
        assert "已通过" in dm(restarted, "bob", "进度")["text"]
    store = Admission(settings())
    with store.db() as db:
        assert db.execute("SELECT count(DISTINCT uid) FROM applications").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM grants").fetchone()[0] == 0
    assert not KeyStore().path.exists() and not (store.root/"users").exists()
    assert all(secret.encode() not in store.path.read_bytes() for secret in [KEY, "alice@im.wechat", phrase])


@pytest.mark.parametrize("end", ["撤回", "拒绝", "过期", "核对失败"])
def test_closed_requests_cannot_be_reopened(client, end):
    ref, phrase = apply(client, "alice")
    if end == "过期":
        with Admission(settings()).db() as db:
            db.execute("UPDATE applications SET created=0")
    elif end == "核对失败":
        for _ in range(5):
            dm(client, "owner", f"通过 {ref} 错误")
    else:
        dm(client, "alice" if end == "撤回" else "owner", end+" "+ref)
    assert "已通过" not in dm(client, "owner", f"通过 {ref} {phrase}")["text"]
    assert "暂无" in dm(client, "owner", "待处理")["text"]
    assert "已通过" not in dm(client, "alice", "进度")["text"]
    assert all("待核验" not in x["body"] for x in post(client, kind="poll")["notices"])
    other, _ = apply(client, "alice")
    assert other != ref


def test_last_successful_scan_wins_over_issue_order(client):
    older, qr = invite(client)
    newer, _ = apply(client, "alice")
    assert "已拒绝" in dm(client, "owner", "拒绝 "+newer)["text"]
    rejected, = post(client, kind="poll")["notices"]
    assert newer in rejected["body"]
    assert scan(client, qr, "alice")
    assert post(client, kind="poll")["notices"] == []
    assert "确认申请" in dm(client, "alice", "申请")["text"]
    text = dm(client, "alice", "确认申请")["text"]
    phrase = re.search(r"核对词 ([a-f0-9]+)", text)[1]
    assert older in text and newer not in text
    assert "已通过" in dm(client, "owner", f"通过 {older} {phrase}")["text"]
    notice, = post(client, kind="poll", ack=rejected["delivery"])["notices"]
    assert older in notice["body"] and "已通过" in notice["body"]
