import test from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {mkdtempSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import plugin from "./weixin-admin/index.mjs";

test("owner admin commands are handled outside chat and fail closed", async t => {
  const dir = mkdtempSync(join(tmpdir(),"stock-owner-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const file = join(dir,"bridge.json");
  const hash = v => createHash("sha256").update(v).digest("hex");
  const sender = "OwNeR@im.wechat", account = "wx-im-bot", channel = "openclaw-weixin";
  writeFileSync(file, JSON.stringify({secret:"z".repeat(40),port:31940,
    accountHash:hash(account),senderHash:hash(sender)}),{mode:0o600});
  let hook, reply;
  plugin.register({pluginConfig:{bridgeFile:file},on(name,fn){assert.equal(name,"reply_dispatch");hook=fn;}});
  const ctx = {Provider:channel,OriginatingChannel:channel,ChatType:"direct",AccountId:account,
    From:sender,To:sender,OriginatingTo:sender,MessageSidFull:"1001",Timestamp:Date.now(),
    SessionKey:"agent:stock-copilot:"+channel+":"+account+":direct:"+sender.toLowerCase(),Body:"管理员接入"};
  const host = {cfg:{gateway:{bind:"loopback"},session:{dmScope:"per-account-channel-peer"}},
    dispatcher:{sendFinalReply(p){reply=p.text;return true;},getQueuedCounts(){return {final:1};}}};
  const call = overrides => hook({ctx:{...ctx,...overrides},sendPolicy:"allow"},host);
  const fetch = t.mock.method(globalThis,"fetch",async (_,opts)=> {
    const req=JSON.parse(opts.body);
    return Response.json(req.kind==="poll"?{notices:[]}:{text:"接入通过"});
  });
  assert.equal(await call({Body:"普通聊天"}),undefined);
  assert.equal(await call({Body:"通过 ETF 怎么分散风险"}),undefined);
  assert.equal(await call({Body:null}),undefined);
  assert.equal(await call({Provider:"webchat"}),undefined);
  const alias = sender.toLowerCase();
  for (const bad of [{From:"other"},{From:alias,To:alias,OriginatingTo:alias},{AccountId:"other"},{MediaPath:"a"},{ReplyToId:"b"},
    {SessionKey:"agent:main:main"},{ChatType:"group"},{Body:"邀请"}]) {
    assert.equal((await call(bad)).handled,true);
    assert.notEqual(reply,"接入通过");
  }
  assert.equal(fetch.mock.callCount(),0);
  assert.equal((await call({})).queuedFinal,true);
  assert.equal(reply,"接入通过");
  assert.equal(JSON.parse(fetch.mock.calls[0].arguments[1].body).text,"管理员接入");
  assert.equal(JSON.parse(fetch.mock.calls[0].arguments[1].body).sender,sender);
  assert.equal(fetch.mock.callCount(),1);
  for (const Body of ["通过 123456abcdef 12345678","通过123456abcdef 12345678","通过 1234567 12345678",
    "拒绝 123456abcdef","停用 123456abcdef","重发 123456abcdef","取消邀请 123456abcdef"]) {
    assert.equal((await call({Body})).handled,true);
    assert.match(reply,/尚未启用/);
  }
  assert.equal(fetch.mock.callCount(),1);
  for (const Body of ["管理员状态","待处理"]) {
    assert.equal((await call({Body})).handled,true);
    assert.equal(JSON.parse(fetch.mock.calls.at(-1).arguments[1].body).text,Body);
  }
});
