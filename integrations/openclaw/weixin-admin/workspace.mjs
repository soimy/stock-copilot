// Tool definitions come from the same registry as CLI and MCP. Proofs stay in the host.
import {readFileSync} from "node:fs";
import {acceptedContact, investorReply, workspaceCall} from "./investor.mjs";
import {registerWatch, retireWatch, saveWatch} from "./watch.mjs";
import {createOnboarding} from "./onboarding.mjs";

const channel = "openclaw-weixin";
const response = data => ({content:[{type:"text",text:JSON.stringify(data)}],details:{}});
const unavailable = () => response({error:"当前私聊的投资工具不可用，请核对连接状态。"});
const brokerSteps = new Set(["connect","phone","sync","card","undelivered"]);
const actions = {enable:["watch_enable"],disable:["watch_disable"],connect:["connect_workspace","connect_broker"],connect_workspace:["connect_workspace"],
  disconnect:["disconnect_workspace"],review_accounts:["review_accounts"]};

function allowed(cfg, account) {
  const plugin=cfg?.plugins?.entries?.["stock-weixin-admin"];
  return cfg?.gateway?.bind === "loopback" && cfg.session?.dmScope === "per-account-channel-peer" &&
    cfg.channels?.[channel]?.enabled === true && plugin?.enabled === true && plugin.config?.workspace === true &&
    cfg.bindings?.some(b => b.type === "route" && b.agentId === "stock-copilot" &&
      b.match?.channel === channel && b.match.accountId === account && !b.match.peer);
}

export function registerWorkspace(api, readFile) {
  const registry = JSON.parse(readFileSync(new URL("./workspace-tools.json", import.meta.url),"utf8"));
  const onboard = createOnboarding();
  registerWatch(api,readFile,allowed);

  async function interaction(ctx, config, current, enroll=false) {
    async function resolve(create) {
      current?.();
      if (!allowed(config(),ctx.AccountId)) throw Error("Unverified channel");
      const route = await acceptedContact(ctx,readFile(),api.runtime,create);
      current?.();
      if (!route) throw Error("Unverified requester");
      return route;
    }
    const pin = await resolve(enroll);
    async function check() {
      const now = await resolve(false);
      if (now.name !== pin.name || now.secret !== pin.secret || now.port !== pin.port ||
          now.enrollment !== pin.enrollment) throw Error("Requester changed");
      return config();
    }
    const request = async (Body,purpose) => {
      const reply = await investorReply({...ctx,Body},pin,await check(),purpose);
      if (reply.retiredWatch) retireWatch(api.pluginConfig.investorFile,reply.retiredWatch);
      const cfg = await check();
      if (reply.watchGrant) {
        if (ctx.Body.trim() !== "确认" || !Body.startsWith("确认盯盘 ")) throw Error("Unexpected grant");
        await saveWatch(api.pluginConfig.investorFile,ctx,pin,cfg,reply);
        return {text:reply.text};
      }
      return reply;
    };
    const deliver = async (text,live) => {
      const adapter = await api.runtime.channel.outbound.loadAdapter(channel);
      const cfg = await check();
      if (!live()) return false;
      const sent = await adapter.sendText({cfg,accountId:ctx.AccountId,to:ctx.From,text});
      return sent?.channel === channel && !!sent.messageId;
    };
    const pending = () => onboard.pending(ctx,pin);
    const run = async (action, data) => {
      const before = pending();
      const reply = await onboard(ctx,pin,request,deliver,action);
      const cancel = action === "cancel" || ctx.Body.trim() === "取消";
      if (action === "cancel_broker" ||
          (cancel && brokerSteps.has(before?.step) && before.purpose !== "workspace_only")) {
        if (!data?.broker_prompt_deferred) {
          const saved = await workspaceCall(ctx,pin,await check(),"copilot_connection",{action:"defer"});
          if (!saved.broker_prompt_deferred) throw Error("Preference not saved");
          if (data) data.broker_prompt_deferred = true;
        }
        return reply + "需要时可再申请接入投资账本。";
      }
      return reply;
    };
    return {pin,check,run,pending:()=>pending()?.step};
  }

  api.registerTool(host => {
    const {agentAccountId:account, deliveryContext:dm} = host;
    const sender = dm?.to;
    if (host.agentId !== "stock-copilot" || host.messageChannel !== channel || host.backgroundRun ||
        typeof account !== "string" || typeof sender !== "string" || dm.accountId !== account ||
        dm.channel !== channel || dm.threadId != null ||
        (host.requesterSenderId != null && host.requesterSenderId !== sender) ||
        host.sessionKey !== ("agent:stock-copilot:"+channel+":"+account+":direct:"+sender).toLowerCase()) return null;
    return registry.map(tool=>({...tool,label:tool.name,async execute(_id,args) {
      try {
        const ctx = {AccountId:account,From:sender,Provider:channel,MessageSidFull:crypto.randomUUID(),
          Timestamp:Date.now(),Body:""};
        const automation = tool.name === "copilot_watch_automation";
        const connection = automation || tool.name === "copilot_connection";
        const action = connection ? args.action ?? "status" : undefined;
        if (connection && (Object.keys(args).some(k=>k!=="action") ||
            !tool.parameters.properties.action.enum.includes(action))) return unavailable();
        const flow = await interaction(ctx,()=>host.getRuntimeConfig?.(),()=>host.assertInvocationCurrent?.(),
          action === "connect" || action === "connect_workspace");
        const pending = flow.pending();
        if (connection && pending && !["cancel","defer"].includes(action) && !(automation && action === "status"))
          return response({state:"pending",step:pending,host_action:null});
        const data = await workspaceCall(ctx,flow.pin,host.getRuntimeConfig(),tool.name,args);
        await flow.check();
        if (action === "defer" || action === "cancel") {
          const ledger = brokerSteps.has(pending);
          const remote = !pending && ["waiting_for_broker","checking","confirm_accounts"].includes(data.state);
          if (ledger || remote || (action === "cancel" && ["change","unlink","watch"].includes(pending))) {
            const text = await flow.run(remote ? "cancel_broker" : "cancel", data);
            return response({...data,host_action:null,interaction:"cancel_requested",text});
          }
          return response({...data, host_action:null});
        }
        if (connection && data.host_action) {
          if (!actions[action]?.includes(data.host_action)) return unavailable();
          await flow.run(action === "connect_workspace" ? "workspace_only" : data.host_action);
          const step = flow.pending();
          if (!step || step === "busy") return unavailable();
          return response({state:"pending",step,interaction:"prompt_sent"});
        }
        return response(data);
      } catch {
        return unavailable();
      }
    }}));
  }, {names:registry.map(t=>t.name),optional:true});

  return (ctx,cfg)=>interaction(ctx,()=>cfg);
}
