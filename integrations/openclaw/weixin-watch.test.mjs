import test from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {mkdtempSync,rmSync,writeFileSync} from "node:fs";
import {join} from "node:path";
import {tmpdir} from "node:os";
import {setImmediate} from "node:timers/promises";
import {registerWatch,saveWatch} from "./weixin-admin/watch.mjs";

const hash = s=>createHash("sha256").update(s).digest("hex");
const origin = "http://127.0.0.1:31940";
const channel = "openclaw-weixin";

async function host(t, users=["Alice"]) {
  const root = mkdtempSync(join(tmpdir(),"watch-"));
  t.after(()=>rmSync(root,{recursive:true,force:true}));
  const investorFile = join(root,"private.json"), accountsModule = join(root,"paired.mjs");
  writeFileSync(accountsModule,'export function loadWeixinAccount(){return {token:"paired",userId:"Alice"}}');
  const name = "stock-workspace", friend = name+"-1";
  const cfg = {gateway:{publicOrigin:"http://127.0.0.1:31941"},
    plugins:{entries:{"stock-weixin-admin":{config:{investorFile}}}},mcp:{servers:{}}};
  const file = {port:31940,gatewayPort:31941,accountHash:hash("bot"),senderHash:hash("Alice"),
    secret:"a".repeat(40),contacts:{secret:"e".repeat(40),accountsModule,channels:[{name:friend,secret:"b".repeat(40)}]}};
  const tokens = {Alice:"1".repeat(64), Bob:"2".repeat(64)};
  for (const sender of users) {
    const pin = {...file,name,...(sender==="Bob"?file.contacts.channels[0]:{})};
    cfg.mcp.servers[pin.name] = {url:origin+"/mcp",auth:"oauth",oauth:{identity:"per-requester",scope:"workspace"},
      headers:{"X-Stock-Transport":hash(sender)}};
    await saveWatch(investorFile,{AccountId:"bot",From:sender},pin,cfg,
      {watchGrant:tokens[sender],until:Math.ceil(Date.now()/1000)+7200});
  }
  const h = {users, file, cfg, warnings:[], ops:[], messages:[], reviews:[],
    answer:()=>({events:[],jobs:[]}), send:()=>({channel,messageId:"receipt"})};
  const api = {pluginConfig:{investorFile},registerService:s=>{h.service=s;},runtime:{
    config:{current:()=>cfg},llm:{complete:args=>{h.reviews.push(args);return h.review(args);}},
    channel:{routing:{resolveAgentRoute:({channel,accountId,peer})=>({
      agentId:h.redirect?"main":"stock-copilot",channel,accountId,
      sessionKey:("agent:stock-copilot:"+channel+":"+accountId+":direct:"+peer.id).toLowerCase()
    })},pairing:{readAllowFromStore:()=>h.users}, outbound:{loadAdapter:()=>({
      sendText:msg=>{h.messages.push(msg);return h.send(msg);}
    })}}}};
  t.mock.method(globalThis,"fetch",async(url,opts)=>{
    const data = JSON.parse(opts.body);
    if (url===origin+"/weixin/contact?lookup=workspace")
      return Response.json({bridge:hash(file.contacts.channels[0].secret)});
    assert.equal(url,origin+"/weixin/watch");
    assert.equal(opts.headers.Authorization,"Bearer "+tokens[data.sender]);
    assert.equal(opts.headers["X-Stock-Transport"],hash(data.sender));
    h.ops.push(data);
    const answer=await h.answer(data);
    return answer instanceof Response ? answer : Response.json(answer);
  });
  t.mock.method(globalThis,"setInterval",(tick,interval)=>{
    assert.equal(interval,15000);
    h.tick=tick;
    return {unref(){}};
  });
  t.mock.method(globalThis,"clearInterval",()=>{h.tick=null;});
  registerWatch(api,()=>file,(_,account)=>account==="bot" && !h.removed);
  h.start=()=>h.service.start({logger:{warn:msg=>h.warnings.push(msg)}});
  h.stop=()=>h.service.stop();
  return h;
}

test("service restores authorized users independently, rejects overlap, and stays silent for 100 scans",async t=>{
  const h=await host(t,["Alice","Bob"]);
  let release;
  const block=new Promise(resolve=>release=resolve);
  h.answer=async ({sender})=>{
    if (sender==="Alice") await block;
    return {events:[],jobs:[]};
  };
  h.start();
  h.start();
  for (let i=1;i<100;i++) {await setImmediate();h.tick();}
  await setImmediate();
  for (const op of ["scan","poll"]) {
    assert.equal(h.ops.filter(o=>o.sender==="Bob" && o.operation===op).length,100);
    assert.equal(h.ops.filter(o=>o.sender==="Alice" && o.operation===op).length,1);
  }
  const old=h.tick;
  h.stop();
  release();
  old();
  await setImmediate();
  assert.equal(h.ops.length,202);
  h.start();
  await setImmediate();
  assert.equal(h.ops.length,206);
  assert.ok(h.ops.every(o=>["scan","poll"].includes(o.operation)));
  assert.deepEqual([h.messages,h.reviews,h.warnings],[[],[],[]]);
  h.stop();
});

test("transient failure retries, lost pairing retires only the old job even after restart",async t=>{
  const h=await host(t);
  h.answer=()=>new Response(null,{status:503});
  h.start();
  await setImmediate();
  h.answer=()=>({events:[],jobs:[]});
  h.tick();
  await setImmediate();
  h.users=["Bob"];
  h.tick();
  await setImmediate();
  h.stop();
  h.users=["Alice"];
  h.start();
  await setImmediate();
  h.stop();
  assert.deepEqual(h.ops.map(o=>o.operation),["scan","poll","scan","poll","revoke"]);
  assert.ok(h.warnings.length && !h.warnings.join("").includes("Alice"));
});

test("a more specific route to another agent permanently retires the confirmed job",async t=>{
  const h=await host(t);
  h.redirect=true;
  h.start();
  await setImmediate();
  h.redirect=false;
  h.tick();
  await setImmediate();
  h.stop();
  assert.deepEqual(h.ops.map(o=>o.operation),["revoke"]);
});

test("an invalid transport configuration cannot resume the job after repair",async t=>{
  const h=await host(t);
  const server=h.cfg.mcp.servers["stock-workspace"];
  server.oauth.identity="other";
  h.start();
  await setImmediate();
  server.oauth.identity="per-requester";
  h.tick();
  await setImmediate();
  h.stop();
  assert.equal(h.ops.length,0);
});

const eventId="a".repeat(32);
function notice() {
  return {type:"notify.requested", event_id:eventId, symbol:"600001.SH", reason:"risk", active:true,
    occurred_at:new Date().toISOString(), expires_at:new Date(Date.now()+60000).toISOString(),
    evidence:[{field:"quote.price",value:9,required:9.6,as_of:"10:01:10"}]};
}

function inbox({operation,event_id}) {
  if (operation==="poll") return {jobs:[{kind:"notify.requested",event_id:eventId}]};
  if (operation==="claim") return {attempt:1};
  if (operation==="dispatch") return {event:notice()};
  return {events:[],recorded:true};
}

for (const outcome of ["accepted","unknown","not_sent"]) {
  test("direct template to the original bot and sender with "+outcome+" recorded",async t=>{
    const h=await host(t,["Bob"]);
    h.answer=inbox;
    h.send=()=>{
      if (outcome==="unknown") throw Error("timeout");
      if (outcome==="not_sent") return {channel,outcome};
      return {channel,messageId:"ok"};
    };
    h.start();
    await setImmediate();
    h.stop();
    assert.equal(h.messages.length,1);
    const [msg]=h.messages;
    assert.equal(msg.accountId,"bot");
    assert.equal(msg.to,"Bob");
    assert.match(msg.text,/600001.SH · 风险提醒/);
    assert.match(msg.text,/报价 9.*9.6.*10:01:10/);
    assert.deepEqual(h.ops.at(-1),{account:"bot",sender:"Bob",operation:"receipt",event_id:eventId,attempt:1,outcome});
    assert.equal(h.reviews.length,0);
  });
}

test("a slow notification never blocks scans, and stopping between reserve and dispatch prevents sending",async t=>{
  const h=await host(t);
  let release;
  const block=new Promise(resolve=>release=resolve);
  h.answer=async data=>{
    if (data.operation==="claim") await block;
    if (data.operation==="poll" && h.ops.length>3) return {jobs:[]};
    return inbox(data);
  };
  h.start();
  await setImmediate();
  h.tick();
  await setImmediate();
  assert.equal(h.ops.filter(o=>o.operation==="scan").length,2);
  h.stop();
  release();
  await setImmediate();
  assert.equal(h.messages.length,0);
});

test("route change or withdrawal at dispatch prevents sending",async t=>{
  const h=await host(t);
  h.answer=data=>data.operation==="dispatch"?{}:inbox(data);
  h.start();
  await setImmediate();
  assert.equal(h.messages.length,0);
  h.answer=data=>{
    if (data.operation==="claim") h.redirect=true;
    return inbox(data);
  };
  h.tick();
  await setImmediate();
  assert.equal(h.messages.length,0);
  h.stop();
});

for (const delayed of [false,true]) {
  test("a stale dispatch response cannot outlive a route change, delayed="+delayed,async t=>{
    const h=await host(t);
    let release;
    const block=new Promise(resolve=>release=resolve);
    h.answer=async data=>{
      if (data.operation==="dispatch") {
        h.redirect=true;
        if (delayed) await block;
      }
      return inbox(data);
    };
    h.start();
    await setImmediate();
    if (delayed) {
      h.tick();
      await setImmediate();
      h.redirect=false;
      release();
      await setImmediate();
    }
    h.stop();
    assert.equal(h.messages.length,0);
    assert.ok(h.ops.some(o=>o.operation==="revoke"));
  });
}
