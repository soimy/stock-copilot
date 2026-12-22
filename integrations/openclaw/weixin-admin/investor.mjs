// The issuer accepts consent from the original verified DM. No OAuth URL enters chat.
import {createHash} from "node:crypto";
import {pathToFileURL} from "node:url";
import {pairedSender} from "../weixin.mjs";

const ledgerCommand = /^(?:初始化进度|继续初始化|账本进度|授权账本|核对授权 [0-9]{8}|(?:确认账本|账户不符) [a-f0-9]{12}|取消账本)$/u;
export const portfolioCommand = /^(?:我的持仓|今日流水|同步账本|盘后复盘|开启账本分析|关闭账本分析)$/u;
export const memoryCommand = /^(?:开启记忆|我的记忆|关闭记忆|(?:偏好|关注|取消关注)(?: .*)?)$/u;
export const investorCommand = new RegExp(portfolioCommand.source + "|" + memoryCommand.source + "|" + ledgerCommand.source + "|^(?:投资接入|取消连接|解绑|确认解绑 [a-f0-9]{12}|确认连接 [a-f0-9]{8})$", "u");

async function post(url, headers, data, timeout=10000) {
  const response = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json", ...headers},
    body:JSON.stringify(data), redirect:"error", signal:AbortSignal.timeout(timeout)});
  if (!response.ok) throw Object.assign(Error("Investor service unavailable"), {status:response.status});
  return response.json();
}

// The channel accepts some legacy accounts without a sender list. Never enroll those implicitly.
export async function acceptedContact(ctx, file, runtime, lookup="") {
  const {contacts, port, gatewayPort, identityModule, oauthModule} = file;
  const {AccountId:account, From:sender} = ctx;
  if (!contacts || file.friends?.length || !Number.isInteger(port) ||
      typeof contacts.secret !== "string" || contacts.secret.length < 32 ||
      !await pairedSender(account, sender, contacts.accountsModule, runtime)) return;
  const slots = contacts.channels;
  if (!Array.isArray(slots) || !slots.length || slots.length > 31 ||
      slots.some(r => !/^stock-investor-[a-z0-9-]+$/.test(r.name) || typeof r.secret !== "string" || r.secret.length < 32) ||
      new Set(slots.map(r => r.name)).size !== slots.length ||
      new Set([file.secret,contacts.secret,...slots.map(r => r.secret)]).size !== slots.length + 2) return;
  const {bridge,epoch} = await post("http://127.0.0.1:"+port+"/weixin/contact"+(lookup ? "?lookup="+lookup : ""),
    {Authorization:"Bearer "+contacts.secret}, {account,sender}, lookup ? 1500 : 10000);
  if (lookup && !/^[0-9a-f]{24}$/.test(epoch ?? "")) return;
  const routes = lookup ? [...slots, {secret:file.secret,name:"stock-investor"}] : slots;
  const match = routes.find(r => createHash("sha256").update(r.secret).digest("hex") === bridge);
  if (match) return {port,gatewayPort,identityModule,oauthModule,secret:match.secret,name:match.name,...(lookup ? {epoch} : {})};
}

function settings(pin,cfg) {
  const name = pin.name ?? "stock-investor", server = cfg.mcp?.servers?.[name];
  const origin = "http://127.0.0.1:" + pin.port;
  const redirectUrl = "http://127.0.0.1:" + pin.gatewayPort + "/oauth/mcp/callback";
  const proof = server?.headers?.["X-Stock-Transport"];
  if (!Number.isInteger(pin.port) || !Number.isInteger(pin.gatewayPort) ||
      cfg.gateway.publicOrigin + "/oauth/mcp/callback" !== redirectUrl ||
      server?.url !== origin + "/mcp" || server.enabled === false || server.auth !== "oauth" || server.oauth?.identity !== "per-requester" ||
      typeof proof !== "string" || proof.length < 32 || typeof pin.secret !== "string" || pin.secret.length < 32 ||
      (name === "stock-workspace" && (server.oauth.scope !== "workspace" ||
        proof !== cfg.mcp.servers["stock-investor"]?.headers?.["X-Stock-Transport"]))) throw Error("Invalid investor settings");
  const headers = {"X-Stock-Transport":proof};
  return {server,origin,redirectUrl,headers};
}

async function requester(ctx,pin,server) {
  // Pinned OpenClaw distribution exports. Never fall back to the shared operator identity.
  const {requesterMcpOAuthIdentity} = await import(pathToFileURL(pin.identityModule).href);
  const oauth = await import(pathToFileURL(pin.oauthModule).href);
  const identity = requesterMcpOAuthIdentity(pin.name ?? "stock-investor", server.url, {
    messageChannel:ctx.Provider, agentAccountId:ctx.AccountId, requesterSenderId:ctx.From,
  });
  if (identity.principal !== "requester") throw Error("Missing requester");
  return {oauth,identity};
}

async function invoke({oauth,identity,server,headers,origin}, name, args) {
  const token = await oauth.resolveMcpOAuthAccessToken({identity, config:server.oauth,allowMissingToken:true,
    fetchFn:(url, init) => {
      if (new URL(url).origin !== origin) throw Error("Unexpected issuer");
      const h = new Headers(init?.headers);
      h.set("X-Stock-Transport",headers["X-Stock-Transport"]);
      return fetch(url, {...init, headers:h, redirect:"error"});
    }});
  if (!token) return {};
  const rsp = await post(server.url, {...headers, Authorization:"Bearer " + token,
    Accept:"application/json, text/event-stream"}, {jsonrpc:"2.0", id:1, method:"tools/call",
      params:{name,arguments:args}}, 120000).catch(async error=>{
    if (error.status !== 401 || server.oauth.scope !== "workspace") throw error;
    await oauth.recordMcpOAuthAuthorizationRequired({identity,rejectedAccessToken:token,scope:"workspace"});
  });
  if (!rsp) return {};
  if (rsp.result?.isError || !rsp.result?.structuredContent) throw Error("Tool call failed");
  return {token,data:rsp.result.structuredContent};
}

export async function workspaceCall(ctx,pin,cfg,name,args) {
  const target = settings(pin,cfg);
  const auth = await requester(ctx,pin,target.server);
  let data;
  try {
    ({data} = await invoke({...target,...auth},name,args));
  } catch (error) {
    if (name !== "copilot_connection" || error.constructor.name !== "McpOAuthDiagnosticError") throw error;
  }
  if (data) return data;
  const action = name === "copilot_connection" ? args.action : null;
  return {state:"needs_workspace",host_action:action === "connect" ? "connect_workspace" :
    action === "cancel" ? "cancel" : action === "disconnect" ? "disconnect_workspace" : null};
}

export async function investorReply(ctx, pin, cfg, guided=false, purpose="ledger") {
  const {server,origin,redirectUrl,headers} = settings(pin,cfg);
  if (ctx.Body.length > 256) throw Error("Invalid command");
  const command = {kind:"direct", account:ctx.AccountId, sender:ctx.From, event:ctx.MessageSidFull,
    timestamp:Math.floor(ctx.Timestamp / 1000), text:ctx.Body.trim()};
  const bridge = {Authorization:"Bearer " + pin.secret};
  if (guided) bridge["X-Stock-Guided"]="1";
  const portfolio = portfolioCommand.test(command.text) || /^(?:账本分析$|核对变更$|取消变更$|确认分析 |确认变更 )/.test(command.text);
  const protectedCommand = portfolio || ledgerCommand.test(command.text) || memoryCommand.test(command.text) ||
    /^(?:确认记忆|自动摘要) /.test(command.text);
  const result = protectedCommand ? {} : await post(origin + "/weixin", bridge, command);
  if (result.text) return guided && result.unlinkAction ? result : result.text;
  const {oauth,identity} = await requester(ctx,pin,server);
  if (result.connect) {
    const auth = await oauth.startMcpOAuthAuthorization(identity, {url:server.url, headers, oauth:server.oauth}, {redirectUrl});
    if (auth.status === "redirect") {
      const url = new URL(auth.authorizationUrl);
      if ((pin.name === "stock-workspace" && url.searchParams.get("scope") !== "workspace") ||
          url.origin !== origin || url.pathname !== "/authorize" || url.username || url.password ||
          url.searchParams.get("redirect_uri") !== redirectUrl || url.searchParams.get("resource") !== server.url ||
          url.searchParams.get("code_challenge_method") !== "S256") throw Error("Unexpected authorization URL");
      const response = await fetch(url, {redirect:"manual", signal:AbortSignal.timeout(8000)});
      const next = new URL(response.headers.get("location"));
      if (![302,303,307].includes(response.status) || next.origin !== origin || next.username ||
          next.password || next.hash || next.pathname !== "/consent" ||
          !/^\?flow=[A-Za-z0-9_-]{43}$/.test(next.search)) throw Error("Invalid consent");
      const consent = await post(next.href, {...bridge,"X-Stock-Attempt":result.connect}, {});
      if (guided && !consent.connectAction) throw Error("Unsupported consent");
      return guided ? consent : consent.text;
    }
  }
  if (result.callback) {
    const url = new URL(result.callback);
    if (url.origin + url.pathname !== redirectUrl || url.username || url.password || url.hash ||
        url.searchParams.get("iss") !== origin || !url.searchParams.get("state") ||
        !url.searchParams.get("code")) throw Error("Invalid callback");
    const callback = await fetch(url, {redirect:"error", signal:AbortSignal.timeout(20000)});
    if (callback.status !== 200) throw Error("Connection failed");
  }
  const {token, data:status} = await invoke({oauth,identity,server,headers,origin}, "copilot_status", {});
  if (!status?.connected || status.mode !== "server" || status.environment !== "weixin") throw Error("Not verified");
  if (!protectedCommand) {
    if (!guided || !(result.callback || result.connected || result.connect)) return status.text;
    if (purpose === "workspace") {
      if (!status.workspace_access) throw Error("Workspace unavailable");
      if (status.ready) return {text:"已连接原工作区。账本与投资记忆已就绪，可直接提问。"};
      if (status.connection_state !== "needs_broker") return {text:status.text};
    }
    // Starting the phone flow is a second, idempotent operation on this same verified DM.
    command.event = createHash("sha256").update("mobile:"+command.event).digest("hex");
    command.text = purpose === "memory" ? "开启记忆" : "授权账本";
  }
  const access = createHash("sha256").update(token).digest("hex");
  const reply = await post(origin + "/weixin", {...bridge, "X-Stock-Access-SHA256":access}, command,
    guided && (portfolio || command.text.startsWith("核对授权 ")) ? 120000 : 10000);
  return guided ? reply : reply.text;
}
