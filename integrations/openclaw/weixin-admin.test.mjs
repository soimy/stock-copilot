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

test("business questions stay with the agent while proofs and URLs stay out of chat", async t => {
  const dir = mkdtempSync(join(tmpdir(),"stock-investor-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const file = join(dir,"investor.json");
  const hash = value => createHash("sha256").update(value).digest("hex");
  const sender = "OwNeR@im.wechat", account = "wx-im-bot", channel = "openclaw-weixin";
  writeFileSync(file, JSON.stringify({secret:"x".repeat(48),port:31940,gatewayPort:31941,
    accountHash:hash(account),senderHash:hash(sender)}),{mode:0o600});
  let hook, reply;
  plugin.register({pluginConfig:{investorFile:file},on(name,fn){hook=fn;}});
  const ctx = {Provider:channel,OriginatingChannel:channel,ChatType:"direct",AccountId:account,
    From:sender,To:sender,OriginatingTo:sender,MessageSidFull:"1001",Timestamp:Date.now(),
    SessionKey:"agent:stock-copilot:"+channel+":"+account+":direct:"+sender.toLowerCase(),Body:"投资接入"};
  const host={cfg:{},dispatcher:{sendFinalReply(p){reply=p.text;return true;},getQueuedCounts(){return {};}}};
  const call=overrides=>hook({ctx:{...ctx,...overrides},sendPolicy:"allow"},host);
  const fetch=t.mock.method(globalThis,"fetch",async()=>{throw Error("unexpected request")});
  for (const Body of ["我的持仓","偏好 保守","投资接入","开启记忆","授权账本","今日流水","关闭账本分析"])
    assert.equal(await call({Body}),undefined);
  for (const Body of ["https://example.org/broker/oauth/callback?code=mock", "核对授权 https://example.org/?state=synthetic",
    "请帮我打开 https://example.org/open?ticket=test"]) {
    assert.equal((await call({Body})).handled,true);
    assert.match(reply,/请勿发送浏览器地址/);
  }
  for (const message of [{Body:"00001234"}, {Body:"帮我看看",ReplyToBody:"１２３４５６７８"}, {Body:"20261221"}]) {
    assert.equal((await call(message)).handled,true);
    assert.match(reply,/整条指令.*日期/);
  }
  assert.equal(await call({Body:"查询 20261221 收盘数据"}),undefined);
  for (const message of [
    {Body:"能帮忙看看吗",ReplyToBody:"https://example.org/open?ticket=test"},
    {Body:null,ReplyToQuoteText:"核对授权 12345678"},
    {Body:"好的",ReplyToBody:"确认账本 123456abcdef"},
    {Body:"同花顺 · 快照 2026-12-21 · 共 1 个账户\n确认账本 123456abcdef\n账户不符 123456abcdef"},
    {Body:"这个要回复吗？核对授权 12345678"},
    {Body:"确认账本 123456abcdef 这样就行吗"},
    {Body:"核对授权 12345678",ReplyToIsQuote:true},
  ]) assert.equal((await call(message)).handled,true);
  assert.equal(fetch.mock.callCount(),0);
});

test("DM consent keeps the authorization request and callback on the two pinned listeners", async t => {
  const {investorReply} = await import("./weixin-admin/investor.mjs");
  const dir = mkdtempSync(join(tmpdir(),"stock-dm-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const mod = join(dir,"mock.mjs");
  const origin = "http://127.0.0.1:31940", gateway = "http://127.0.0.1:31941";
  const redirect = gateway + "/oauth/mcp/callback";
  const params = new URLSearchParams({scope:"workspace",redirect_uri:redirect,resource:origin+"/mcp",code_challenge_method:"S256"});
  writeFileSync(mod, `
    export const requesterMcpOAuthIdentity = () => ({principal:"requester"});
    export const startMcpOAuthAuthorization = () => ({status:"redirect",authorizationUrl:"${origin}/authorize?${params}"});
    export const resolveMcpOAuthAccessToken = () => "test-token";
  `);
  const pin={name:"stock-workspace",port:31940,gatewayPort:31941,secret:"b".repeat(40),identityModule:mod,oauthModule:mod};
  const cfg={gateway:{publicOrigin:gateway},mcp:{servers:{"stock-workspace":{
    url:origin+"/mcp",auth:"oauth",oauth:{identity:"per-requester",scope:"workspace"},headers:{"X-Stock-Transport":"p".repeat(40)}}}}};
  const ctx={AccountId:"bot",From:"user",MessageSidFull:"evt",Timestamp:Date.now(),Body:"投资接入"};
  let callback = "https://wrong.invalid";
  const status = {workspace_access:true,connected:true,ready:true,mode:"server",environment:"weixin"};
  const fetch = t.mock.method(globalThis,"fetch",async (url,opts)=>{
    const u=new URL(url);
    if (u.origin === gateway) {
      assert.equal(opts.redirect,"error");
      assert.equal(opts.headers,undefined);
      return new Response("ok");
    }
    assert.equal(u.origin,origin);
    if (u.pathname==="/weixin") {
      if (opts.headers["X-Stock-Access-SHA256"]) {
        assert.equal(opts.headers["X-Stock-Access-SHA256"], createHash("sha256").update("test-token").digest("hex"));
        assert.equal(opts.headers.Authorization, "Bearer "+pin.secret);
        assert.equal(JSON.parse(opts.body).text,ctx.Body.startsWith("确认连接 ") ? "授权账本" : ctx.Body);
        return Response.json({text:"账本核验"});
      }
      return Response.json(ctx.Body==="投资接入"?{connect:"attempt"}:{callback});
    }
    if (u.pathname==="/authorize") {
      assert.equal(opts.redirect,"manual");
      return Response.redirect(origin+"/consent?flow="+"x".repeat(43),302);
    }
    if (u.pathname==="/consent") {
      assert.equal(opts.headers["X-Stock-Attempt"],"attempt");
      return Response.json({text:"核对请求",connectAction:"12345678"});
    }
    assert.equal(u.pathname,"/mcp");
    assert.equal(opts.headers.Authorization,"Bearer test-token");
    return Response.json({result:{structuredContent:status}});
  });
  assert.equal((await investorReply(ctx,pin,cfg)).text,"核对请求");
  ctx.Body="确认连接 12345678";
  await assert.rejects(investorReply(ctx,pin,cfg),/Invalid callback/);
  assert.equal(fetch.mock.callCount(),4);
  callback=redirect+"?code=test&state=mock&iss="+encodeURIComponent(origin);
  assert.match((await investorReply(ctx,pin,cfg)).text,/已连接/);
  Object.assign(status,{ready:false,connection_state:"needs_reauthorization",broker_available:true});
  assert.match((await investorReply(ctx,pin,cfg,"workspace_only")).text,/投资记忆/);
  assert.equal((await investorReply(ctx,pin,cfg)).text,"账本核验");
  status.broker_available=false;
  assert.match((await investorReply(ctx,pin,cfg)).text,/投资记忆/);
  for (ctx.Body of ["授权账本","核对授权 12345678","初始化进度","账本进度","继续初始化",
    "账户不符 123abc123abc","确认账本 456def456def","取消账本"]) {
    const count = fetch.mock.callCount();
    assert.equal((await investorReply(ctx,pin,cfg)).text,"账本核验");
    assert.equal(fetch.mock.callCount(),count+2);
    const [status, direct] = fetch.mock.calls.slice(-2);
    assert.equal(status.arguments[0],origin+"/mcp");
    assert.equal(status.arguments[1].body.includes(ctx.Body),false);
    assert.equal(direct.arguments[0],origin+"/weixin");
    assert.equal(direct.arguments[1].redirect,"error");
  }
});

test("only an exact paired or explicitly allowed contact gets its own channel", async t => {
  const {acceptedContact} = await import("./weixin-admin/investor.mjs");
  const dir = mkdtempSync(join(tmpdir(),"stock-contact-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const mod = join(dir,"accounts.mjs");
  writeFileSync(mod,'export const loadWeixinAccount = id=>id==="legacy"?{token:"s"}:{token:"s",userId:"Bob"};');
  const alice = "a".repeat(40), bob = "b".repeat(40);
  const file = {port:31940,secret:alice,contacts:{secret:"x".repeat(40),accountsModule:mod,
    channels:[{name:"stock-workspace-1",secret:bob}]}};
  let allowed=[];
  const runtime = {channel:{pairing:{async readAllowFromStore(){return allowed;}}}};
  const fetch=t.mock.method(globalThis,"fetch",async(url,{body,headers})=>{
    assert.equal(url,"http://127.0.0.1:31940/weixin/contact");
    assert.equal(headers.Authorization,"Bearer "+file.contacts.secret);
    assert.deepEqual(JSON.parse(body),{account:"bot",sender:allowed[0] ?? "Bob"});
    return Response.json({bridge:createHash("sha256").update(bob).digest("hex")});
  });
  const check=(From, AccountId="bot")=>acceptedContact({From,AccountId},file,runtime,true);
  assert.equal(await check("Bob","legacy"),undefined);
  assert.equal(await check("bob"),undefined);
  allowed=["*"];
  assert.equal(await check("Bob"),undefined);
  allowed=["Other"];
  assert.equal(await check("Bob"),undefined);
  assert.equal(fetch.mock.callCount(),0);
  allowed=["Other"];
  assert.equal((await check("Other")).secret,bob);
  allowed=[];
  assert.equal((await check("Bob")).name,"stock-workspace-1");
  file.contacts.channels.push({...file.contacts.channels[0]});
  assert.equal(await check("Bob"),undefined);
  assert.equal(fetch.mock.callCount(),2);
});

test("cancel, stale delivery and missing acknowledgement never arm confirmation", async () => {
  const {createOnboarding} = await import("./weixin-admin/onboarding.mjs");
  for (const mode of ["cancel","lost"]) {
    const handle=createOnboarding(), sync=Promise.withResolvers();
    const calls=[],sent=[];
    const send=(Body,action)=>handle({Body,From:"Bob",AccountId:"bot",Timestamp:Date.now()+100}, {name:"one"},
      async text=>{
        calls.push(text);
        if (text==="授权账本") return {phone:true,text:"link"};
        if (text==="取消账本") return {text:"已取消"};
        return sync.promise;
      }, async text=>{sent.push(text);return text==="link";},action);
    await send("", "connect_broker");
    await send("核对授权 12345678");
    if (mode==="cancel") assert.equal(await send("取消"),"已取消");
    sync.resolve({action:"123456789abc",text:"card"});
    await new Promise(resolve=>setImmediate(resolve));
    assert.match(await send("确认"),/没有可确认/);
    if (mode==="lost") {
      assert.equal(await send("取消"),"已取消");
      assert.equal(calls.at(-1),"取消账本");
    }
    assert.deepEqual(sent, mode==="cancel"?["link"]:["link","card","本次接入未完成。需要时可以重新申请接入投资账本。"]);
    assert.ok(!calls.some(text=>text.startsWith("确认账本")));
  }
});

test("workspace requests skip completed steps and only delivered DM replies can confirm",async () => {
  const {createOnboarding} = await import("./weixin-admin/onboarding.mjs");
  const receive=createOnboarding(), calls=[], delivered=[];
  let ok=true;
  const send=(Body,hostAction,From="Bob",Timestamp=Date.now()+100) =>
    receive({AccountId:"bot",From,Body,Timestamp},{name:"workspace"}, async (text,purpose)=>{
      calls.push([text,purpose]);
      if (text==="投资接入") return {connectAction:"12345678",text:"同意整个工作区"};
      if (text==="解绑") return {unlinkAction:"123456789abc",text:"断开整个工作区"};
      if (text==="核对变更") return {changeAction:"a".repeat(24),text:"核对差异"};
      if (text==="授权账本") return {phone:true,text:"私密链接"};
      return {text:"完成"};
    },async text=>{delivered.push(text);return ok;},hostAction);
  await send("帮我接入投资账本","connect_workspace");
  assert.match(await send("确认","connect_workspace"),/正在进行/);
  assert.match(await send("确认",undefined,"bob"),/没有可确认/);
  assert.match(await send("确认",undefined,"Bob",1),/没有可确认/);
  assert.equal(calls.length,1);
  assert.equal(await send("确认"),"完成");
  assert.deepEqual(calls.at(-1),["确认连接 12345678","workspace"]);
  assert.equal(await send("接入账本","connect_broker"),undefined);
  assert.equal(delivered.at(-1),"私密链接");
  assert.equal(calls.at(-1)[0],"授权账本");
  await send("不接了","cancel");
  assert.equal(calls.at(-1)[0],"取消账本");
  await send("核对变化","review_accounts");
  await send("取消");
  assert.equal(calls.at(-1)[0],"取消变更");
  ok=false;
  await send("断开我的连接","disconnect_workspace");
  assert.match(await send("确认"),/没有可确认/);
  ok=true;
  await send("断开我的连接","disconnect_workspace");
  assert.equal(await send("确认"),"完成");
  assert.equal(calls.at(-1)[0],"确认解绑 123456789abc");
  assert.match(await send("确认"),/没有可确认/);
  assert.ok(delivered.every(text=>!/[0-9a-f]{8}/.test(text)));
});
