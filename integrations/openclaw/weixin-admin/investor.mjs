// The Tencent channel does not render MCP login buttons. Keep login on the owner's Mac.
import {execFileSync} from "node:child_process";
import {pathToFileURL} from "node:url";

export const investorCommand = /^(投资接入|初始化进度|继续初始化|取消连接|解绑|确认解绑|确认连接|授权账本|确认账本|账户不符)/u;

async function post(url, headers, data) {
  const response = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json", ...headers},
    body:JSON.stringify(data), redirect:"error", signal:AbortSignal.timeout(10000)});
  if (!response.ok) throw Error("Investor service unavailable");
  return response.json();
}

export async function investorReply(ctx, pin, cfg) {
  const name = "stock-investor", server = cfg.mcp?.servers?.[name];
  const origin = "http://127.0.0.1:" + pin.port;
  const redirectUrl = "http://127.0.0.1:" + pin.gatewayPort + "/oauth/mcp/callback";
  const proof = server?.headers?.["X-Stock-Transport"];
  if (!Number.isInteger(pin.port) || !Number.isInteger(pin.gatewayPort) ||
      cfg.gateway.publicOrigin + "/oauth/mcp/callback" !== redirectUrl ||
      server?.url !== origin + "/mcp" || server.auth !== "oauth" || server.oauth?.identity !== "per-requester" ||
      typeof proof !== "string" || proof.length < 32 || typeof pin.secret !== "string" || pin.secret.length < 32 ||
      ctx.Body.length > 256) throw Error("Invalid investor settings");
  const headers = {"X-Stock-Transport":proof};
  const command = {kind:"direct", account:ctx.AccountId, sender:ctx.From, event:ctx.MessageSidFull,
    timestamp:Math.floor(ctx.Timestamp / 1000), text:ctx.Body.trim()};
  const result = await post(origin + "/weixin", {Authorization:"Bearer " + pin.secret}, command);
  if (result.text) return result.text;
  // Pinned OpenClaw distribution exports. Never fall back to the shared operator identity.
  const {requesterMcpOAuthIdentity} = await import(pathToFileURL(pin.identityModule).href);
  const oauth = await import(pathToFileURL(pin.oauthModule).href);
  const identity = requesterMcpOAuthIdentity(name, server.url, {
    messageChannel:ctx.Provider, agentAccountId:ctx.AccountId, requesterSenderId:ctx.From,
  });
  if (identity.principal !== "requester") throw Error("Missing requester");
  if (result.connect) {
    const auth = await oauth.startMcpOAuthAuthorization(identity, {url:server.url, headers, oauth:server.oauth}, {redirectUrl});
    if (auth.status === "redirect") {
      const url = new URL(auth.authorizationUrl);
      if (url.origin !== origin || url.pathname !== "/authorize" || url.username || url.password ||
          url.searchParams.get("redirect_uri") !== redirectUrl || url.searchParams.get("resource") !== server.url ||
          url.searchParams.get("code_challenge_method") !== "S256") throw Error("Unexpected authorization URL");
      execFileSync("/usr/bin/open", [url.href], {stdio:"ignore", timeout:5000});
      return "请在这台 Mac 的浏览器核对授权页，按页面提示在此私聊确认连接，再回到浏览器同意。完成后发「继续初始化」。";
    }
  }
  const token = await oauth.resolveMcpOAuthAccessToken({identity, config:server.oauth,
    fetchFn:(url, init) => {
      if (new URL(url).origin !== origin) throw Error("Unexpected issuer");
      const h = new Headers(init?.headers);
      h.set("X-Stock-Transport",proof);
      return fetch(url, {...init, headers:h, redirect:"error"});
    }});
  const rsp = await post(server.url, {...headers, Authorization:"Bearer " + token,
    Accept:"application/json, text/event-stream"}, {jsonrpc:"2.0", id:1, method:"tools/call",
      params:{name:"copilot_status",arguments:{}}});
  const status = rsp.result?.structuredContent;
  if (!status?.connected || status.mode !== "server" || status.environment !== "weixin") throw Error("Not verified");
  return status.text;
}
