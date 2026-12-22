// The phone proof is pasted whole. Connection and batch identifiers stay in this gateway.
import {memoryCommand, portfolioCommand} from "./investor.mjs";

export const onboardingCommand = /^(?:账本授权|准备好了|确认|取消)$/u;
const welcome = `先在手机上准备好账本。已经同步过？直接回复「准备好了」。
1. 在应用商店搜索「投资账本」，认准同花顺出品，安装并登录。
2. 点「添加账户」，选券商，按提示添加自己的股票账户。
3. 在「资产」打开每个股票账户，点右上角「…」→「同步」，核对更新时间。
完成后回这里发「准备好了」。不要把密码或短信验证码发给我。`;
const retry = "本次接入未完成，请重新发「授权账本」。";
const waiting = "正在读取账本，完成后我会在这里通知你。可回复「取消」。";
const start = /^(?:授权账本|账本授权|继续初始化)$/u;

export function createOnboarding() {
  const sessions = new Map();
  const sessionKey = (ctx,pin) => JSON.stringify([ctx.AccountId,ctx.From,pin.name]);
  async function receive(ctx, pin, request, deliver, hostAction) {
    const key = sessionKey(ctx,pin);
    // A tool request cannot supply a reply or a confirmation credential.
    const body = hostAction === "cancel" ? "取消" : hostAction ? "" : ctx.Body.trim();
    let current = sessions.get(key);
    if (current && current.until <= Date.now()) {
      sessions.delete(key);
      current = undefined;
    }
    const clear = () => { if (sessions.get(key) === current) sessions.delete(key); };
    const live = () => sessions.get(key) === current && Date.now() < current.until;
    const set = (step, action, until=Date.now()+300000, purpose="ledger") => {
      current = {step, action, until, purpose, after: Date.now()};
      sessions.set(key, current);
    };
    const memory = body === "投资接入" || body === "开启记忆";
    const finish = async (result, purpose) => {
      if (!live()) return retry;
      const connect = /^[a-f0-9]{8}$/.test(result.connectAction ?? "");
      const unlink = /^[a-f0-9]{12}$/.test(result.unlinkAction ?? "");
      const prompt = unlink ? "unlink" : ["memory","analysis","change"].find(k=>/^[a-f0-9]{24}$/.test(result[k+"Action"] ?? ""));
      if (connect || prompt) {
        if (!await deliver(result.text, live) || !live()) {
          clear();
          if (prompt === "change" || prompt === "analysis") return "未能送达核对内容，请在 5 分钟后重试。";
          return purpose === "memory" ? "未能送达，请重发「投资接入」。" : retry;
        }
        const step = connect ? "connect" : prompt;
        set(step, result[step+"Action"], unlink ? Date.now()+120000 : undefined, purpose);
        return;
      }
      if (result.phone) set("phone");
      else clear();
      return result.text ?? result;
    };
    if (body === "关闭记忆" || body === "关闭账本分析") {
      if (current && (current.purpose === "memory") === (body === "关闭记忆")) clear();
      const result = await request(body);
      return result.text ?? result;
    }
    if (body.startsWith("确认解绑 ")) {
      clear();
      return request(body);
    }
    if (body === "解绑" || (hostAction && hostAction !== "cancel")) {
      if (hostAction && current) return "接入或核对正在进行中，请先完成或取消。";
      const command = {connect_workspace:"投资接入",connect_broker:"授权账本",
        disconnect_workspace:"解绑",review_accounts:"核对变更"}[hostAction] ?? body;
      if (!command) throw Error("Invalid interaction");
      set("busy", null, undefined, "workspace");
      try {
        return await finish(await request(command, "workspace"), "workspace");
      } catch {
        clear();
        throw Error("Interaction failed");
      }
    }
    if (current?.step === "busy") return "正在处理，请稍候。";
    if (body === "取消" || body === "取消账本" || body === "取消连接") {
      clear();
      if (!current) return "当前没有可取消的接入。";
      if (current.step === "prepare" || current.step === "memory") return "已取消。";
      const response = await request(current.purpose === "portfolio" || current.step === "change" ? "取消变更" :
        ["connect","unlink"].includes(current.step) ? "取消连接" : "取消账本");
      return response.text ?? response;
    }
    if (current?.step === "sync") return waiting;
    if (body === "确认") {
      if (!current?.action || ctx.Timestamp <= current.after) return "当前没有可确认的内容。请先查看最新消息。";
      const {step,action,purpose} = current;
      const command = {unlink:"确认解绑 ", connect:"确认连接 ", memory:"确认记忆 ", card:"确认账本 ", analysis:"确认分析 ", change:"确认变更 "}[step] + action;
      set("busy", null, undefined, purpose);
      try {
        return await finish(await request(command, purpose), purpose);
      } catch {
        clear();
        if (purpose === "workspace") return "未能核实结果，请重新查询连接或账本状态。";
        if (purpose === "portfolio") return "未能核实结果，请发「同步账本」重试。";
        return purpose === "memory" ? "请发「我的记忆」核对开通状态。" :
          "未能核实结果。请重新发「授权账本」，已有账本不会被覆盖。";
      }
    }
    if (current?.action) return "请核对上一条消息，单独回复「确认」或「取消」。";
    if (current?.step === "phone") {
      if (!/^核对授权 [0-9]{8}$/u.test(body)) return "请用刚才的链接授权，复制整条指令发回这里，或回复「取消」。";
      set("sync", null, current.until);
      const job = current;
      void (async () => {
        try {
          const result = await request(body);
          if (!live()) return;
          const text = result.text ?? result;
          if (typeof text !== "string" || /确认账本 [a-f0-9]{12}/u.test(text)) throw Error("Invalid result");
          if (!await deliver(text, live)) throw Error("Not delivered");
          if (!live()) return;
          if (/^[a-f0-9]{12}$/.test(result.action ?? "")) set("card", result.action, job.until);
          else if (result.phone) set("phone", null, job.until);
          else clear();
        } catch {
          if (live()) await deliver(retry, live).catch(() => {});
        } finally {
          if (sessions.get(key) === job) set("undelivered", null, job.until);
        }
      })();
      return waiting;
    }
    if (portfolioCommand.test(body)) {
      set("busy", null, undefined, "portfolio");
      try {
        return await finish(await request(body), "portfolio");
      } catch {
        clear();
        return "账本暂不可用，请稍后重试。";
      }
    }
    if (!memory && memoryCommand.test(body)) {
      const result = await request(body);
      return result.text ?? result;
    }
    if (start.test(body) || body === "准备好了" && !current) {
      set("prepare", null, Date.now()+86400000);
      return welcome;
    }
    if (!memory && (body !== "准备好了" || current?.step !== "prepare")) return retry;
    const purpose = memory ? "memory" : "ledger";
    set("busy", null, undefined, purpose);
    try {
      return await finish(await request("准备好了", purpose), purpose);
    } catch {
      clear();
      return memory ? "连接未完成，请重发「投资接入」。" : retry;
    }
  }
  receive.pending = (ctx,pin) => {
    const current = sessions.get(sessionKey(ctx,pin));
    return current && current.until > Date.now() ? current.step : undefined;
  };
  return receive;
}
