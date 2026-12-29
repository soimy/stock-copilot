// Never send an administrative command to the ordinary chat model.
import {createHash} from "node:crypto";
import {readFileSync, lstatSync} from "node:fs";
import {isAbsolute} from "node:path";
import {createWeixinInvites, verifiedDirect} from "../weixin.mjs";
import {registerWorkspace} from "./workspace.mjs";
import {createPhoneDrill, drillCommand} from "./drill.mjs";

const digest = value => createHash("sha256").update(value).digest("hex");
// Pasted browser URLs must never be forwarded to the model or a bridge.
const sensitiveUrl = /(?:\/broker\/oauth\/callback|\/open\?ticket=|[?&#](?:access_token|refresh_token|code_verifier|state)=)/iu;
const approvalText = /核对词|(?:通过|拒绝|停用|撤回|申请号)[\s:：「“]*[a-f0-9]{12}|[a-f0-9]{12}[^a-f0-9]+[a-f0-9]{8}/iu;
const sensitiveText = /(?:核对授权|确认账本|账户不符|确认解绑|确认连接|确认盯盘)[\s:：「“]*[0-9a-f]{4,}|同花顺 · 快照|项持仓 · 券商更新|^(?:核对授权|确认账本|账户不符|确认解绑|确认连接)/iu;
const sensitive = text => approvalText.test(text) || sensitiveText.test(text) || /核对演练|演练核对/u.test(text);
const enabled = new Set(["管理员接入", "管理员状态", "待处理", "如何邀请"]);
// Keep approval codes out of chat even if the user mistypes the reference or spacing.
const reserved = /^(?:(?:邀请|重发|取消邀请|通过|停用)$|(?:邀请|重发|取消邀请|通过|拒绝|停用).*[a-f0-9]{8})/isu;

const decision = /^(?:通过 [a-f0-9]{12} [a-f0-9]{8}|(?:拒绝|停用|取消邀请) [a-f0-9]{12})$/u;

function matches(config,ctx) {
  return digest(ctx.AccountId) === config.accountHash && digest(ctx.From) === config.senderHash;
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
    const readInvestor = () => load(api.pluginConfig.investorFile);
    const workspace = api.pluginConfig.workspace === true && registerWorkspace(api, readInvestor);
    const rehearse = createPhoneDrill();
    api.on("reply_dispatch", async (event, host) => {
      const ctx = event.ctx;
      if (ctx.Provider !== "openclaw-weixin") return;
      const body = typeof ctx.Body === "string" ? ctx.Body.trim() : "";
      const proof = /^核对授权 [0-9]{8}$/u.test(body);
      const drill = drillCommand.test(body);
      const plain = !event.inboundAudio && !ctx.MediaPath && !ctx.MediaUrl && !ctx.ReplyToId &&
        !ctx.ReplyToBody && !ctx.ReplyToQuoteText && !ctx.ReplyToIsQuote &&
        !ctx.ForwardedFrom && event.sendPolicy === "allow";
      const ordinary = !drill && !enabled.has(body) && !reserved.test(body);
      const internal = /^(?:确认记忆|确认分析|确认变更|取消变更|确认盯盘)\s+[a-f0-9]{8}/u.test(body);
      const reply = text => {
        const queuedFinal = event.sendPolicy === "allow" && host.dispatcher.sendFinalReply({text});
        return {handled: true, queuedFinal, counts: host.dispatcher.getQueuedCounts()};
      };
      if (internal) return reply("请在原私聊直接回复「确认」或「取消」。");
      const quoted = [ctx.ReplyToBody, ctx.ReplyToQuoteText].filter(t => typeof t === "string");
      if ([body, ...quoted].some(t => sensitiveUrl.test(t)))
        return reply("请勿发送浏览器地址。请从授权结果页复制整条指令，发回原私聊。");
      if ([body, ...quoted].some(t => /^[0-9０-９]{8}$/u.test(t.trim())))
        return reply("请勿单发数字或短信验证码。请从结果页复制整条指令，发回原私聊。查日期请写明问题。");
      if ((!proof && !drill && !reserved.test(body) && sensitive(body)) || quoted.some(sensitive))
        return reply("请勿转发或发送核验信息给他人。如需确认，请在原私聊单独回复「确认」或「取消」。");
      if (workspace && (body === "确认" || body === "取消" || proof)) {
        if (!verifiedDirect(ctx) || Math.abs(ctx.Timestamp-Date.now()) > 60000)
          return reply("无法验证原微信私聊或消息已过期。");
        if (!plain) return reply("请在原私聊单独回复，勿引用或转发。");
        try {
          const flow = await workspace(ctx,host.cfg);
          if (flow.pending()) {
            const notice = await flow.run();
            return notice === undefined ? {handled:true,queuedFinal:false,counts:host.dispatcher.getQueuedCounts()} : reply(notice);
          }
        } catch {
          return reply("无法核实投资连接，请稍后重试。");
        }
      }
      if (proof) return reply("本次授权已失效，如需接入请重新申请。");
      if (ordinary) return;
      let text = "仅限已登记的微信私聊。";
      try {
        const config = drill ? readInvestor() : load(api.pluginConfig.bridgeFile);
        if (verifiedDirect(ctx) && plain && matches(config,ctx) &&
            host.cfg.session?.dmScope === "per-account-channel-peer" && host.cfg.gateway?.bind === "loopback") {
          if (drill) {
            text = await rehearse(ctx, config, load(api.pluginConfig.investorFile + ".drill.json"));
          } else if ((body === "邀请" || body === "如何邀请") && workspace) {
            text = "好友添加股票助理后可直接查行情，在各自的私聊里申请接入投资账本。";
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
        text = "管理员接入服务暂不可用。";
      }
      return reply(text);
    });
  },
};
