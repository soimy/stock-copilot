import test from "node:test";
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {cpSync,mkdtempSync,rmSync,writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";

const hash = s=>createHash("sha256").update(s).digest("hex");
const channel="openclaw-weixin", account="bot", sender="Owner", name="stock-workspace";
const gateway="http://127.0.0.1:31941", origin="http://127.0.0.1:31940";
const sessionKey="agent:stock-copilot:"+channel+":bot:direct:owner";

test("only the pinned owner uses shared schemas, requester OAuth and trusted prompts",async t=>{
  const dir=mkdtempSync(join(tmpdir(),"workspace-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  for (const file of ["weixin-admin","weixin.mjs"])
    cpSync(new URL(file,import.meta.url),join(dir,file),{recursive:true});
  const tools=["copilot_connection","copilot_get_daily_brief"].map(name=>({name,parameters:{type:"object"}}));
  tools[0].parameters.properties={action:{enum:["status","connect","disconnect","cancel"]}};
  writeFileSync(join(dir,"weixin-admin/workspace-tools.json"),JSON.stringify(tools));
  const plugin=(await import(join(dir,"weixin-admin/index.mjs"))).default;
  const mod=join(dir,"auth.mjs"),investorFile=join(dir,"investor.json");
  writeFileSync(mod,`
    export function loadWeixinAccount(){return {token:"token",userId:"Owner"}}
    export function requesterMcpOAuthIdentity(name,url,ctx){
      if (name!=="stock-workspace" || ctx.requesterSenderId!=="Owner" || ctx.agentAccountId!=="bot") throw Error();
      return {principal:"requester"};
    }
    export function resolveMcpOAuthAccessToken(){return "owner-token"}
    export function recordMcpOAuthAuthorizationRequired(){}`);
  writeFileSync(investorFile, JSON.stringify({port:31940,gatewayPort:31941,accountHash:hash(account),
    senderHash:hash(sender),secret:"a".repeat(40),identityModule:mod,oauthModule:mod,
    contacts:{ledger:false,ownerPortfolio:true,accountsModule:mod,channels:[]}}),{mode:0o600});
  const config={personal:true,workspace:true,investorFile}, hooks={}, prompts=[];
  const server={url:origin+"/mcp",auth:"oauth",oauth:{identity:"per-requester",scope:"workspace"},
    headers:{"X-Stock-Transport":"s".repeat(40)}};
  const cfg={gateway:{bind:"loopback",publicOrigin:gateway},session:{dmScope:"per-account-channel-peer"},
    channels:{[channel]:{enabled:true}},plugins:{entries:{"stock-weixin-admin":{enabled:true,config}}},
    bindings:[{type:"route",agentId:"stock-copilot",match:{channel,accountId:account}}],
    mcp:{servers:{"stock-investor":server,[name]:server}}};
  let factory,allowed=[],changed=false,confirmed=false;
  plugin.register({pluginConfig:config,on(n,fn){hooks[n]=fn;},registerTool(fn,opts){
    factory=fn;
    assert.deepEqual(opts.names,["stock_context",...tools.map(t=>t.name)]);
  },runtime:{channel:{pairing:{readAllowFromStore:()=>allowed},outbound:{loadAdapter:()=>({
    sendText:async msg=>{prompts.push(msg);return {channel,messageId:"receipt"};}
  })}}}});
  const host={agentId:"stock-copilot",agentAccountId:account,messageChannel:channel,sessionKey,
    getRuntimeConfig:()=>cfg,deliveryContext:{to:sender,channel,accountId:account}};
  assert.equal(factory({...host,backgroundRun:true}),null);
  assert.equal(factory({...host,requesterSenderId:"other"}),null);
  assert.equal(factory({...host,sessionKey:"other"}),null);
  assert.equal(factory({...host,deliveryContext:{...host.deliveryContext,to:"owner"}}).name,"stock_context");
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
  const fetch=t.mock.method(globalThis,"fetch",async(url,opts)=>{
    const body=JSON.parse(opts.body);
    if (url===origin+"/weixin") {
      if (body.text==="解绑") return Response.json({text:"核对断开",unlinkAction:"f".repeat(12)});
      confirmed=body.text==="确认解绑 "+"f".repeat(12);
      return Response.json({text:"已断开"});
    }
    assert.equal(url,server.url);
    assert.equal(opts.headers.Authorization,"Bearer owner-token");
    if (body.params.name===connection.name)
      return Response.json({result:{structuredContent:{state:"ready",host_action:"disconnect_workspace"}}});
    assert.deepEqual(body.params,{name:brief.name,arguments:args});
    if (changed) allowed=["other"];
    return Response.json({result:{structuredContent:full}});
  });
  const run=async(tool,args)=>JSON.parse((await tool.execute("id",args)).content[0].text);
  for (const body of ["我的持仓","帮我接入账本","好啊","确认","暂时不用","取消"])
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
  assert.match(await send("确认解绑 ffffffffffff"),/勿发送/);
  assert.equal(confirmed,false);
  assert.equal(await send("确认"),"已断开");
  assert.equal(confirmed,true);
  assert.equal(await send("确认"),undefined);
  changed=true;
  assert.ok((await run(brief,args)).error);
  const count=fetch.mock.callCount();
  assert.ok((await run(brief,args)).error);
  assert.equal(fetch.mock.callCount(),count);
});
