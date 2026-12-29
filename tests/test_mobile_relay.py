"""Only synthetic mobile sessions. Never follow a redirect to the broker."""
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from stock_copilot.openclaw import relay
from stock_copilot.openclaw.admission import digest
from stock_copilot.sync import oauth

SITE = "https://consent.example.org"
KEY, OTHER = "a" * 43, "b" * 43
AUTH = {"Authorization": "Bearer " + KEY}
ORIGIN = {"Origin": SITE}


@pytest.fixture
def client():
    config = relay.RelayConfig(origin=SITE, client_id="test",
                               installations=[digest(KEY), digest(OTHER)])
    with TestClient(relay.create_relay(config), base_url=SITE, follow_redirects=False) as c:
        yield c


def start(c):
    claim = secrets.token_urlsafe(32)
    payload = dict(state=secrets.token_urlsafe(32), challenge=secrets.token_urlsafe(32),
                   claim_sha256=digest(claim), client_id="test")
    response = c.post("/start", headers=AUTH, json=payload)
    assert response.status_code == 200
    assert list(response.json()) == ["ticket"]
    ticket = response.json()["ticket"]
    return payload, dict(ticket=ticket, claim=claim), "/open?ticket=" + ticket


def failed(response):
    assert response.status_code == 303 and response.headers["location"] == "/failed"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"


def test_preview_browser_binding_and_single_claim(client):
    c = client
    data, receipt, url = start(c)
    assert c.post("/start", headers=AUTH, json=data).status_code == 409
    assert c.head(url, headers=ORIGIN).status_code == 405
    for _ in range(2):
        page = c.get(url)
        assert "前往同花顺" in page.text and "set-cookie" not in page.headers
        assert page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert "<script" not in page.text and "script-src" not in page.headers["content-security-policy"]
    assert c.post(url).status_code == 403
    denied = c.post(url, headers={"Origin": "null"})
    assert denied.status_code == 403 and "无法确认网页来源" in denied.text
    assert denied.headers["referrer-policy"] == "no-referrer"
    assert c.post(url, headers={"Origin": SITE + ".invalid"}).status_code == 403
    jump = c.post(url, headers=ORIGIN)
    assert jump.status_code == 303
    assert all(v in jump.headers["set-cookie"].lower() for v in ("secure", "httponly", "samesite=lax"))
    assert "前往同花顺" not in c.post(url, headers=ORIGIN).text
    target = urlsplit(jump.headers["location"])
    assert target.scheme + "://" + target.netloc + target.path == oauth.ORIGIN + "/oauth2/authorize"
    assert parse_qs(target.query) == dict(
        client_id=["test"], response_type=["code"], redirect_uri=[SITE + relay.CALLBACK],
        scope=["tools.read"], resource=[oauth.MCP_URL], state=[data["state"]],
        code_challenge=[data["challenge"]], code_challenge_method=["S256"])
    callback = relay.CALLBACK + "?code=private-code&state=" + data["state"]
    assert c.head(callback).status_code == 405
    failed(c.get(callback + "&code=extra"))
    failed(c.get(callback + "wrong"))
    failed(c.get(callback + "&iss=https://other.example.org"))
    cookie = c.cookies.get(relay.COOKIE)
    c.cookies.clear()
    failed(c.get(callback))
    assert c.post("/collect", headers=AUTH, json={**receipt, "phrase":"12345678"}).status_code == 409
    c.cookies.set(relay.COOKIE, cookie)
    res = c.get(callback + "&iss=" + oauth.ORIGIN + "/")
    assert res.status_code == 303 and res.headers["location"] == "/done"
    assert res.headers["referrer-policy"] == "no-referrer"
    failed(c.get(callback))
    assert "核对授权" not in c.get("/failed").text
    done = c.get("/done")
    page = done.text
    nonce = re.search(r'<script nonce="([^"]+)">', page)[1]
    assert f"script-src 'nonce-{nonce}'" in done.headers["content-security-policy"]
    assert "复制整条指令" in page and "长按" in page
    assert "private-code" not in page and data["state"] not in page
    receipt["phrase"] = re.search(r"核对授权 (\d{8})", page)[1]
    c.cookies.clear()
    assert "核对授权" not in c.get("/done").text
    other = {"Authorization":"Bearer " + OTHER}
    assert c.post("/collect", headers=other, json=receipt).status_code == 404
    assert c.post("/collect", headers=AUTH, json={**receipt, "claim":KEY}).status_code == 404
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: c.post("/collect", headers=AUTH, json=receipt), range(2)))
    assert sorted(r.status_code for r in replies) == [200, 404]
    assert next(r for r in replies if r.status_code == 200).json() == {
        "state": data["state"], "code": "private-code"}


def test_cancel_denial_expiry_and_guess_limit(client, monkeypatch):
    c = client
    for case in ("cancel", "denied", "expired", "guesses"):
        data, receipt, url = start(c)
        c.post(url, headers=ORIGIN)
        params = {"state":data["state"], "code":"test-code"}
        if case == "cancel":
            assert c.post("/cancel", headers=AUTH, json=receipt).status_code == 200
        elif case == "denied":
            failed(c.get(relay.CALLBACK, params={**params, "error":"denied"}))
        elif case == "expired":
            now = relay.time.monotonic()
            monkeypatch.setattr(relay, "time", SimpleNamespace(monotonic=lambda: now + 301))
        else:
            c.get(relay.CALLBACK, params=params)
            phrase = re.search(r"核对授权 (\d{8})", c.get("/done").text)[1]
            for _ in range(5):
                assert c.post("/collect", headers=AUTH, json={**receipt, "phrase":
                    "00000000" if phrase != "00000000" else "00000001"}).status_code == 403
        failed(c.get(relay.CALLBACK, params=params))
        assert c.post("/cancel", headers=AUTH, json=receipt).status_code == 404


def test_start_rate_survives_cancel_and_is_per_installation(client):
    data, pending, _ = start(client)
    for _ in range(31):
        _, receipt, _ = start(client)
        assert client.post("/cancel", headers=AUTH, json=receipt).is_success
    data["state"] = secrets.token_urlsafe(32)
    assert client.post("/start", headers=AUTH, json=data).status_code == 429
    assert client.post("/start", headers={"Authorization": "Bearer " + OTHER}, json=data).is_success
    assert client.post("/cancel", headers=AUTH, json=pending).is_success


def test_relay_exposes_only_pinned_routes(client):
    for bad in ("http://localhost", SITE+"/", SITE+":443", SITE+"@evil.org", "https://127.0.0.1"):
        with pytest.raises(ValueError):
            relay.Registration(origin=bad, client_id="test")
    assert client.get("/mcp").status_code == client.post("/weixin").status_code == 404
    assert client.post("/start").status_code == 401
    assert client.post("/start", headers={**AUTH, **ORIGIN}).status_code == 401
    assert client.post("/start", headers={**AUTH, "Host":"elsewhere"}).status_code == 400
    assert client.post("/start", headers=AUTH, content=b"x"*4100).status_code == 413
    payload, _, _ = start(client)
    assert client.post("/start", headers=AUTH, json={**payload, "redirect_uri":SITE}).status_code == 400
    assert client.post("/start", headers=AUTH, json={**payload, "client_id":"wrong"}).status_code == 409


def test_managed_build_has_no_workspace_or_token_client(tmp_path):
    import subprocess
    import sys
    from zipfile import ZipFile

    bundle = tmp_path / "relay.zip"
    subprocess.run([sys.executable, "integrations/mobile-relay/package.py", bundle], check=True)
    with ZipFile(bundle) as archive:
        assert set(archive.namelist()) == {
            "requirements.txt", "LICENSE", "Dockerfile", "hosted.py",
            "stock_copilot/__init__.py", "stock_copilot/openclaw/__init__.py",
            "stock_copilot/openclaw/relay.py", "stock_copilot/sync/__init__.py",
            "stock_copilot/sync/authorization.py"}
        assert b"--hash=sha256:" in archive.read("requirements.txt")
        archive.extractall(tmp_path)
    # Run the actual container entry point without binding a socket or reading host secrets.
    subprocess.run([sys.executable, "-I", "-c", """
import json, runpy, sys, uvicorn
from pathlib import Path
from unittest.mock import patch
from starlette.testclient import TestClient
sys.path.insert(0, str(Path.cwd()))
config = dict(origin='https://consent.example.org', client_id='test', installations=['a'*64])
with patch.object(Path, 'read_bytes', return_value=json.dumps(config).encode()), patch.object(uvicorn, 'run') as run:
    runpy.run_path('hosted.py', run_name='__main__')
args, opts = run.call_args
assert opts['workers'] == 1 and not opts['access_log'] and not opts['proxy_headers']
assert 'stock_copilot.sync.oauth' not in sys.modules and 'stock_copilot.config' not in sys.modules
with TestClient(args[0], base_url=config['origin']) as c:
    assert c.post('/start').status_code == 401
    assert c.post('/mcp').status_code == 404
"""], cwd=tmp_path, check=True)


def test_swapped_links_callbacks_and_matching_digits(client, monkeypatch):
    c = client
    a, mine, url_a = start(c)
    b, other, url_b = start(c)
    # Each phone opens the other user's link. Simulate two independent cookie jars.
    def open_link(url):
        c.cookies.clear()
        jump = c.post(url, headers=ORIGIN)
        assert jump.status_code == 303
        return c.cookies.get(relay.COOKIE)

    phone_a, phone_b = open_link(url_b), open_link(url_a)
    assert phone_a != phone_b
    failed(c.get(url_b))

    def visit(cookie, params):
        c.cookies.clear()
        c.cookies.set(relay.COOKIE, cookie)
        return c.get(relay.CALLBACK, params=params)

    result_a = dict(state=b["state"], code="from-phone-a")
    result_b = dict(state=a["state"], code="from-phone-b")
    failed(visit(phone_a, result_b))
    failed(visit(phone_b, result_a))
    digits = iter([123, 123, 456])
    monkeypatch.setattr(relay.secrets, "randbelow", lambda _: next(digits))
    assert visit(phone_a, result_a).headers["location"] == "/done"
    assert "核对授权 00000123" in c.get("/done").text
    assert visit(phone_b, result_b).headers["location"] == "/done"
    assert "核对授权 00000456" in c.get("/done").text
    # Neither original DM may collect a code obtained by following a forwarded link.
    for receipt, phrase in [(mine, "00000123"), (other, "00000456")]:
        response = c.post("/collect", headers=AUTH, json={**receipt, "phrase":phrase})
        assert response.status_code == 403 and response.json() == {}
        assert c.post("/cancel", headers=AUTH, json=receipt).status_code == 200


def test_repeated_phrase_collision_discards_only_new_receipt(client, monkeypatch):
    c = client
    monkeypatch.setattr(relay.secrets, "randbelow", lambda _: 7)
    a, mine, first = start(c)
    b, other, second = start(c)
    c.post(first, headers=ORIGIN)
    assert c.get(relay.CALLBACK, params={"state":a["state"], "code":"ok"}).headers["location"] == "/done"
    c.post(second, headers=ORIGIN)
    failed(c.get(relay.CALLBACK, params={"state":b["state"], "code":"discarded"}))
    assert c.post("/collect", headers=AUTH, json={**other, "phrase":"00000007"}).status_code == 404
    assert c.post("/collect", headers=AUTH, json={**mine, "phrase":"00000007"}).json()["code"] == "ok"


@pytest.mark.parametrize("finish", ["cancel", "collect", "guesses"])
def test_displayed_phrase_stays_reserved_after_removal(client, monkeypatch, finish):
    c = client
    a, mine, first = start(c)
    b, other, second = start(c)
    digits = iter([7, 7, 8])
    monkeypatch.setattr(relay.secrets, "randbelow", lambda _: next(digits))
    c.post(second, headers=ORIGIN)
    c.get(relay.CALLBACK, params={"state": b["state"], "code": "phone-a"})
    assert "核对授权 00000007" in c.get("/done").text
    if finish == "guesses":
        for _ in range(5):
            assert c.post("/collect", headers=AUTH, json={**other, "phrase": "00000000"}).status_code == 403
    else:
        if finish == "collect":
            other["phrase"] = "00000007"
        assert c.post("/" + finish, headers=AUTH, json=other).status_code == 200
    c.cookies.clear()
    c.post(first, headers=ORIGIN)
    c.get(relay.CALLBACK, params={"state": a["state"], "code": "phone-b"})
    assert "核对授权 00000008" in c.get("/done").text
    assert c.post("/collect", headers=AUTH, json={**mine, "phrase": "00000007"}).status_code == 403
