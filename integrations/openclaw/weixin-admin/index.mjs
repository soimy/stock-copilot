// Never send an administrative command to the ordinary chat model.
import {createHash} from "node:crypto";
import {readFileSync, lstatSync} from "node:fs";
import {isAbsolute} from "node:path";
import {createWeixinInvites, verifiedDirect} from "../weixin.mjs";
import {acceptedContact, investorCommand, investorReply} from "./investor.mjs";
import {createPhoneDrill, drillCommand} from "./drill.mjs";

const digest = value => createHash("sha256").update(value).digest("hex");
// Pasted browser URLs must never be forwarded to the model or a bridge.
const sensitiveUrl = /(?:\/broker\/oauth\/callback|\/open\?ticket=|[?&#](?:access_token|refresh_token|code_verifier|state)=)/iu;
const approvalText = /核对词|(?:通过|拒绝|停用|撤回|申请号)[\s:：「“]*[a-f0-9]{12}|[a-f0-9]{12}[^a-f0-9]+[a-f0-9]{8}/iu;
const sensitiveText = /(?:核对授权|确认账本|账户不符|确认解绑|确认连接)[\s:：「“]*[0-9a-f]{4,}|同花顺 · 快照|项持仓 · 券商更新|^(?:核对授权|确认账本|账户不符|确认解绑|确认连接)/iu;
const sensitive = text => approvalText.test(text) || sensitiveText.test(text) || /核对演练|演练核对/u.test(text);
const enabled = new Set(["管理员接入", "管理员状态", "待处理"]);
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
  return JSON.parse(readFileSync(file, "utf8"));
}

export default {
  id: "stock-weixin-admin",
  name: "Stock-Copilot Weixin administrator",
  register(api) {
    const rehearse = createPhoneDrill();
    api.on("reply_dispatch", async (event, host) => {
      const ctx = event.ctx;
      if (ctx.Provider !== "openclaw-weixin") return;
      const body = typeof ctx.Body === "string" ? ctx.Body.trim() : "";
      const investor = investorCommand.test(body);
      const drill = drillCommand.test(body);
      const reply = text => {
        const queuedFinal = event.sendPolicy === "allow" && host.dispatcher.sendFinalReply({text});
        return {handled: true, queuedFinal, counts: host.dispatcher.getQueuedCounts()};
      };
      const quoted = [ctx.ReplyToBody, ctx.ReplyToQuoteText].filter(t => typeof t === "string");
      if ([body, ...quoted].some(t => sensitiveUrl.test(t)))
        return reply("请勿发送浏览器地址。点助理发来的链接，完成后从结果页复制整条指令，发回原私聊。");
      if ([body, ...quoted].some(t => /^[0-9０-９]{8}$/u.test(t.trim())))
        return reply("请勿单发数字或短信验证码。请从结果页复制整条指令，发回原私聊。查日期请写明问题。");
      if ((!investor && !drill && !reserved.test(body) && sensitive(body)) || quoted.some(sensitive))
        return reply("请勿转发核验内容。如需确认，请在原私聊单独发送完整指令，不要引用其他消息。");
      if (!investor && !drill && !enabled.has(body) && !reserved.test(body)) return;
      let text = "仅限已登记的微信私聊。";
      try {
        // The pilot is opt-in for the original investor pair only, never friend routes.
        const file = load(investor || drill ? api.pluginConfig.investorFile : api.pluginConfig.bridgeFile);
        const known = route(file, investor, ctx);
        if ((known || (investor && file.contacts)) &&
            !event.inboundAudio && !ctx.MediaPath && !ctx.MediaUrl && !ctx.ReplyToId &&
            !ctx.ReplyToBody && !ctx.ReplyToQuoteText && !ctx.ReplyToIsQuote &&
            !ctx.ForwardedFrom && event.sendPolicy === "allow" &&
            host.cfg.session?.dmScope === "per-account-channel-peer" && host.cfg.gateway?.bind === "loopback") {
          const config = known ?? (verifiedDirect(ctx) && Math.abs(ctx.Timestamp-Date.now()) <= 60000 &&
            await acceptedContact(ctx, file, api.runtime));
          if (!verifiedDirect(ctx)) {
            text = "无法验证原微信私聊。";
          } else if (!config) {
            text = "仅限已添加股票助理的微信好友。";
          } else if (drill) {
            text = await rehearse(ctx, config, load(api.pluginConfig.investorFile + ".drill.json"));
          } else if (investor) {
            text = await investorReply(ctx, config, host.cfg);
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
