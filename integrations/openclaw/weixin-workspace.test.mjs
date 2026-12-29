import test from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {cpSync,mkdtempSync,rmSync,writeFileSync,readdirSync,readFileSync,statSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";

const hash = s=>createHash("sha256").update(s).digest("hex");
const channel="openclaw-weixin", account="bot", sender="Owner", name="stock-workspace";
const gateway="http://127.0.0.1:31941", origin="http://127.0.0.1:31940";
const sessionKey="agent:stock-copilot:"+channel+":bot:direct:owner";

test("paired workspaces use shared schemas, requester OAuth and trusted prompts",async t=>{
  const dir=mkdtempSync(join(tmpdir(),"workspace-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  for (const file of ["weixin-admin","weixin.mjs"])
    cpSync(new URL(file,import.meta.url),join(dir,file),{recursive:true});
  const tools=["copilot_connection","copilot_get_daily_brief","copilot_get_intraday_pulse"].map(name=>({name,parameters:{type:"object"}}));
  tools[0].parameters.properties={action:{enum:["status","connect","connect_workspace","defer","disconnect","cancel"]}};
  tools.push({name:"copilot_watch_automation",parameters:{properties:{action:{enum:["status","enable","disable"]}}}});
  writeFileSync(join(dir,"weixin-admin/workspace-tools.json"),JSON.stringify(tools));
  const plugin=(await import(join(dir,"weixin-admin/index.mjs"))).default;
  const mod=join(dir,"auth.mjs"),investorFile=join(dir,"investor.json");
  writeFileSync(mod,`
    export function loadWeixinAccount(){return {token:"token",userId:"Owner"}}
    export function requesterMcpOAuthIdentity(name,url,ctx){
      if (name==="stock-workspace-1" && ctx.requesterSenderId==="Bob") return {principal:"requester",friend:true};
      if (name!=="stock-workspace" || ctx.requesterSenderId!=="Owner" || ctx.agentAccountId!=="bot") throw Error();
      return {principal:"requester"};
    }
    export function resolveMcpOAuthAccessToken({identity}){return identity.friend?"friend-token":"owner-token"}
    export function recordMcpOAuthAuthorizationRequired(){}`);
  writeFileSync(investorFile, JSON.stringify({port:31940,gatewayPort:31941,accountHash:hash(account),
    senderHash:hash(sender),secret:"a".repeat(40),identityModule:mod,oauthModule:mod,
    contacts:{secret:"e".repeat(43),accountsModule:mod,channels:[{name:"stock-workspace-1",secret:"b".repeat(40)}]}}),{mode:0o600});
  const config={workspace:true,investorFile}, hooks={}, prompts=[];
  const server={url:origin+"/mcp",auth:"oauth",oauth:{identity:"per-requester",scope:"workspace"},
    headers:{"X-Stock-Transport":"s".repeat(40)}};
  const cfg={gateway:{bind:"loopback",publicOrigin:gateway},session:{dmScope:"per-account-channel-peer"},
    channels:{[channel]:{enabled:true}},plugins:{entries:{"stock-weixin-admin":{enabled:true,config}}},
    bindings:[{type:"route",agentId:"stock-copilot",match:{channel,accountId:account}}],
    mcp:{servers:{[name]:server,"stock-workspace-1":{...server,headers:{"X-Stock-Transport":"t".repeat(40)}}}}};
  let factory,allowed=[],changed=false,confirmed=false;
  plugin.register({pluginConfig:config,registerService(s){assert.equal(s.id,"stock-watch");},on(n,fn){hooks[n]=fn;},registerTool(fn,opts){
    factory=fn;
    assert.deepEqual(opts.names,tools.map(t=>t.name));
  },runtime:{channel:{pairing:{readAllowFromStore:()=>allowed},outbound:{loadAdapter:()=>({
    sendText:async msg=>{prompts.push(msg);return {channel,messageId:"receipt"};}
  })}}}});
  const host={agentId:"stock-copilot",agentAccountId:account,messageChannel:channel,sessionKey,
    getRuntimeConfig:()=>cfg,deliveryContext:{to:sender,channel,accountId:account}};
  assert.equal(factory({...host,backgroundRun:true}),null);
  assert.equal(factory({...host,requesterSenderId:"other"}),null);
  assert.equal(factory({...host,sessionKey:"other"}),null);
  const lower=factory({...host,deliveryContext:{...host.deliveryContext,to:"owner"}});
  const [connection,brief]=factory(host);
  const send=async (Body,extra={})=>{
    let text;
    const result=await hooks.reply_dispatch({sendPolicy:"allow",ctx:{Provider:channel,AccountId:account,From:sender,To:sender,
      ChatType:"direct",OriginatingChannel:channel,OriginatingTo:sender,Timestamp:Date.now()+100,Body,
      SessionKey:sessionKey,MessageSidFull:"evt",...extra}},
      {cfg,dispatcher:{sendFinalReply(msg){text=msg.text;return true;},getQueuedCounts(){return {};}}});
    return result?.handled ? text ?? "handled" : undefined;
  };
  const args={sync_first:true,redact_identifiers:true}, full={accounts:["a".repeat(4000)],total_cash_cny:0};
  let enrolled=false,deferred=false,cancelled=false;
  const fetch=t.mock.method(globalThis,"fetch",async(url,opts)=>{
    const body=JSON.parse(opts.body);
    if (url.startsWith(origin+"/weixin/contact")) {
      assert.deepEqual(body,{account,sender:"Bob"});
      if (url===origin+"/weixin/contact") enrolled=true;
      return Response.json(enrolled?{bridge:hash("b".repeat(40))}:{});
    }
    if (url===origin+"/weixin/public") {
      assert.equal(body.sender,"Bob");
      if (body.name==="copilot_get_intraday_pulse") return Response.json({market:body.arguments.symbols});
      assert.equal(body.name,connection.name);
      if (body.arguments.action==="defer") deferred=true;
      return Response.json({state:"needs_workspace",broker_prompt_deferred:deferred});
    }
    if (url===server.url && opts.headers.Authorization==="Bearer friend-token") {
      assert.equal(opts.headers["X-Stock-Transport"],"t".repeat(40));
      const status = body.params.name==="copilot_status";
      if (body.params.arguments.action==="defer") deferred=true;
      return Response.json({result:{structuredContent:status?
        {workspace_access:true,connected:true,mode:"server",environment:"weixin"}:
        {state:"needs_broker",host_action:body.params.arguments.action==="connect"?"connect_broker":null,
          broker_prompt_deferred:deferred}}});
    }
    if (url===origin+"/weixin" && body.sender==="Bob") {
      assert.equal(opts.headers.Authorization,"Bearer "+"b".repeat(40));
      assert.equal(opts.headers["X-Stock-Access-SHA256"],hash("friend-token"));
      if (body.text==="授权账本") return Response.json({phone:true,text:"private/open?ticket=secret"});
      cancelled=body.text==="取消账本";
      return Response.json({text:"已取消"});
    }
    if (url===origin+"/weixin") {
      if (body.text==="开启盯盘" || body.text.startsWith("确认盯盘 ") || body.text==="取消盯盘") {
        assert.equal(opts.headers["X-Stock-Access-SHA256"],hash("owner-token"));
        if (body.text==="开启盯盘") return Response.json({text:"自动盯盘核对",watchAction:"c".repeat(32)});
        if (body.text==="取消盯盘") return Response.json({text:"已取消申请"});
        assert.equal(body.text,"确认盯盘 "+"c".repeat(32));
        return Response.json({text:"委托已开启",watchGrant:"d".repeat(64),until:Math.ceil(Date.now()/1000)+600});
      }
      if (body.text==="解绑") return Response.json({text:"核对断开",unlinkAction:"f".repeat(12)});
      confirmed=body.text==="确认解绑 "+"f".repeat(12);
      return Response.json({text:"已断开"});
    }
    assert.equal(url,server.url);
    assert.equal(opts.headers.Authorization,"Bearer owner-token");
    if (body.params.name==="copilot_watch_automation")
      return Response.json({result:{structuredContent:{state:"disabled",
        host_action:body.params.arguments.action==="enable"?"watch_enable":null}}});
    if (body.params.name==="copilot_status")
      return Response.json({result:{structuredContent:{workspace_access:true,connected:true,mode:"server",environment:"weixin"}}});
    if (body.params.name===connection.name)
      return Response.json({result:{structuredContent:{state:"ready",host_action:"disconnect_workspace"}}});
    assert.deepEqual(body.params,{name:brief.name,arguments:args});
    if (changed) allowed=["other"];
    return Response.json({result:{structuredContent:full}});
  });
  const run=async(tool,args)=>JSON.parse((await tool.execute("id",args)).content[0].text);
  assert.ok((await run(lower[1],{})).error);
  for (const body of ["我的持仓","帮我接入账本","好啊","确认","暂时不用","拒绝","我还没装投资账本","账本分析","取消"])
    assert.equal(await send(body),undefined);
  assert.equal(fetch.mock.callCount(),0);
  assert.deepEqual(await run(brief,args),full);
  assert.ok((await run(connection,{action:"connect"})).error);
  assert.equal(prompts.length,0);
  assert.deepEqual(await run(connection,{action:"disconnect"}),{state:"pending",step:"unlink",interaction:"prompt_sent"});
  assert.deepEqual(await run(connection,{}),{state:"pending",step:"unlink",host_action:null});
  assert.equal(prompts[0].text,"核对断开");
  assert.equal(prompts[0].to,sender);
  assert.equal(await send("好啊"),undefined);
  assert.match(await send("确认",{Timestamp:Date.now()-1000}),/没有可确认/);
  assert.match(await send("确认",{ReplyToId:"ref"}),/单独回复/);
  assert.match(await send("确认解绑 ffffffffffff"),/勿转发/);
  assert.equal(confirmed,false);
  assert.equal(await send("确认"),"已断开");
  assert.equal(confirmed,true);
  assert.equal(await send("确认"),undefined);
  const watch=factory(host).at(-1);
  assert.ok((await run(watch,{action:"enable",sender:"Owner"})).error);
  assert.equal((await run(watch,{action:"enable"})).step,"watch");
  assert.equal(prompts.at(-1).text,"自动盯盘核对");
  assert.equal(await send("取消"),"已取消申请");
  assert.deepEqual(await run(watch,{action:"enable"}),{state:"pending",step:"watch",interaction:"prompt_sent"});
  assert.match(await send("确认盯盘 "+"c".repeat(32)),/原私聊/);
  assert.match(await send("确认",{SenderId:"Bob"}),/无法验证/);
  assert.match(await send("确认",{ReplyToId:"ref"}),/勿引用/);
  assert.equal(await send("确认"),"委托已开启");
  assert.equal(await send("确认"),undefined);
  const jobs=investorFile+".watch";
  const [filename]=readdirSync(jobs);
  assert.equal(statSync(join(jobs,filename)).mode & 0o777,0o600);
  const saved=readFileSync(join(jobs,filename),"utf8");
  const {binding,until,...job}=JSON.parse(saved);
  assert.match(binding,/^[a-f0-9]{64}$/);
  assert.deepEqual(job,{account,sender,name,token:"d".repeat(64)});
  assert.ok(!JSON.stringify(prompts).includes("d".repeat(64)));
  changed=true;
  assert.ok((await run(brief,args)).error);
  const count=fetch.mock.callCount();
  assert.ok((await run(brief,args)).error);
  assert.equal(fetch.mock.callCount(),count);

  allowed=["Owner","Bob"];
  const friend=factory({...host,sessionKey:sessionKey.replace("owner","bob"),requesterSenderId:"Bob",
    deliveryContext:{...host.deliveryContext,to:"Bob"}});
  const ask=action=>run(friend[0],{action});
  assert.deepEqual(await run(friend[2],{symbols:"MARKET"}),{market:"MARKET"});
  assert.ok((await ask("defer")).broker_prompt_deferred);
  assert.ok((await run(friend[1],{})).broker_prompt_deferred);
  assert.equal(enrolled,false);
  const pending=await ask("connect");
  assert.deepEqual(pending,{state:"pending",step:"phone",interaction:"prompt_sent"});
  assert.equal(prompts.at(-1).to,"Bob");
  assert.match(prompts.at(-1).text,/ticket=/);
  assert.match(await send("核对授权 11111111"),/失效/);
  assert.match(await send("确认",{ReplyToBody:"核对授权 11111111"}),/勿转发/);
  assert.equal((await ask("defer")).interaction,"cancel_requested");
  assert.ok(cancelled);
  assert.equal((await ask("status")).state,"needs_broker");
  deferred=cancelled=false;
  assert.equal((await ask("connect")).step,"phone");
  assert.ok((await ask("cancel")).broker_prompt_deferred);
  assert.ok(cancelled && deferred);
});
