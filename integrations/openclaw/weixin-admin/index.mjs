// Owner-only pilot. Never send an administrative command to the ordinary chat model.
import {createHash} from "node:crypto";
import {readFileSync, lstatSync} from "node:fs";
import {isAbsolute} from "node:path";
import {createWeixinInvites, verifiedDirect} from "../weixin.mjs";
import {investorCommand, investorReply} from "./investor.mjs";

const digest = value => createHash("sha256").update(value).digest("hex");
// Pasted browser URLs must never be forwarded to the model or a bridge.
const sensitiveUrl = /(?:\/broker\/oauth\/callback|\/open\?ticket=|[?&#](?:access_token|refresh_token|code_verifier|state)=)/iu;
const sensitiveText = /(?:核对授权|确认账本|账户不符|确认解绑|确认连接)[\s:：「“]*[0-9a-f]{4,}|同花顺 · 快照|项持仓 · 券商更新|^(?:核对授权|确认账本|账户不符|确认解绑|确认连接)/iu;
const enabled = new Set(["管理员接入", "管理员状态", "待处理"]);
// Keep approval codes out of chat even if the user mistypes the reference or spacing.
const reserved = /^(邀请|重发|取消邀请|通过|拒绝|停用)(?:$|.*[a-f0-9]{8})/isu;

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
    api.on("reply_dispatch", async (event, host) => {
      const ctx = event.ctx;
      if (ctx.Provider !== "openclaw-weixin") return;
      const body = typeof ctx.Body === "string" ? ctx.Body.trim() : "";
      const investor = investorCommand.test(body);
      const reply = text => {
        const queuedFinal = event.sendPolicy === "allow" && host.dispatcher.sendFinalReply({text});
        return {handled: true, queuedFinal, counts: host.dispatcher.getQueuedCounts()};
      };
      const quoted = [ctx.ReplyToBody, ctx.ReplyToQuoteText].filter(t => typeof t === "string");
      if ([body, ...quoted].some(t => sensitiveUrl.test(t)))
        return reply("请勿发送浏览器地址。请回原私聊发「取消账本」，再重新授权。");
      if ((!investor && sensitiveText.test(body)) || quoted.some(t => sensitiveText.test(t)))
        return reply("请勿转发核验内容。如需确认，请在原私聊单独发送完整指令，不要引用其他消息。");
      if (!investor && !enabled.has(body) && !reserved.test(body)) return;
      let text = "仅限已登记的微信私聊。";
      try {
        const config = load(investor ? api.pluginConfig.investorFile : api.pluginConfig.bridgeFile);
        if (digest(ctx.AccountId) === config.accountHash && digest(ctx.From) === config.senderHash &&
            !event.inboundAudio && !ctx.MediaPath && !ctx.MediaUrl && !ctx.ReplyToId &&
            !ctx.ReplyToBody && !ctx.ReplyToQuoteText && !ctx.ReplyToIsQuote &&
            !ctx.ForwardedFrom && event.sendPolicy === "allow" &&
            host.cfg.session?.dmScope === "per-account-channel-peer" && host.cfg.gateway?.bind === "loopback") {
          if (!verifiedDirect(ctx)) {
            text = "无法验证原微信私聊。";
          } else if (investor) {
            text = await investorReply(ctx, config, host.cfg);
          } else if (enabled.has(body)) {
            const bridge = createWeixinInvites({port: config.port, secret: config.secret});
            text = (await bridge.receive(ctx)).text;
          } else {
            text = "尚未启用朋友绑定和审批。请先完成微信官方授权和邀请渠道验证。";
          }
        }
      } catch {
        text = investor ? "投资连接暂不可用，请重发「投资接入」。" : "管理员接入服务暂不可用。";
      }
      return reply(text);
    });
  },
};
