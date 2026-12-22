// Never send an administrative command to the ordinary chat model.
import {createHash} from "node:crypto";
import {readFileSync, lstatSync} from "node:fs";
import {isAbsolute} from "node:path";
import {createWeixinInvites, pairedSender, verifiedDirect} from "../weixin.mjs";
import {acceptedContact, investorCommand, investorReply, memoryCommand, portfolioCommand} from "./investor.mjs";
import {registerPersonal} from "./personal.mjs";
import {createWorkspace} from "./workspace.mjs";
import {createPhoneDrill, drillCommand} from "./drill.mjs";
import {createOnboarding, onboardingCommand} from "./onboarding.mjs";

const digest = value => createHash("sha256").update(value).digest("hex");
// Pasted browser URLs must never be forwarded to the model or a bridge.
const sensitiveUrl = /(?:\/broker\/oauth\/callback|\/open\?ticket=|[?&#](?:access_token|refresh_token|code_verifier|state)=)/iu;
const approvalText = /核对词|(?:通过|拒绝|停用|撤回|申请号)[\s:：「“]*[a-f0-9]{12}|[a-f0-9]{12}[^a-f0-9]+[a-f0-9]{8}/iu;
const sensitiveText = /(?:核对授权|确认账本|账户不符|确认解绑|确认连接)[\s:：「“]*[0-9a-f]{4,}|同花顺 · 快照|项持仓 · 券商更新|^(?:核对授权|确认账本|账户不符|确认解绑|确认连接)/iu;
const sensitive = text => approvalText.test(text) || sensitiveText.test(text) || /核对演练|演练核对/u.test(text);
const enabled = new Set(["管理员接入", "管理员状态", "待处理", "如何邀请"]);
// Keep approval codes out of chat even if the user mistypes the reference or spacing.
const reserved = /^(邀请|重发|取消邀请|通过|拒绝|停用)(?:$|.*[a-f0-9]{8})/isu;

const decision = /^(?:通过 [a-f0-9]{12} [a-f0-9]{8}|(?:拒绝|停用|取消邀请) [a-f0-9]{12})$/u;

function route(config, investor, ctx) {
  const account = digest(ctx.AccountId), sender = digest(ctx.From);
  if (!investor) return account === config.accountHash && sender === config.senderHash ? config : undefined;
  const friends = config.friends ?? [];
  if (!Array.isArray(friends) || friends.length > 31) throw Error("Invalid investor routes");
  const routes = [config, ...friends];
  for (const field of ["accountHash", "senderHash", "secret"])
    if (new Set(routes.map(r => r[field])).size !== routes.length) throw Error("Ambiguous route");
  const match = routes.find(r => r.accountHash === account && r.senderHash === sender);
  if (!match) return;
  const name = match === config ? "stock-investor" : "stock-investor-" + digest(account + sender).slice(0,12);
  const {port, gatewayPort, identityModule, oauthModule} = config;
  return {port, gatewayPort, identityModule, oauthModule, secret:match.secret, name};
}

function load(file) {
  if (!isAbsolute(file)) throw Error("Invalid bridge path");
  const stat = lstatSync(file);
  if (!stat.isFile() || stat.uid !== process.getuid() || stat.mode & 0o077) throw Error("Private bridge file required");
  const config = JSON.parse(readFileSync(file, "utf8"));
  const {ownerPortfolio, ledger} = config.contacts ?? {};
  if (ownerPortfolio !== undefined && (typeof ownerPortfolio !== "boolean" || (ownerPortfolio && ledger !== false)))
    throw Error("Invalid owner portfolio settings");
  return config;
}

function portfolioAllowed(file, ctx) {
  return file.contacts?.ledger === true ||
    (file.contacts?.ownerPortfolio === true && route(file,true,ctx)?.name === "stock-investor");
}

export default {
  id: "stock-weixin-admin",
  name: "Stock-Copilot Weixin administrator",
  register(api) {
    const readInvestor = () => load(api.pluginConfig.investorFile);
    const workspace = api.pluginConfig?.personal === true && api.pluginConfig.workspace === true &&
      createWorkspace(api, ctx => {
        const file = readInvestor();
        if (route(file,true,ctx)?.name === "stock-investor") return file;
      });
    const personal = api.pluginConfig?.personal === true &&
      registerPersonal(api, readInvestor, portfolioAllowed, workspace || undefined);
    const rehearse = createPhoneDrill();
    const onboard = createOnboarding();
    api.on("reply_dispatch", async (event, host) => {
      const ctx = event.ctx;
      if (ctx.Provider !== "openclaw-weixin") return;
      const body = typeof ctx.Body === "string" ? ctx.Body.trim() : "";
      const investor = investorCommand.test(body) || onboardingCommand.test(body);
      const drill = drillCommand.test(body);
      const plain = !event.inboundAudio && !ctx.MediaPath && !ctx.MediaUrl && !ctx.ReplyToId &&
        !ctx.ReplyToBody && !ctx.ReplyToQuoteText && !ctx.ReplyToIsQuote &&
        !ctx.ForwardedFrom && event.sendPolicy === "allow";
      const ordinary = !investor && !drill && !enabled.has(body) && !reserved.test(body);
      const internal = /^(?:自动摘要|确认记忆|确认分析|确认变更|取消变更|账本分析$)/u.test(body);
      const reply = text => {
        const queuedFinal = event.sendPolicy === "allow" && host.dispatcher.sendFinalReply({text});
        return {handled: true, queuedFinal, counts: host.dispatcher.getQueuedCounts()};
      };
      if (internal) return reply("请在原私聊直接回复「确认」或「取消」。");
      const quoted = [ctx.ReplyToBody, ctx.ReplyToQuoteText].filter(t => typeof t === "string");
      if ([body, ...quoted].some(t => sensitiveUrl.test(t)))
        return reply("请勿发送浏览器地址。点助理发来的链接，完成后从结果页复制整条指令，发回原私聊。");
      if ([body, ...quoted].some(t => /^[0-9０-９]{8}$/u.test(t.trim())))
        return reply("请勿单发数字或短信验证码。请从结果页复制整条指令，发回原私聊。查日期请写明问题。");
      if ((!investor && !drill && !reserved.test(body) && sensitive(body)) || quoted.some(sensitive))
        return reply("请勿转发核验内容。如需确认，请在原私聊单独发送完整指令，不要引用其他消息。");
      if (workspace && ctx.AccountId && ctx.From && (ordinary || investor)) {
        try {
          const pin = workspace.match(ctx);
          if (pin) {
            if (!verifiedDirect(ctx) || Math.abs(ctx.Timestamp-Date.now()) > 60000)
              return reply("无法验证原微信私聊或消息已过期。");
            if (sensitive(body)) return reply("请勿发送核验内容。请在原私聊直接回复「确认」或「取消」。");
            if (body !== "确认" && body !== "取消") return;
            if (!plain) return reply("请在原私聊单独回复，勿引用或转发。");
            if (!workspace.pending(ctx,pin)) return;
            const notice = await workspace.reply(ctx,host.cfg);
            return notice === undefined ? {handled:true,queuedFinal:false,counts:host.dispatcher.getQueuedCounts()} : reply(notice);
          }
        } catch {
          return reply("无法核实投资连接，请稍后重试。");
        }
      }
      if (personal) await personal(ctx,host.cfg,event.runId,ordinary && plain);
      if (ordinary) return;
      let text = "仅限已登记的微信私聊。";
      try {
        // The pilot is opt-in for the original investor pair only, never friend routes.
        const file = load(investor || drill ? api.pluginConfig.investorFile : api.pluginConfig.bridgeFile);
        const known = route(file, investor, ctx);
        if (onboardingCommand.test(body) && !file.contacts) return;
        if ((known || (investor && file.contacts)) &&
            plain &&
            host.cfg.session?.dmScope === "per-account-channel-peer" && host.cfg.gateway?.bind === "loopback") {
          if (portfolioCommand.test(body) && (!personal || !portfolioAllowed(file,ctx)))
            return reply("账本分析暂未开放。");
          if (file.contacts?.ledger === false && /^(?:授权账本|账本授权|准备好了|继续初始化|核对授权)/u.test(body))
            return reply("新账本授权暂未开放。可直接查行情，或发「投资接入」开启投资记忆。");
          if (personal && known && investor && !await pairedSender(ctx.AccountId,ctx.From,file.contacts?.accountsModule,api.runtime))
            return reply("无法验证原微信私聊。");
          const config = known ?? (verifiedDirect(ctx) && Math.abs(ctx.Timestamp-Date.now()) <= 60000 &&
            await acceptedContact(ctx, file, api.runtime));
          if (!verifiedDirect(ctx)) {
            text = "无法验证原微信私聊。";
          } else if (!config) {
            text = "仅限已添加股票助理的微信好友。";
          } else if (drill) {
            text = await rehearse(ctx, config, load(api.pluginConfig.investorFile + ".drill.json"));
          } else if (investor && file.contacts) {
            if (Math.abs(ctx.Timestamp-Date.now()) > 60000) return reply("消息已过期，请重新发送。");
            if (!personal && memoryCommand.test(body)) return reply("投资记忆暂未开放。");
            const authorized = async portfolio => {
              const latest = load(api.pluginConfig.investorFile);
              if (!latest.contacts || latest.contacts.ledger !== file.contacts.ledger ||
                  latest.contacts.ownerPortfolio !== file.contacts.ownerPortfolio ||
                  (portfolio && (!personal || !portfolioAllowed(latest,ctx)))) return false;
              const owner = route(latest,true,ctx);
              if (owner && personal && !await pairedSender(ctx.AccountId,ctx.From,latest.contacts.accountsModule,api.runtime))
                return false;
              const destination = owner ?? await acceptedContact(ctx,latest,api.runtime);
              return destination?.secret === config.secret && destination.name === config.name;
            };
            const request = async (command,purpose) => {
              const portfolio = purpose === "portfolio" || portfolioCommand.test(command);
              const changed = {text:"连接或授权已变更，请重新发起。"};
              if (portfolio && !await authorized(true)) return changed;
              if (file.contacts.ledger === false && (purpose === "ledger" || /^(?:确认账本|核对授权)/u.test(command))) return changed;
              const result = await investorReply({...ctx,Body:command}, config, host.cfg, true, purpose);
              if (portfolio && !await authorized(true)) return changed;
              return result;
            };
            const deliver = async (message, live) => {
              const adapter = await api.runtime.channel.outbound.loadAdapter("openclaw-weixin");
              if (!live() || !await authorized(false) || !live()) return false;
              const sent = await adapter.sendText({cfg:host.cfg, accountId:ctx.AccountId, to:ctx.From, text:message});
              return sent?.channel === "openclaw-weixin" && !!sent.messageId;
            };
            text = await onboard(!personal && body === "投资接入" ? {...ctx,Body:"授权账本"} : ctx, config, request, deliver);
            if (text === undefined) return {handled:true,queuedFinal:false,counts:host.dispatcher.getQueuedCounts()};
          } else if (investor) {
            text = await investorReply(ctx, config, host.cfg);
          } else if ((body === "邀请" || body === "如何邀请") && api.pluginConfig.investorFile &&
                     load(api.pluginConfig.investorFile).contacts) {
            text = "同意好友添加股票助理后，可直接查行情。无需再发邀请码或审批。" +
              (personal ? "发「投资接入」可开启个人记忆。" : "账本接入请发「授权账本」。");
          } else if (enabled.has(body) || (config.investorApprovals === true && decision.test(body))) {
            if (config.investorApprovals === true) {
              const owner = load(api.pluginConfig.investorFile);
              if (owner.accountHash !== config.accountHash || owner.senderHash !== config.senderHash ||
                  owner.port !== config.port || owner.secret === config.secret)
                throw Error("Invalid approval route");
            }
            const bridge = createWeixinInvites({port: config.port, secret: config.secret});
            text = (await bridge.receive(ctx)).text;
          } else {
            text = config.investorApprovals === true ? "仅支持处理已有申请，请核对指令。新邀请仍须通过独立绑定服务。"
              : "尚未启用朋友绑定和审批。请先完成微信官方授权和邀请渠道验证。";
          }
        }
      } catch {
        if (drill) return reply("微信授权演练暂未开放。");
        text = investor ? "投资连接暂不可用，请重发「投资接入」。" : "管理员接入服务暂不可用。";
      }
      return reply(text);
    });
  },
};
