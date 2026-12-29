// The issuer accepts consent from the original verified DM. No OAuth URL enters chat.
import {createHash} from "node:crypto";
import {pathToFileURL} from "node:url";
import {pairedSender} from "../weixin.mjs";

const ledgerCommand = /^(?:初始化进度|继续初始化|账本进度|授权账本|核对授权 [0-9]{8}|(?:确认账本|账户不符) [a-f0-9]{12}|取消账本)$/u;

async function post(url, headers, data, timeout=10000) {
  const response = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json", ...headers},
    body:JSON.stringify(data), redirect:"error", signal:AbortSignal.timeout(timeout)});
  if (!response.ok) throw Object.assign(Error("Investor service unavailable"), {status:response.status});
  return response.json();
}

// The channel accepts some legacy accounts without a sender list. Never enroll those implicitly.
export async function acceptedContact(ctx, file, runtime, enroll=false) {
  const {contacts, port, gatewayPort, identityModule, oauthModule} = file;
  const {AccountId:account, From:sender} = ctx;
  if (!contacts || !Number.isInteger(port) ||
      typeof contacts.secret !== "string" || contacts.secret.length < 32 ||
      !await pairedSender(account, sender, contacts.accountsModule, runtime)) return;
  const hash = value => createHash("sha256").update(value).digest("hex");
  const common = {port,gatewayPort,identityModule,oauthModule,enrollment:contacts.secret};
  if (hash(account) === file.accountHash && hash(sender) === file.senderHash)
    return {...common,secret:file.secret,name:"stock-workspace"};
  const slots = contacts.channels;
  if (!Array.isArray(slots) || !slots.length || slots.length > 31 ||
      slots.some(r => !/^stock-workspace-[a-z0-9-]+$/.test(r.name) || typeof r.secret !== "string" || r.secret.length < 32) ||
      new Set(slots.map(r => r.name)).size !== slots.length ||
      new Set([file.secret,contacts.secret,...slots.map(r => r.secret)]).size !== slots.length + 2) return;
  const {bridge} = await post("http://127.0.0.1:"+port+"/weixin/contact"+(enroll ? "" : "?lookup=workspace"),
    {Authorization:"Bearer "+contacts.secret}, {account,sender});
  if (!bridge && !enroll) return common;
  const match = slots.find(r => hash(r.secret) === bridge);
  if (match) return {...common,secret:match.secret,name:match.name};
}

function settings(pin,cfg) {
  const name = pin.name, server = cfg.mcp?.servers?.[name];
  const origin = "http://127.0.0.1:" + pin.port;
  const redirectUrl = "http://127.0.0.1:" + pin.gatewayPort + "/oauth/mcp/callback";
  const proof = server?.headers?.["X-Stock-Transport"];
  if (!Number.isInteger(pin.port) || !Number.isInteger(pin.gatewayPort) ||
      cfg.gateway.publicOrigin + "/oauth/mcp/callback" !== redirectUrl ||
      server?.url !== origin + "/mcp" || server.enabled === false || server.auth !== "oauth" || server.oauth?.identity !== "per-requester" ||
      typeof proof !== "string" || proof.length < 32 || typeof pin.secret !== "string" || pin.secret.length < 32 ||
      server.oauth.scope !== "workspace") throw Error("Invalid investor settings");
  const headers = {"X-Stock-Transport":proof};
  return {server,origin,redirectUrl,headers};
}

async function requester(ctx,pin,server) {
  // Pinned OpenClaw distribution exports. Never fall back to the shared operator identity.
  const {requesterMcpOAuthIdentity} = await import(pathToFileURL(pin.identityModule).href);
  const oauth = await import(pathToFileURL(pin.oauthModule).href);
  const identity = requesterMcpOAuthIdentity(pin.name, server.url, {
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
  if (pin.name) {
    const target = settings(pin,cfg);
    const auth = await requester(ctx,pin,target.server);
    try {
      const {data} = await invoke({...target,...auth},name,args);
      if (data) return data;
    } catch (error) {
      if (error.constructor.name !== "McpOAuthDiagnosticError") throw error;
    }
  }
  if (!["copilot_connection","copilot_get_flash","copilot_get_stock_dossiers",
        "copilot_get_intraday_pulse","copilot_web_search","copilot_fetch_url"].includes(name)) {
    name = "copilot_connection";
    args = {};
  }
  return post("http://127.0.0.1:"+pin.port+"/weixin/public", {Authorization:"Bearer "+pin.enrollment},
    {account:ctx.AccountId,sender:ctx.From,name,arguments:args},120000);
}

export function watchBinding(pin,cfg) {
  const {origin,headers,redirectUrl} = settings(pin,cfg);
  return createHash("sha256").update(JSON.stringify([origin,redirectUrl,pin.name,pin.secret,
    headers["X-Stock-Transport"]])).digest("hex");
}

export function watchCall(job,pin,cfg,operation,args={}) {
  if (watchBinding(pin,cfg) !== job.binding) throw Error("Watch route changed");
  const {origin,headers} = settings(pin,cfg);
  return post(origin + "/weixin/watch", {...headers,Authorization:"Bearer " + job.token},
    {...args,account:job.account,sender:job.sender,operation},120000);
}

export async function investorReply(ctx, pin, cfg, purpose="workspace") {
  const {server,origin,redirectUrl,headers} = settings(pin,cfg);
  if (ctx.Body.length > 256) throw Error("Invalid command");
  const command = {kind:"direct", account:ctx.AccountId, sender:ctx.From, event:ctx.MessageSidFull,
    timestamp:Math.floor(ctx.Timestamp / 1000), text:ctx.Body.trim()};
  const bridge = {Authorization:"Bearer " + pin.secret};
  bridge["X-Stock-Guided"]="1";
  const protectedCommand = ledgerCommand.test(command.text) ||
    /^(?:开启盯盘$|关闭盯盘$|取消盯盘$|确认盯盘 )/.test(command.text) || /^(?:核对变更$|取消变更$|确认变更 )/.test(command.text);
  const result = protectedCommand ? {} : await post(origin + "/weixin", bridge, command);
  if (result.text) return result;
  const {oauth,identity} = await requester(ctx,pin,server);
  if (result.connect) {
    const auth = await oauth.startMcpOAuthAuthorization(identity, {url:server.url, headers, oauth:server.oauth}, {redirectUrl});
    if (auth.status === "redirect") {
      const url = new URL(auth.authorizationUrl);
      if (url.searchParams.get("scope") !== "workspace" ||
          url.origin !== origin || url.pathname !== "/authorize" || url.username || url.password ||
          url.searchParams.get("redirect_uri") !== redirectUrl || url.searchParams.get("resource") !== server.url ||
          url.searchParams.get("code_challenge_method") !== "S256") throw Error("Unexpected authorization URL");
      const response = await fetch(url, {redirect:"manual", signal:AbortSignal.timeout(8000)});
      const next = new URL(response.headers.get("location"));
      if (![302,303,307].includes(response.status) || next.origin !== origin || next.username ||
          next.password || next.hash || next.pathname !== "/consent" ||
          !/^\?flow=[A-Za-z0-9_-]{43}$/.test(next.search)) throw Error("Invalid consent");
      const consent = await post(next.href, {...bridge,"X-Stock-Attempt":result.connect}, {});
      if (!consent.connectAction) throw Error("Unsupported consent");
      return consent;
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
  if (!status.workspace_access) throw Error("Workspace unavailable");
  if (!protectedCommand) {
    if (status.ready) return {text:"已连接工作区，可沿用已有账本和投资记忆。查询持仓时再核实同步结果。"};
    if (purpose === "workspace_only" || status.broker_available === false ||
        !["needs_broker","needs_reauthorization"].includes(status.connection_state))
      return {text:"已连接独立工作区。可以使用投资记忆和盯盘计划。需要时再申请接入投资账本。"};
    command.event = createHash("sha256").update("mobile:"+command.event).digest("hex");
    command.text = "授权账本";
  }
  const access = createHash("sha256").update(token).digest("hex");
  return post(origin + "/weixin", {...bridge, "X-Stock-Access-SHA256":access}, command, 120000);
}
