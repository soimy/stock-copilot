// Private gateway state. No OAuth token, callback, or model-selected recipient.
import {createHash, randomUUID} from "node:crypto";
import {lstatSync, mkdirSync, readdirSync, readFileSync, renameSync, unlinkSync, writeFileSync} from "node:fs";
import {isAbsolute, join} from "node:path";
import {acceptedContact, watchCall, watchBinding} from "./investor.mjs";

function watchDirectory(file) {
  const dir = file + ".watch";
  mkdirSync(dir,{recursive:true,mode:0o700});
  const info = lstatSync(dir);
  if (!info.isDirectory() || info.uid !== process.getuid() || info.mode & 0o077)
    throw Error("Private watch directory required");
  return dir;
}

export async function saveWatch(file, ctx, pin, cfg, result) {
  const {watchGrant:token, until} = result;
  if (!/^[a-f0-9]{64}$/.test(token) || !Number.isSafeInteger(until)) throw Error("Invalid watch grant");
  const job = {account:ctx.AccountId, sender:ctx.From, name:pin.name, token, until, binding:watchBinding(pin,cfg)};
  try {
    const dir = watchDirectory(file);
    const name = createHash("sha256").update(token).digest("hex");
    const tmp = join(dir,randomUUID());
    writeFileSync(tmp, JSON.stringify(job), {flag:"wx",mode:0o600});
    renameSync(tmp,join(dir,name));
  } catch {
    await watchCall(job,pin,cfg,"revoke");
    throw Error("Watch grant not saved");
  }
}

export function registerWatch(api, readFile, allowed) {
  let timer, generation = 0;
  const running = new Set();
  const config = () => api.runtime.config.current();
  const file = api.pluginConfig.investorFile;
  if (!file || !isAbsolute(file)) return;

  function forget(path) {
    try { unlinkSync(path); } catch (error) { if (error.code !== "ENOENT") throw error; }
  }

  async function processJob(path, version, live) {
    const info = lstatSync(path);
    if (!info.isFile() || info.uid !== process.getuid() || info.mode & 0o077 || info.size > 2048) return;
    const job = JSON.parse(readFileSync(path,"utf8"));
    if (!/^[a-f0-9]{64}$/.test(job.token) || createHash("sha256").update(job.token).digest("hex") !== version ||
        !Number.isSafeInteger(job.until)) return;
    const {account,sender,name} = job;
    const current = () => live() && Date.now() < job.until*1000;
    if (!current()) return forget(path);

    async function route() {
      const settings = readFile();
      const pin = await acceptedContact({AccountId:account,From:sender},settings,api.runtime);
      if (!current()) throw Error("Watch service stopped");
      const cfg = config();
      const channel = "openclaw-weixin";
      const target = api.runtime.channel.routing.resolveAgentRoute({
        cfg,channel,accountId:account,peer:{kind:"direct",id:sender}
      });
      const session = ("agent:stock-copilot:"+channel+":"+account+":direct:"+sender).toLowerCase();
      let binding;
      if (pin?.name === name) {
        try { binding = watchBinding(pin,cfg); } catch { /* Invalid transport is a binding change. */ }
      }
      if (!allowed(cfg,account) || cfg.plugins.entries["stock-weixin-admin"].config.investorFile !== file ||
          target?.agentId !== "stock-copilot" || target.accountId !== account || target.channel !== channel ||
          target.sessionKey !== session || !binding || binding !== job.binding) {
        // A lost pairing must not start again when the same account returns.
        forget(path);
        const secret = name === "stock-workspace" ? settings.secret :
          settings.contacts?.channels?.find(c=>c.name===name)?.secret;
        await watchCall(job,{...settings,secret,name},cfg,"revoke");
        throw Error("Watch binding removed");
      }
      return {pin,cfg};
    }
    try {
      const {pin,cfg} = await route();
      if (current()) await watchCall(job,pin,cfg,"scan");
    } catch (error) {
      if (error.status === 403) forget(path);
      else throw error;
    }
  }

  api.registerService({
    id:"stock-watch",
    start(ctx) {
      if (timer) return;
      const run = ++generation;
      const live = () => run === generation;
      const failed = () => ctx.logger.warn("自动盯盘检查失败，请核对私有委托、绑定和回环服务。");
      const tick = () => {
        if (!live()) return;
        try {
          const dir = watchDirectory(file);
          for (const version of readdirSync(dir)) {
            if (!/^[a-f0-9]{64}$/.test(version) || running.has(version)) continue;
            running.add(version);
            void processJob(join(dir,version),version,live).catch(failed).finally(()=>running.delete(version));
          }
        } catch { failed(); }
      };
      timer = setInterval(tick,15000);
      timer.unref();
      tick();
    },
    stop() {
      generation++;
      clearInterval(timer);
      timer = undefined;
    }
  });
}
