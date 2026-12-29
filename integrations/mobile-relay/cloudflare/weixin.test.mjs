import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, chmodSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import plugin from "../../openclaw/weixin-admin/index.mjs";
import { drill, hash, keys, nonce, origin, runtime } from "./fixture.mjs";

test("WeChat DM → drill page → same DM, without any investor or broker calls", async t => {
  const mf = runtime({ settings:drill });
  t.after(() => mf.dispose());
  const dir = mkdtempSync(join(tmpdir(), "weixin-drill-"));
  t.after(() => rmSync(dir, {recursive:true, force:true}));
  const investorFile = join(dir, "investor.json");
  const file = investorFile + ".drill.json";
  const account = "bot", sender = "Alice", channel = "openclaw-weixin";
  writeFileSync(investorFile, JSON.stringify({accountHash:hash(account), senderHash:hash(sender),
    friends:[{accountHash:hash("other"),senderHash:hash("Bob")}]}), {mode:0o600});
  let hook, calls = 0, corrupt = false;
  plugin.register({pluginConfig:{investorFile}, on(_,fn){hook=fn;}});
  const send = (path, opts={}) => mf.dispatchFetch(origin + path, {...opts,redirect:"manual"});
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    calls++;
    assert.equal(new URL(url).origin,origin);
    assert.equal(opts.redirect,"error");
    assert.equal(opts.headers.Authorization,"Bearer " + keys[0]);
    assert.ok(!opts.body.includes(sender));
    const response = await send(new URL(url).pathname,opts);
    return corrupt && url.endsWith("/collect") ? Response.json({...await response.json(),state:"wrong"}) : response;
  });
  async function dm(Body, extra={}) {
    const ctx = {Provider:channel,OriginatingChannel:channel,ChatType:"direct",AccountId:account,
      From:sender,To:sender,OriginatingTo:sender,MessageSidFull:nonce(),Timestamp:Date.now(),
      SessionKey:"agent:stock-copilot:openclaw-weixin:bot:direct:alice",Body,...extra};
    let reply;
    const result = await hook({ctx,sendPolicy:"allow"},{
      cfg:{gateway:{bind:"loopback"},session:{dmScope:"per-account-channel-peer"}},
      dispatcher:{sendFinalReply({text}){reply=text;return true;},getQueuedCounts(){return {final:1};}},
    });
    assert.ok(result?.handled);
    return reply;
  }
  const start = "授权演练";
  assert.match(await dm(start), /暂未开放/);
  writeFileSync(file,JSON.stringify({drillKey:keys[0]}),{mode:0o600});
  chmodSync(file,0o644);
  assert.match(await dm(start), /暂未开放/);
  chmodSync(file,0o600);
  for (const bad of [{Timestamp:1},{ChatType:"group"},{ReplyToId:"quote"},{ForwardedFrom:"friend"},
    {AccountId:"other",From:"Bob",To:"Bob",OriginatingTo:"Bob",SessionKey:"agent:stock-copilot:openclaw-weixin:other:direct:bob"}])
    assert.doesNotMatch(await dm(start,bad), /https:/);
  assert.match(await dm("核对演练：00000000"),/请勿转发/);
  assert.match(await dm("演练核对 00000000"),/请勿转发/);
  const pasted = origin + "/open?ticket=" + nonce();
  for (const warning of [await dm(pasted), await dm(start,{ReplyToBody:pasted})]) {
    assert.match(warning,/复制整条指令/);
    assert.doesNotMatch(warning,/授权账本|取消账本|ticket=/);
  }
  assert.equal(calls,0);
  async function phone(reject) {
    const event = {MessageSidFull:nonce()};
    const link = (await dm(start,event)).split("\n").at(-1);
    assert.ok(link.startsWith(origin+"/open?ticket="));
    assert.match(await dm(start,event),/已处理/);
    const path = link.slice(origin.length);
    assert.match(await (await send(path)).text(),/微信授权演练/);
    const step = await send(path + (reject?"&deny=1":""),{method:"POST",headers:{Origin:origin}});
    const headers = {Cookie:step.headers.get("Set-Cookie").split(";")[0]};
    const callback = step.headers.get("Location");
    assert.ok(callback.startsWith("/broker/oauth/callback?state="));
    const result = await send(callback,{headers});
    return (await send(result.headers.get("Location"),{headers})).text();
  }
  assert.match(await phone(true),/取消演练/);
  assert.match(await dm("取消演练"),/已取消/);
  const result = await phone(false);
  assert.doesNotMatch(result,/核对授权|终端|回车|发起演练的设备/);
  const command = result.match(/id="phrase">(核对演练 [0-9]{8})</)[1];
  const before = calls;
  for (const extra of [{From:"Bob"},{ReplyToBody:command},{ChatType:"group"},{ForwardedFrom:"x"}])
    assert.doesNotMatch(await dm(command,extra),/演练通过/);
  assert.equal(calls,before);
  assert.match(await dm(command.slice(0,-1)+(command.endsWith("0")?"1":"0")),/不匹配/);
  const both = await Promise.all([dm(command),dm(command)]);
  assert.equal(both.filter(text=>text.includes("演练通过")).length,1);
  assert.match(await dm(command),/没有进行中/);
  const next = (await phone(false)).match(/id="phrase">(核对演练 [0-9]{8})</)[1];
  corrupt=true;
  assert.match(await dm(next),/未完成/);
  corrupt=false;
  const last = (await phone(false)).match(/id="phrase">(核对演练 [0-9]{8})</)[1];
  const now = Date.now();
  t.mock.method(Date,"now",()=>now+301000);
  assert.match(await dm(last),/没有进行中/);
});
