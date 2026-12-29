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
    answer:()=>({events:[]}), send:()=>({channel,messageId:"receipt"})};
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
    return {events:[]};
  };
  h.start();
  h.start();
  for (let i=1;i<100;i++) {await setImmediate();h.tick();}
  await setImmediate();
  assert.equal(h.ops.filter(o=>o.sender==="Bob").length,100);
  assert.equal(h.ops.filter(o=>o.sender==="Alice").length,1);
  const old=h.tick;
  h.stop();
  release();
  old();
  await setImmediate();
  assert.equal(h.ops.length,101);
  h.start();
  await setImmediate();
  assert.equal(h.ops.length,103);
  assert.ok(h.ops.every(o=>o.operation==="scan"));
  assert.deepEqual([h.messages,h.reviews,h.warnings],[[],[],[]]);
  h.stop();
});

test("transient failure retries, lost pairing retires only the old job even after restart",async t=>{
  const h=await host(t);
  h.answer=()=>new Response(null,{status:503});
  h.start();
  await setImmediate();
  h.answer=()=>({events:[]});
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
  assert.deepEqual(h.ops.map(o=>o.operation),["scan","scan","revoke"]);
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
