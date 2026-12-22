"""Single-process mobile OAuth callback service. No workspace, token exchange or host ingress."""

import argparse
import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from mcp.server.transport_security import RequestBodyLimitMiddleware
from pydantic import BaseModel, Field, StrictBool, field_validator
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from ..sync import authorization as oauth
from . import digest

CALLBACK = oauth.MOBILE_CALLBACK
COOKIE = "__Host-stock-browser"
Nonce = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Registration(BaseModel, extra="forbid", frozen=True):
    origin: str
    client_id: str = Field(min_length=1, max_length=512)
    verify_only: StrictBool = False

    @field_validator("origin")
    @classmethod
    def https(cls, origin):
        return oauth.relay_origin(origin)

    @property
    def callback(self):
        return self.origin + CALLBACK


class RelayConfig(Registration):
    installations: frozenset[Hash] = Field(min_length=1, max_length=1024, repr=False)


class Start(BaseModel, extra="forbid"):
    state: Nonce
    challenge: Nonce
    claim_sha256: Hash
    client_id: str = Field(max_length=512)
    purpose: Literal["verify", "ledger"] = "ledger"


class Cancel(BaseModel, extra="forbid"):
    ticket: Nonce
    claim: Nonce = Field(repr=False)


class Collect(Cancel):
    phrase: str = Field(pattern=r"^[0-9]{8}$", repr=False)


@dataclass(repr=False)
class Flow:
    owner: str
    start: Start
    expires: float
    browser: str = ""
    code: str = ""
    phrase: str = ""
    failures: int = 0


def page(title, message, *, start=False, phrase=""):
    nonce = secrets.token_urlsafe(16)
    action = '<form method="post"><button>前往同花顺</button></form>' if start else ""
    if phrase:
        action = f"""<p id="phrase">核对授权 {escape(phrase)}</p>
<button id="copy" hidden>复制整条指令</button>
<small role="status">长按上方整行，选择「复制」。</small>
<script nonce="{nonce}">
const button = document.getElementById("copy");
const statusLine = document.querySelector('[role="status"]');
if (navigator.clipboard && navigator.clipboard.writeText) {{
  button.hidden = false;
  statusLine.textContent = "";
  button.onclick = async () => {{
    try {{
      await navigator.clipboard.writeText(document.getElementById("phrase").textContent);
      statusLine.textContent = "已复制";
    }} catch {{
      statusLine.textContent = "未能复制，请长按上方整行复制。";
    }}
  }};
}}
</script>"""
    response = HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · Stock-Copilot</title>
<style nonce="{nonce}">
*{{box-sizing:border-box}}body{{margin:0;background:#f4f7f4;color:#123b31;font:16px/1.6 "PingFang SC","Microsoft YaHei",sans-serif}}
main{{max-width:460px;margin:auto;padding:clamp(24px,8vh,80px) 16px}}header{{font-size:15px;font-weight:700;color:#136550}}
article{{margin:20px 0 16px;background:white;padding:24px 20px;border:1px solid #dae6e1;border-radius:18px}}
h1{{font-size:23px;line-height:1.35;margin:0 0 12px}}p{{margin:0;color:#415d56}}
button{{margin-top:20px;padding:14px;border:0;border-radius:12px;background:#08644e;color:white;
width:100%;font:inherit;font-size:17px;font-weight:600;cursor:pointer}}
button+button{{margin-top:10px;background:#edf3f0;color:#24463e}}
#phrase{{margin-top:20px;padding:14px 0;border-block:1px dashed #abc8bc;color:#123b31;text-align:center;
font-size:21px;font-weight:600;font-variant-numeric:tabular-nums;user-select:all;-webkit-user-select:all}}
small{{display:block;color:#526b64;font-size:14px}}small[role]{{text-align:center;color:#08644e;margin-top:10px}}
</style><main><header>Stock-Copilot · 投资账本</header>
<article><h1>{escape(title)}</h1><p>{escape(message)}</p>{action}</article>
<small>仅限本人操作，请勿转发。不要在聊天中发送密码、短信验证码或网页地址。</small></main></html>""")
    script = f"script-src 'nonce-{nonce}'; " if phrase else ""
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; style-src 'nonce-{nonce}'; {script}frame-ancestors 'none'; base-uri 'none'; "
        f"form-action 'self' {oauth.ORIGIN}")
    return response


def create_relay(config: RelayConfig):
    # One event loop. No await between a state check and its mutation. Restart drops every flow.
    flows: dict[str, Flow] = {}
    starts: dict[str, int] = {}
    # A phone may still display a phrase after the corresponding DM cancelled or collected it.
    displayed: set[str] = set()

    def lookup(ticket):
        flow = flows.get(ticket)
        if flow and flow.expires > time.monotonic():
            return flow
        flows.pop(ticket, None)
        return None

    async def api(request):
        auth = request.headers.getlist("authorization")
        if ("origin" in request.headers or len(auth) != 1 or not auth[0].startswith("Bearer ")
                or len(auth[0][7:]) < 32 or digest(auth[0][7:]) not in config.installations):
            return JSONResponse({}, 401)
        owner = digest(auth[0][7:])
        model = {"/start": Start, "/collect": Collect, "/cancel": Cancel}[request.scope["path"]]
        try:
            data = model.model_validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        if isinstance(data, Start):
            if (data.purpose == "verify") != config.verify_only:
                return JSONResponse({}, 409)
            if data.client_id != config.client_id or any(f.start.state == data.state for f in flows.values()):
                return JSONResponse({}, 409)
            if (len(flows) >= 2048 or starts.get(owner, 0) >= 32
                    or sum(f.owner == owner for f in flows.values()) >= 32):
                return JSONResponse({}, 429)
            if owner not in starts:
                starts[owner] = 0
                asyncio.get_running_loop().call_later(60, starts.pop, owner, None)
            starts[owner] += 1
            ticket = secrets.token_urlsafe(32)
            flows[ticket] = Flow(owner, data, time.monotonic() + 300)
            asyncio.get_running_loop().call_later(300, flows.pop, ticket, None)
            return JSONResponse({"ticket": ticket})
        flow = lookup(data.ticket)
        if (not flow or flow.owner != owner
                or not secrets.compare_digest(flow.start.claim_sha256, digest(data.claim))):
            return JSONResponse({}, 404)
        if isinstance(data, Collect):
            if not flow.code:
                return JSONResponse({}, 409)
            if not secrets.compare_digest(flow.phrase, data.phrase):
                flow.failures += 1
                if flow.failures >= 5:
                    flows.pop(data.ticket)
                return JSONResponse({}, 403)
        flows.pop(data.ticket)
        if isinstance(data, Collect):
            return JSONResponse({"state": flow.start.state, "code": flow.code})
        return JSONResponse({})

    async def mobile(request):
        if request.method == "HEAD":
            return JSONResponse({}, 405)
        invalid = RedirectResponse("/failed", 303)
        if request.scope["path"] == "/failed":
            return page("授权未完成", "已取消或链接失效。如需重试，回原微信私聊先发「取消账本」，再发「授权账本」。")
        if request.scope["path"] == "/open":
            ticket = request.query_params.get("ticket", "")
            flow = lookup(ticket)
            if not flow or flow.browser:
                return invalid
            if request.method == "GET":
                if config.verify_only:
                    return page("验证同花顺授权", "本次会真实登录并申请只读权限。助理只验证授权，不查询或保存账本。", start=True)
                return page("连接同花顺账本", "请仅在刚发送「授权账本」后继续。只读查询账户、持仓和当日流水，不会下单。回微信确认后才保存。", start=True)
            if request.headers.getlist("origin") != [config.origin]:
                denied = page("无法确认网页来源", "请回原微信私聊，重新打开助理发来的链接。不要从转发消息进入。")
                denied.status_code = 403
                return denied
            browser = secrets.token_urlsafe(32)
            flow.browser = digest(browser)
            target = oauth.authorization_url(config.client_id, config.callback, flow.start.state, flow.start.challenge)
            response = RedirectResponse(target, 303)
            response.set_cookie(COOKIE, ticket + "." + browser, max_age=300, secure=True,
                                httponly=True, samesite="lax", path="/")
            return response

        ticket, _, browser = request.cookies.get(COOKIE, "").partition(".")
        flow = lookup(ticket)
        if not flow or not browser or not secrets.compare_digest(flow.browser, digest(browser)):
            return invalid
        if request.scope["path"] == "/done":
            if not flow.phrase:
                return invalid
            if config.verify_only:
                return page("回微信完成验证", "复制下方指令，回原微信私聊粘贴发送。本次不查询或保存账本。", phrase=flow.phrase)
            return page("回微信发送核对指令", "复制下方指令，回原微信私聊粘贴发送。核对账户后才保存。", phrase=flow.phrase)
        query = request.query_params
        if (flow.code or query.get("state") != flow.start.state or
                query.get("iss", oauth.ORIGIN + "/") != oauth.ORIGIN + "/"):
            return invalid
        code = query.get("code", "")
        if "error" in query or not re.fullmatch(r"[!-~]{1,4096}", code):
            flows.pop(ticket)
            return invalid
        for _ in range(3):
            phrase = f"{secrets.randbelow(10**8):08d}"
            if phrase not in displayed and len(displayed) < 4096:
                displayed.add(phrase)
                asyncio.get_running_loop().call_later(300, displayed.discard, phrase)
                flow.code, flow.phrase = code, phrase
                return RedirectResponse("/done", 303)
        flows.pop(ticket)
        return invalid

    async def guard(request, call_next):
        path = request.scope["path"]
        if request.headers.getlist("host") != [urlsplit(config.origin).netloc]:
            response = JSONResponse({}, 400)
        elif len(request.query_params.multi_items()) != len(request.query_params):
            response = RedirectResponse("/failed", 303) if path == CALLBACK else JSONResponse({}, 400)
        else:
            response = await call_next(request)
        form = path == "/open" and request.method == "GET" and response.status_code == 200
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "strict-origin" if form else "no-referrer",
                                 "X-Frame-Options": "DENY"})
        return response

    app = Starlette(routes=[
        *(Route(p, api, methods=["POST"]) for p in ("/start", "/cancel", "/collect")),
        Route("/open", mobile, methods=["GET", "POST"]),
        Route(CALLBACK, mobile, methods=["GET"]),
        Route("/done", mobile, methods=["GET"]),
        Route("/failed", mobile, methods=["GET"]),
    ])
    app.router.redirect_slashes = False
    app.add_middleware(BaseHTTPMiddleware, dispatch=guard)
    return RequestBodyLimitMiddleware(app, max_body_size=4096)


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description="同花顺手机回调服务，仅部署在独立 HTTPS 反向代理之后")
    parser.add_argument("config", type=Path)
    parser.add_argument("--port", type=int, default=8190)
    args = parser.parse_args()
    try:
        config = RelayConfig.model_validate_json(args.config.read_bytes())
    except (OSError, ValueError):
        parser.error("无法读取回调服务配置，请检查 HTTPS 域名、客户端和安装凭证摘要")
    uvicorn.run(create_relay(config), host="127.0.0.1", port=args.port, access_log=False,
                proxy_headers=False, ws="none")


if __name__ == "__main__":
    main()
