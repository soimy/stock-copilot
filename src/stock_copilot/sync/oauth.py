"""TZZB public client. Only the user's CLI opens a browser, even for remote workspaces."""

from __future__ import annotations

import json
import math
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
from filelock import FileLock
from mcp.client.auth.oauth2 import PKCEParameters
from mcp.shared.auth import OAuthToken
from pydantic import BaseModel, Field

from ..auth import authorized_write, save_private_json, tool_access, workspace
from ..config import private_dir
from .authorization import MCP_URL, MOBILE_CALLBACK, ORIGIN, SCOPE, authorization_url, relay_origin


class BrokerError(Exception):
    """An error safe to show the user, without remote response bodies or credentials."""

    def __init__(self, message: str, report: dict | None = None):
        super().__init__(message)
        self.report = report or {"status": "failed"}

    def as_result(self) -> dict:
        return {**self.report, "error": str(self)}


class ReauthorizationRequired(BrokerError):
    def __init__(self):
        super().__init__("同花顺只读授权已失效，需要本人重新授权。原账本和记忆已保留。")


class Grant(BaseModel, extra="forbid"):
    client_id: str = Field(min_length=1, max_length=512)
    port: int = Field(ge=1, le=65535)
    code: str = Field(min_length=1, max_length=4096, repr=False)
    verifier: str = Field(min_length=43, max_length=128, repr=False)


def callback_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/callback"


def register_client(redirect: str) -> str:
    # Local CLI clients still use a fresh, exact loopback URL.
    mobile = True
    try:
        port = urlsplit(redirect).port
        mobile = not (port and redirect == callback_url(port))
        if mobile:
            if not redirect.endswith(MOBILE_CALLBACK):
                raise BrokerError("手机回调路径不匹配")
            relay_origin(redirect.removesuffix(MOBILE_CALLBACK))
        # TZZB rejects 'scope' during dynamic registration. Request it at consent only.
        registration = {
            "redirect_uris": [redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        with httpx2.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
            meta = client.get(ORIGIN + "/.well-known/oauth-authorization-server").raise_for_status().json()
            methods = meta.get("code_challenge_methods_supported")
            if meta.get("issuer") != ORIGIN + "/" or not isinstance(methods, list) or "S256" not in methods:
                raise BrokerError("同花顺授权元数据不匹配")
            if mobile:
                endpoints = {"authorization_endpoint": "authorize", "registration_endpoint": "register",
                             "token_endpoint": "token"}
                if any(meta.get(k) != ORIGIN + "/oauth2/" + path for k, path in endpoints.items()):
                    raise BrokerError("同花顺公开的授权端点与预期不符，未注册")
                capabilities = {"grant_types_supported": registration["grant_types"],
                                "response_types_supported": registration["response_types"],
                                "token_endpoint_auth_methods_supported": ["none"]}
                for field, required in capabilities.items():
                    offered = meta.get(field)
                    if not isinstance(offered, list) or not all(item in offered for item in required):
                        raise BrokerError("同花顺未声明支持所需的公共客户端参数，未注册")
            info = client.post(ORIGIN + "/oauth2/register",
                               json={"client_name": "Stock-Copilot", **registration}).raise_for_status().json()
        cid = info["client_id"]
        if not isinstance(cid, str) or not 1 <= len(cid) <= 512:
            raise ValueError
        if mobile:
            grants = info.get("grant_types")
            if (info.get("redirect_uris") != [redirect] or info.get("token_endpoint_auth_method") != "none"
                    or "client_secret" in info or info.get("scope", SCOPE) != SCOPE
                    or info.get("response_types") != ["code"]
                    or not isinstance(grants, list) or sorted(grants) != registration["grant_types"]):
                raise BrokerError("注册回执未确认唯一手机回调或公共客户端参数，请停止并核对注册结果")
        return cid
    except (httpx2.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        if mobile:
            raise BrokerError("未能确认同花顺手机客户端注册结果，请核实后再操作") from None
        raise BrokerError("同花顺 OAuth 客户端注册失败，请检查网络并重试") from None


def authorize() -> Grant:
    state = secrets.token_urlsafe(32)
    pkce = PKCEParameters.generate()
    result = {}

    class Callback(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *_):
            pass  # OAuth callback URLs contain secrets.

        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            if (
                parsed.path != "/callback"
                or self.headers.get("Host") != f"127.0.0.1:{server.server_port}"
                or query.get("state") != [state]
                or query.get("iss", [ORIGIN + "/"]) != [ORIGIN + "/"]
            ):
                self.send_error(400)
                return
            codes = query.get("code", [])
            result["code"] = codes[0] if len(codes) == 1 and "error" not in query else None
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(
                "已收到回调。请关闭此页，返回 Stock-Copilot 终端查看授权结果。".encode()
            )

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = callback_url(server.server_port)
        cid = register_client(redirect)
        url = authorization_url(cid, redirect, state, pkce.code_challenge)
        if not webbrowser.open(url):
            print("请在本机浏览器中打开以下一次性授权链接，切勿转发。", url, file=sys.stderr)
        server.timeout = 1
        deadline = time.monotonic() + 300
        while not result and time.monotonic() < deadline:
            server.handle_request()
        if not result.get("code"):
            raise BrokerError("授权被拒绝或超时，请重新执行 broker connect")
        try:
            return Grant(
                client_id=cid,
                port=server.server_port,
                code=result["code"],
                verifier=pkce.code_verifier,
            )
        except ValueError:
            raise BrokerError("同花顺授权回调无效") from None


def token_path() -> Path:
    return workspace().root / "tzzb.json"


def broker_lock() -> FileLock:
    return FileLock(private_dir(workspace().root) / "tzzb.lock", timeout=120)


def _credential(path: Path) -> dict:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError
    record = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or not isinstance(record.get("access_token"), str)
            or not record["access_token"].strip()):
        raise ValueError
    expires = record["expires_at"]
    if expires is not None and (type(expires) not in (int, float) or not math.isfinite(expires)):
        raise ValueError
    if type(record.get("reauthorization_required", False)) is not bool:
        raise ValueError
    if record.get("refresh_token") is not None and not all(
        isinstance(record.get(k), str) and record[k].strip() for k in ("client_id", "refresh_token")
    ):
        raise ValueError
    return record


def _credential_state(record: dict) -> str:
    if record.get("reauthorization_required"):
        return "needs_reauthorization"
    expires = record["expires_at"]
    if expires is not None:
        now = time.time()
        if record.get("refresh_token") and expires <= now + 30:
            return "refresh_pending"
        if expires <= now:
            return "needs_reauthorization"
    return "saved"


def broker_auth(path: Path) -> str:
    """Local evidence only. A status query must never refresh or contact the broker."""
    try:
        return _credential_state(_credential(path))
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError, KeyError, OverflowError):
        return "unavailable"


def mark_reauthorization_required():
    # The caller holds broker_lock. A new grant atomically replaces this flag with its credentials.
    with authorized_write():
        record = _credential(token_path())
        if _credential_state(record) != "needs_reauthorization":
            save_private_json(token_path(), {**record, "reauthorization_required": True})


def _request_token(client_id: str, **params: str) -> OAuthToken:
    try:
        with httpx2.Client(timeout=20, trust_env=False) as client:
            response = client.post(
                ORIGIN + "/oauth2/token",
                data={
                    "client_id": client_id,
                    "resource": MCP_URL,
                    **params,
                },
            )
            if params["grant_type"] == "refresh_token" and response.status_code in (400, 401):
                error = response.json()
                if isinstance(error, dict) and error.get("error") == "invalid_grant":
                    raise ReauthorizationRequired()
            token = OAuthToken.model_validate(response.raise_for_status().json())
        if (not token.access_token.strip() or (token.refresh_token is not None and not token.refresh_token.strip())
                or ("scope" in token.model_fields_set and token.scope != SCOPE)
                or (token.expires_in is not None and token.expires_in <= 0)):
            raise BrokerError("投资账本返回的令牌或授权范围异常")
        return token
    except (httpx2.HTTPError, ValueError):
        raise BrokerError("暂时无法获取投资账本授权，请检查网络后重试。") from None


def verify_code_scope(client_id: str, redirect: str, code: str, verifier: str) -> bool:
    """Only disclose whether the response explicitly confirmed tools.read."""
    token = _request_token(client_id, grant_type="authorization_code", code=code,
                           code_verifier=verifier, redirect_uri=redirect)
    return token.scope == SCOPE


def _exchange(client_id: str, **params: str) -> dict:
    token = _request_token(client_id, **params)
    return {
        "client_id": client_id,
        "access_token": token.access_token,
        "refresh_token": token.refresh_token or params.get("refresh_token"),
        "expires_at": time.time() + token.expires_in if token.expires_in is not None else None,
    }


def exchange_code(client_id: str, redirect: str, code: str, verifier: str) -> dict:
    return _exchange(client_id, grant_type="authorization_code", code=code,
                     code_verifier=verifier, redirect_uri=redirect)


def manage_broker(grant: Grant | None) -> dict:
    with broker_lock():
        if grant is None:
            token_path().unlink(missing_ok=True)
            return {"broker_credentials_saved": False}
        record = exchange_code(grant.client_id, callback_url(grant.port), grant.code, grant.verifier)
        save_private_json(token_path(), record)
        return {"broker_credentials_saved": True}


def access_token(*, refresh: bool = False) -> tuple[str, bool]:
    """Return the token and whether this request already refreshed it under broker_lock."""
    access = tool_access.get()
    if access and not access.valid():
        raise BrokerError("工作区连接已失效")
    try:
        record = _credential(token_path())
        state = _credential_state(record)
        if state == "needs_reauthorization" or (refresh and not record.get("refresh_token")):
            raise ReauthorizationRequired()
        refreshed = refresh or state == "refresh_pending"
        if refreshed:
            record = _exchange(
                record["client_id"],
                grant_type="refresh_token",
                refresh_token=record["refresh_token"],
            )
            with authorized_write():
                save_private_json(token_path(), record)
        return record["access_token"], refreshed
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        raise BrokerError("没有可用的投资账本授权，无法同步持仓。仍可查询公开行情。") from None
