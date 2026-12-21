import test from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {createWeixinInvites} from "./weixin.mjs";

const channel = "openclaw-weixin";
const account = "lab-im-bot", sender = "owner@im.wechat";
const ctx = {
  OriginatingChannel: channel, Provider: channel, ChatType: "direct", AccountId: account,
  From: sender, To: sender, OriginatingTo: sender, Timestamp: Date.now(), MessageSidFull: "msg-1",
  SessionKey: "agent:stock-copilot:" + channel + ":" + account + ":direct:" + sender, Body: "邀请",
};
const config = {secret: "x".repeat(40), port: 31940};
const hash = s => createHash("sha256").update(s).digest("hex");

test("only the dedicated, verified direct route reaches the bridge", async t => {
  const fetch = t.mock.method(globalThis, "fetch");
  const bridge = createWeixinInvites(config);
  for (const bad of [
    {Provider:"webchat"}, {ChatType:"group"}, {SessionKey:ctx.SessionKey.replace("stock-copilot","main")},
    {MessageThreadId:0}, {SenderId:"other"}, {From:"other"}, {AccountId:"other"},
    {Timestamp:undefined}, {MessageSidFull:undefined}, {OriginatingTo:"wrong"},
  ]) assert.match((await bridge.receive({...ctx,...bad})).text, /无法验证/);
  assert.equal(fetch.mock.callCount(), 0);
});

test("only the provider can confirm the scan, the private session never goes into the QR", async t => {
  let confirmed;
  const start = {session: "a".repeat(64), expires: Math.floor(Date.now()/1000)+60};
  const events = [];
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(url,"http://127.0.0.1:31940/weixin");
    assert.equal(opts.redirect,"error");
    const data = JSON.parse(opts.body);
    events.push(data);
    return Response.json(data.kind === "direct" ? {text:"邀请",start} : {bound:true});
  });
  const bridge = createWeixinInvites({...config,
    startBinding: async options => {
      confirmed=options.confirmed;
      return "https://example.invalid/opaque";
    },
    renderQrPngBase64: async s => {assert.equal(s,"https://example.invalid/opaque");return "aW1hZ2U=";},
  });
  const reply=await bridge.receive(ctx);
  assert.ok(!JSON.stringify(reply).includes(start.session));
  assert.equal(reply.png.toString(),"image");
  assert.match(reply.text,/好友扫码后.*私聊发「申请」/);
  assert.ok(!reply.text.includes("opaque"));
  assert.equal(events.length,1);
  assert.equal(events[0].text,"邀请");
  assert.equal(await confirmed({account:"guest-bot",sender:"user",token:"private"}),true);
  assert.deepEqual(events[1],{kind:"bound",account:"guest-bot",sender:"user",session:start.session});
});

test("only a single exact private route and confirmed receipt acknowledge the notice", async t => {
  const notices=[{recipient:"wx:"+hash(hash(account)+hash(sender)),body:"核验申请",delivery:"a".repeat(32)}];
  const ack=[];
  t.mock.method(globalThis,"fetch",async (_,opts)=>{
    const event=JSON.parse(opts.body);
    if (event.ack) ack.push(event.ack);
    return Response.json({notices});
  });
  const right={account,sender};
  let active=[],result;
  const deliver=t.mock.fn(async notice=>{
    assert.deepEqual(notice,{account,sender,text:"核验申请",delivery:notices[0].delivery});
    if (!result) throw Error("delivery failed");
    return result;
  });
  const bridge=createWeixinInvites({...config,deliver,routes:async()=>active});
  for (const routes of [[],[right,right],[{account,sender:"other"}],[{sender,account:"other"}]]) {
    active=routes;
    await bridge.flush();
  }
  assert.equal(deliver.mock.callCount(),0);
  active=[right];
  await bridge.flush();
  assert.equal(ack.length,0);
  result=true;
  await bridge.flush();
  assert.deepEqual(ack,[notices[0].delivery]);
});

test("overlong text and failed requests stay outside model dispatch", async t => {
  const fetch=t.mock.method(globalThis,"fetch",async()=>{throw Error("private details");});
  const bridge=createWeixinInvites(config);
  assert.match((await bridge.receive({...ctx,Body:"私".repeat(257)})).text,/过长/);
  assert.equal(fetch.mock.callCount(),0);
  assert.match((await bridge.receive(ctx)).text,/暂不可用/);
  assert.throws(()=>createWeixinInvites({...config,secret:{}}));
});

test("slow notifications never block a DM or duplicate an in-flight delivery", async t => {
  const notices=[{recipient:"wx:"+hash(hash(account)+hash(sender)),body:"待处理",delivery:"b".repeat(32)}];
  const started=Promise.withResolvers(), finished=Promise.withResolvers(), done=Promise.withResolvers();
  t.mock.method(globalThis,"fetch",async (_,opts)=>{
    const event=JSON.parse(opts.body);
    if (event.kind==="direct") return Response.json({text:"已提交"});
    if (event.ack) done.resolve(event.ack);
    return Response.json({notices});
  });
  const deliver=t.mock.fn(async ()=>{started.resolve();return finished.promise;});
  const bridge=createWeixinInvites({...config,deliver,routes:async()=>[{account,sender}]});
  assert.equal((await bridge.receive(ctx)).text,"已提交");
  await started.promise;
  await bridge.flush();
  assert.equal(deliver.mock.callCount(),1);
  finished.resolve(true);
  assert.equal(await done.promise,notices[0].delivery);
});
