// Private gateway state. No OAuth token, callback, or model-selected recipient.
import {createHash, randomUUID} from "node:crypto";
import {lstatSync, mkdirSync, renameSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {watchCall} from "./investor.mjs";

export function watchDirectory(file) {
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
  const job = {account:ctx.AccountId, sender:ctx.From, name:pin.name, token, until};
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
