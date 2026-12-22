// Opt-in pilot only. Call from the channel's verified DM handler, before model dispatch.
import { createHash } from "node:crypto";
import { pathToFileURL } from "node:url";

const hash = value => createHash("sha256").update(value).digest("hex");
const recipient = ({account, sender}) => "wx:" + hash(hash(account) + hash(sender));

// An explicit sender list takes precedence over the account's original pairing.
export async function pairedSender(account, sender, accountsModule, runtime) {
  if (typeof account !== "string" || !/^[a-z0-9][a-z0-9_-]{0,127}$/.test(account) ||
      typeof sender !== "string" || !/^[a-zA-Z0-9_.@-]{1,128}$/.test(sender) ||
      !accountsModule?.startsWith("/")) return false;
  const {loadWeixinAccount} = await import(pathToFileURL(accountsModule).href);
  const paired = loadWeixinAccount(account);
  if (!paired?.token) return false;
  const allowed = await runtime.channel.pairing.readAllowFromStore({channel:"openclaw-weixin",accountId:account});
  return Array.isArray(allowed) && (allowed.length ? allowed.includes(sender) : paired.userId === sender);
}

export function verifiedDirect(ctx) {
  const {AccountId: account, From: sender} = ctx;
  const channel = "openclaw-weixin";
  // OpenClaw lowercases session keys. The authenticated sender itself is case-sensitive.
  const session = ("agent:stock-copilot:" + channel + ":" + account + ":direct:" + sender).toLowerCase();
  return ctx.Provider === channel && ctx.OriginatingChannel === channel && ctx.ChatType === "direct" &&
    !!account && !!sender && sender === ctx.To && sender === ctx.OriginatingTo && ctx.SessionKey === session &&
    ctx.MessageThreadId == null && !!ctx.MessageSidFull && Number.isSafeInteger(ctx.Timestamp) &&
    typeof ctx.Body === "string" && (ctx.SenderId == null || ctx.SenderId === sender);
}

export function createWeixinInvites({port, secret, startBinding, routes, deliver, renderQrPngBase64}) {
  if (!Number.isInteger(port) || port < 1024 || port > 65535 || typeof secret !== "string" || secret.length < 32) {
    throw new Error("Missing isolated Weixin bridge configuration");
  }
  async function post(event) {
    const res = await fetch("http://127.0.0.1:" + port + "/weixin", {
      method: "POST", redirect: "error", signal: AbortSignal.timeout(10000),
      headers: {Authorization: "Bearer " + secret, "Content-Type": "application/json"},
      body: JSON.stringify(event),
    });
    if (!res.ok) throw new Error("Weixin admission unavailable");
    return res.json();
  }

  // The host supplies verified (bot, sender) pairs. Never choose a default bot.
  const sending = new Set();
  async function flush() {
    const {notices} = await post({kind: "poll"});
    if (!notices.length) return;
    const active = await routes();
    await Promise.all(notices.map(async ({delivery, recipient: target, body}) => {
      const matches = active.filter(r => recipient(r) === target);
      if (matches.length !== 1 || sending.has(delivery)) return;
      const {account, sender} = matches[0];
      sending.add(delivery);
      try {
        if (await deliver({account, sender, text: body, delivery}) === true) {
          await post({kind: "poll", ack: delivery});
        }
      } catch {
        // Keep this delivery ID for retry. Other users must still receive their decisions.
      } finally {
        sending.delete(delivery);
      }
    }));
  }

  async function receive(ctx) {
    const {AccountId: account, From: sender, MessageSidFull: event, Timestamp: timestamp} = ctx;
    if (!verifiedDirect(ctx)) {
      return {text: "无法验证原微信私聊。"};
    }
    if (ctx.Body.length > 256) return {text: "申请消息过长，请发送简短指令。"};
    let response;
    try {
      response = await post({kind: "direct", account, sender, event,
        timestamp: Math.floor(timestamp / 1000), text: ctx.Body.trim()});
    } catch {
      return {text: "接入服务暂不可用，请稍后查进度或待处理。"};
    }
    const {text, start} = response;
    if (start) {
      try {
        // Only the trusted QR provider can complete this closure. No token enters the model.
        const content = await startBinding({
          expires: start.expires,
          async confirmed({account, sender}) {
            const result = await post({kind: "bound", session: start.session, account, sender});
            return result.bound === true;
          },
        });
        if (typeof content !== "string" || !content || Date.now() >= start.expires * 1000) {
          throw new Error("No valid binding QR");
        }
        const png = Buffer.from(await renderQrPngBase64(content), "base64");
        return {text: text + "\n请提醒好友扫码后，在新开的助理私聊发「申请」。", png};
      } catch {
        return {text: "未能签发绑定码。请确认微信官方授权状态后重新邀请。"};
      }
    }
    // A notification failure does not undo a submitted application or approval.
    if (routes) void flush().catch(() => {});
    return {text};
  }
  return {receive, flush};
}
