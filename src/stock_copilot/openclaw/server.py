"""Dedicated, stateless MCP listener. No API key or personal workspace fallback."""

from __future__ import annotations

import re
import secrets
from urllib.parse import parse_qs

from mcp.server.auth.routes import build_metadata, create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..auth import bind_workspace
from ..mcp_server import memory_query, copilot_get_daily_brief as brief
from .ledger import ledger_status
from .admission import Settings, digest
from .provider import SCOPES, Provider, access_proof, transport


def create_lab_app(settings: Settings, port: int = 31940):
    origin = f"http://127.0.0.1:{port}"
    service = Provider(settings, origin)
    server = MCPServer(name="stock-copilot")
    server.tool(name="memory_query", description="读取当前工作区的测试投资记忆。")(memory_query)

    @server.tool(description="核验当前连接，不返回任何令牌或账户标识。")
    def copilot_status() -> dict[str, object]:
        service.check_connection()
        return {"mode": "server", "connected": True, "environment": "lab", **ledger_status()}

    @server.tool(description="只读已核对的合成账本与记忆。断开后的快照仅供历史查询。")
    def copilot_get_daily_brief() -> dict[str, object]:
        status = ledger_status()
        data = None
        if status["snapshot_date"]:
            data = brief(snapshot_date=status["snapshot_date"])
            data.pop("harness_writeback_reminder", None)
            data["source"] = "lab"
            if status["historical_only"]:
                data.update(stale=True, positions_recent=False)
        return {**status, "environment": "lab", "brief": data}

    endpoints = [Route("/bot", service.endpoint, methods=["POST"])]
    if settings.weixin:
        from .weixin import WeixinInvites

        bridge = WeixinInvites(service, settings.weixin)
        endpoints.append(Route("/weixin", bridge.endpoint, methods=["POST"]))
    return oauth_app(service, server, endpoints)


def oauth_app(service: Provider, server: MCPServer, endpoints: list[Route], *, access_for=None):
    origin = service.origin
    urls = AuthSettings(issuer_url=origin, resource_server_url=service.resource,
                        validate_token_resource=True)
    registration = ClientRegistrationOptions(enabled=True, valid_scopes=service.supported_scopes, default_scopes=SCOPES)
    routes = create_auth_routes(service, urls.issuer_url, client_registration_options=registration)
    # The SDK default advertises only confidential client methods. OpenClaw uses public PKCE.
    metadata = build_metadata(urls.issuer_url, None, registration, RevocationOptions())
    metadata.token_endpoint_auth_methods_supported = ["none"]

    async def discovery(request):
        return JSONResponse(metadata.model_dump(mode="json", exclude_none=True))

    app = server.streamable_http_app(stateless_http=True, json_response=True, max_request_body_size=1024 * 1024)
    app.routes.extend([
        *endpoints,
        Route("/consent", service.consent, methods=["GET", "POST"]),
        Route("/.well-known/oauth-authorization-server", discovery),
        *[r for r in routes if r.path != "/.well-known/oauth-authorization-server"],
        *create_protected_resource_routes(urls.resource_server_url, [urls.issuer_url], service.supported_scopes),
    ])
    app.router.redirect_slashes = False
    challenge = f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource/mcp"'

    async def guard(request: Request, call_next):
        headers, path = request.headers, request.scope["path"]
        if headers.getlist("host") != [origin.removeprefix("http://")]:
            return JSONResponse({}, 400)
        invalid = JSONResponse({"error": "invalid_request"}, 400)
        if path in {"/authorize", "/consent"}:
            query = request.query_params
            if len(query.multi_items()) != len(query):
                return invalid
            if path == "/authorize" and (request.method != "GET" or
                                         query.get("code_challenge_method") != "S256"):
                return invalid
        if path not in {"/mcp", "/register", "/token"}:
            return await call_next(request)
        unauthorized = JSONResponse({"error": "unauthorized"}, 401,
                                    headers={"WWW-Authenticate": challenge})
        proofs = headers.getlist("x-stock-transport")
        if (len(proofs) != 1 or len(proofs[0]) < 32 or "origin" in headers or
                "x-api-key" in headers):
            return unauthorized
        peer = next((p for p in service.peers if p.transport_sha256 and
                     secrets.compare_digest(p.transport_sha256, digest(proofs[0]))), None)
        if peer is None:
            return unauthorized
        if path == "/token":
            if headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                return invalid
            try:
                form = parse_qs((await request.body()).decode(), keep_blank_values=True, max_num_fields=16)
            except ValueError:
                return invalid
            if (any(len(v) != 1 for v in form.values()) or form.get("resource") != [service.resource]
                    or ("code_verifier" in form and not re.fullmatch(
                        r"[a-zA-Z0-9._~-]{43,128}", form["code_verifier"][0]))):
                return invalid
        if path == "/mcp":
            auth = headers.getlist("authorization")
            if len(auth) != 1 or not auth[0].startswith("Bearer "):
                return unauthorized
            proof = digest(auth[0][7:])
            ws = service.resolve_proof(peer.name, proof)
            if not ws:
                return unauthorized
            request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                        if k.lower() not in {b"authorization", b"x-stock-transport"}]
            peer_token = transport.set(peer)
            proof_token = access_proof.set(proof)
            try:
                access = access_for(ws, peer.name, proof) if access_for else None
                with bind_workspace(lambda: ws, access=access):
                    return await call_next(request)
            finally:
                access_proof.reset(proof_token)
                transport.reset(peer_token)
        reset = transport.set(peer)
        try:
            return await call_next(request)
        finally:
            transport.reset(reset)

    async def privacy(request, call_next):
        response = await call_next(request)
        # A browser form POST needs Origin, but its Referer must not include the consent flow.
        form = request.method == "GET" and request.scope["path"] == "/consent" and response.status_code == 200
        response.headers.update({"Cache-Control": "no-store",
                                 "Referrer-Policy": "strict-origin" if form else "no-referrer",
                                 "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"})
        return response

    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    app.add_middleware(BaseHTTPMiddleware, dispatch=privacy)
    small = RequestBodyLimitMiddleware(app, max_body_size=4096)

    async def limited(scope, receive, send):
        # Use the common MCP limit for tool arguments, keeping consent and bridge requests small.
        target = app if access_for and scope.get("path") == "/mcp" else small
        await target(scope, receive, send)

    return limited
