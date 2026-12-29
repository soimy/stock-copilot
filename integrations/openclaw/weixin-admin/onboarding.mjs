// Only the original DM may answer a delivered prompt. The model never sees proof material.
const retry = "本次接入未完成。需要时可以重新申请接入投资账本。";
const waiting = "正在读取账本，完成后我会在这里通知你。可回复「取消」。";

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
    const finish = async (result, purpose) => {
      if (!live()) return retry;
      const connect = /^[a-f0-9]{8}$/.test(result.connectAction ?? "");
      const unlink = /^[a-f0-9]{12}$/.test(result.unlinkAction ?? "");
      const prompt = /^[a-f0-9]{32}$/.test(result.watchAction ?? "") ? "watch" : unlink ? "unlink" : /^[a-f0-9]{24}$/.test(result.changeAction ?? "") ? "change" : null;
      if (connect || prompt || result.phone) {
        if (!await deliver(result.text, live) || !live()) {
          clear();
          if (prompt === "change") return "未能送达核对内容，请在 5 分钟后重试。";
          return retry;
        }
        const step = result.phone ? "phone" : connect ? "connect" : prompt;
        set(step, result[step+"Action"], unlink ? Date.now()+120000 : undefined, purpose);
        return;
      }
      clear();
      return result.text ?? result;
    };
    if (hostAction === "cancel_broker" && !current) return (await request("取消账本")).text;
    if (hostAction && hostAction !== "cancel") {
      if (current) return "接入或核对正在进行中，请先完成或取消。";
      const command = {connect_workspace:"投资接入",workspace_only:"投资接入",connect_broker:"授权账本",
        disconnect_workspace:"解绑",review_accounts:"核对变更",watch_enable:"开启盯盘",watch_disable:"关闭盯盘"}[hostAction];
      if (!command) throw Error("Invalid interaction");
      const purpose = hostAction === "workspace_only" ? "workspace_only" : "workspace";
      set("busy", null, undefined, purpose);
      try {
        return await finish(await request(command, purpose), purpose);
      } catch {
        clear();
        throw Error("Interaction failed");
      }
    }
    if (current?.step === "busy") return "正在处理，请稍候。";
    if (body === "取消") {
      clear();
      if (!current) return "当前没有可取消的接入。";
      const response = await request(current.step === "watch" ? "取消盯盘" : current.step === "change" ? "取消变更" :
        ["connect","unlink"].includes(current.step) ? "取消连接" : "取消账本");
      return response.text ?? response;
    }
    if (current?.step === "sync") return waiting;
    if (body === "确认") {
      if (!current?.action || ctx.Timestamp <= current.after) return "当前没有可确认的内容。请先查看最新消息。";
      const {step,action,purpose} = current;
      const command = {unlink:"确认解绑 ", connect:"确认连接 ", card:"确认账本 ", change:"确认变更 ", watch:"确认盯盘 "}[step] + action;
      set("busy", null, undefined, purpose);
      try {
        return await finish(await request(command, purpose), purpose);
      } catch {
        clear();
        return step === "watch" ? "未能核实结果，请重新查询自动盯盘状态。" : "未能核实结果，请重新查询连接或账本状态。";
      }
    }
    if (current?.action) return "请核对上一条消息，单独回复「确认」或「取消」。";
    if (current?.step === "phone") {
      if (ctx.Timestamp <= current.after || !/^核对授权 [0-9]{8}$/u.test(body)) return "请用刚才的链接授权，复制整条指令发回这里，或回复「取消」。";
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
    return retry;
  }
  receive.pending = (ctx,pin) => {
    const current = sessions.get(sessionKey(ctx,pin));
    return current && current.until > Date.now() ? {step:current.step,purpose:current.purpose} : undefined;
  };
  return receive;
}
