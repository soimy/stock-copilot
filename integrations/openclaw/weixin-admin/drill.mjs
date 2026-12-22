// Synthetic receipts only. No gateway login, broker exchange or ledger access.
import { createHash, randomBytes } from "node:crypto";

const origin = "https://stock.nanoo.app";
const nonce = () => randomBytes(32).toString("base64url");
const digest = text => createHash("sha256").update(text).digest("hex");
const retry = "本次演练未完成，请重新发「授权演练」。";
export const drillCommand = /^(?:授权演练|取消演练|核对演练 [0-9]{8})$/u;

export function createPhoneDrill() {
  let flow, busy = false;
  const seen = new Set();
  return async (ctx, {accountHash, senderHash}, {drillKey}) => {
    if (typeof drillKey !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(drillKey))
      throw Error("Invalid drill configuration");
    if (Math.abs(Date.now() - ctx.Timestamp) > 60000 || seen.has(ctx.MessageSidFull))
      return "消息已处理或已过期，请重新发送。";
    if (busy) return "正在处理演练，请稍后再试。";
    const event = ctx.MessageSidFull;
    seen.add(event);
    setTimeout(() => seen.delete(event), 120000).unref();
    const owner = digest(accountHash + senderHash + drillKey);
    if (flow && (flow.owner !== owner || Date.now() >= flow.expires)) flow = undefined;
    const post = (path, body) => fetch(origin + path, {
      method:"POST", redirect:"error", signal:AbortSignal.timeout(8000),
      headers: { Authorization:"Bearer " + drillKey, "Content-Type":"application/json" },
      body: JSON.stringify(body),
    });
    const text = ctx.Body.trim();
    busy = true;
    try {
      if (text === "授权演练") {
        if (flow) return "请点刚才的演练链接。如需重来，先发「取消演练」。";
        const state = nonce(), claim = nonce(), challenge = nonce(), expires = Date.now() + 300000;
        const res = await post("/start", {client_id:"stock-copilot-drill-v1", state, challenge, claim_sha256:digest(claim)});
        if (!res.ok) return retry;
        const {ticket} = await res.json();
        if (typeof ticket !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(ticket)) return retry;
        flow = {owner, expires, state, challenge, receipt:{ticket,claim}};
        setTimeout(() => { if (flow?.state === state) flow = undefined; }, 300000).unref();
        return "5 分钟内点链接，选「模拟同意」，复制整条指令回这里发送。无需登录，请勿转发。\n" +
          origin + "/open?ticket=" + ticket;
      }
      if (!flow) return "没有进行中的演练。发「授权演练」开始。";
      if (text === "取消演练") {
        const {receipt} = flow;
        flow = undefined;
        await post("/cancel", receipt).catch(() => {});
        return "已取消演练。未登录同花顺，未读写账本。";
      }
      const current = flow;
      const res = await post("/collect", {...current.receipt, phrase:text.slice(-8)});
      if (res.status === 403) return "演练数字不匹配，请从刚才的结果页重新复制整条指令。";
      if (res.status === 409) return "请先点演练链接，完成模拟同意。";
      flow = undefined;
      if (!res.ok) return retry;
      const result = await res.json();
      if (Date.now() >= current.expires || result.state !== current.state || result.code !== "drill-" + current.challenge)
        return retry;
      return "微信演练通过。已核对本次授权回执，未登录同花顺，未读写账本。";
    } catch {
      flow = undefined;
      return retry;
    } finally {
      busy = false;
    }
  };
}
