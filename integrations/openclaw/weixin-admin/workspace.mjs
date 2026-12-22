// Tool definitions come from the deployed MCP registry. Only the host handles confirmations.
import {readFileSync} from "node:fs";
import {pairedSender} from "../weixin.mjs";
import {investorReply, workspaceCall} from "./investor.mjs";
import {allowed} from "./personal.mjs";
import {createOnboarding} from "./onboarding.mjs";

const channel = "openclaw-weixin";
const response = data => ({content:[{type:"text",text:JSON.stringify(data)}],details:{}});
const unavailable = () => response({error:"当前私聊的投资工具不可用，请核对连接状态。"});
const actions = {connect:["connect_workspace","connect_broker"],cancel:["cancel"],
  disconnect:["disconnect_workspace"],review_accounts:["review_accounts"]};

export function createWorkspace(api, owner) {
  const registry = JSON.parse(readFileSync(new URL("./workspace-tools.json", import.meta.url),"utf8"));
  const onboard = createOnboarding();
  const match = ctx => {
    const file = owner(ctx);
    if (file && file.contacts?.ownerPortfolio === true && file.contacts.ledger === false)
      return {...file,name:"stock-workspace"};
  };

  function interaction(ctx, config, current) {
    const pin = match(ctx);
    async function check() {
      current?.();
      const file = match(ctx), cfg = config();
      if (!file || file.secret !== pin.secret || file.port !== pin.port ||
          !allowed(cfg,ctx.AccountId) || !cfg.plugins.entries["stock-weixin-admin"].config.workspace ||
          !await pairedSender(ctx.AccountId,ctx.From,file.contacts.accountsModule,api.runtime))
        throw Error("Unverified requester");
      current?.();
      return cfg;
    }
    const request = async (Body,purpose) => {
      const reply = await investorReply({...ctx,Body},pin,await check(),true,purpose);
      await check();
      return reply;
    };
    const deliver = async (text,live) => {
      const adapter = await api.runtime.channel.outbound.loadAdapter(channel);
      const cfg = await check();
      if (!live()) return false;
      const sent = await adapter.sendText({cfg,accountId:ctx.AccountId,to:ctx.From,text});
      return sent?.channel === channel && !!sent.messageId;
    };
    return {pin,check,run:action=>onboard(ctx,pin,request,deliver,action)};
  }

  return {
    match,
    pending:onboard.pending,
    names:registry.map(t=>t.name),
    reply(ctx,cfg) {
      return interaction(ctx,()=>cfg).run();
    },
    tools(host,account,sender) {
      return registry.map(tool=>({...tool,label:tool.name,async execute(_id,args) {
        try {
          const ctx = {AccountId:account,From:sender,Provider:channel,MessageSidFull:crypto.randomUUID(),
            Timestamp:Date.now(),Body:""};
          const flow = interaction(ctx,()=>host.getRuntimeConfig?.(),()=>host.assertInvocationCurrent?.());
          const connection = tool.name === "copilot_connection";
          const cfg = await flow.check();
          if (connection) {
            if (Object.keys(args).some(k=>k!=="action") ||
                !tool.parameters.properties.action.enum.includes(args.action ?? "status")) return unavailable();
            const pending = onboard.pending(ctx,flow.pin);
            if (pending && args.action !== "cancel")
              return response({state:"pending",step:pending,host_action:null});
          }
          const data = await workspaceCall(ctx,flow.pin,cfg,tool.name,args);
          await flow.check();
          if (connection && data.host_action) {
            if (!actions[args.action]?.includes(data.host_action) || data.host_action === "connect_broker")
              return unavailable();
            await flow.run(data.host_action);
            const step = onboard.pending(ctx,flow.pin);
            if (args.action === "cancel") return response({state:data.state,interaction:"cancel_requested"});
            if (!step || step === "busy") return unavailable();
            return response({state:"pending",step,interaction:"prompt_sent"});
          }
          return response(data);
        } catch {
          return unavailable();
        }
      }}));
    },
  };
}
