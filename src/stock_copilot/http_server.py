"""Stateless Streamable HTTP transport. All routes require a key, including initialization."""

from __future__ import annotations

from mcp.server.transport_security import (
    RequestBodyLimitMiddleware,
    TransportSecurityMiddleware,
    TransportSecuritySettings,
)
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import AuthError, KeyStore, bind_workspace
from .mcp_server import mcp
from .sync.oauth import BrokerError, Grant, manage_broker


def _key(headers: Headers) -> str:
    auth = headers.getlist("authorization")
    keys = headers.getlist("x-api-key")
    if len(auth) + len(keys) != 1:
        raise AuthError("missing or ambiguous key")
    if keys:
        return keys[0]
    scheme, _, value = auth[0].partition(" ")
    if scheme.lower() != "bearer":
        raise AuthError("invalid scheme")
    return value


def create_http_app(allowed_hosts: list[str] | None = None) -> ASGIApp:
    store = KeyStore()
    if not any(row["active"] for row in store.list_keys()):
        raise AuthError("没有可用的 API Key，拒绝启动 HTTP 服务")
    hosts = ["localhost", "127.0.0.1", "[::1]", "localhost:*", "127.0.0.1:*", "[::1]:*"]
    settings = TransportSecuritySettings(
        allowed_hosts=hosts + (allowed_hosts or []),
        allowed_origins=[f"https://{host}" for host in allowed_hosts or []],
    )
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=1024 * 1024,
        transport_security=settings,
    )

    async def broker(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        problem = await TransportSecurityMiddleware(settings).validate_request(
            request, is_post=True
        )
        if problem:
            await problem(scope, receive, send)
            return
        if request.method != "POST" or "origin" in request.headers:
            response = JSONResponse({"error": "CLI POST required"}, status_code=403)
        else:
            try:
                body = await request.json()
                grant = None if body == {"action": "disconnect"} else Grant.model_validate(body)
                result = await run_in_threadpool(manage_broker, grant)
                response = JSONResponse(result)
            except (ValueError, BrokerError):
                response = JSONResponse({"error": "投资账本授权失败"}, status_code=400)
        await response(scope, receive, send)

    broker_app = RequestBodyLimitMiddleware(broker, max_body_size=8192)

    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        try:
            resolve = store.resolver(_key(Headers(scope=scope)))
            resolve()
        except AuthError:
            response = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
            await response(scope, receive, send)
            return

        async def private_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        # Never pass the original credential along to tools or downstream request logging.
        clean_headers = [
            (k, v) for k, v in scope["headers"] if k.lower() not in (b"authorization", b"x-api-key")
        ]
        with bind_workspace(resolve):
            clean = {**scope, "headers": clean_headers}
            # OAuth codes must never appear in an agent tool call or conversation.
            if scope["path"] == "/mcp/broker":
                await broker_app(clean, receive, private_send)
                return
            await app(clean, receive, private_send)

    return authenticated
