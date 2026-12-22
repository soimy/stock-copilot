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

test("investment login is independent of the administrator and bound to a verified DM", async t => {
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
  const server={url:"http://127.0.0.1:31940/mcp",auth:"oauth",oauth:{identity:"per-requester"},
    headers:{"X-Stock-Transport":"p".repeat(48)}};
  const host={cfg:{mcp:{servers:{"stock-investor":server}},gateway:{bind:"loopback",publicOrigin:"http://127.0.0.1:31941"},
    session:{dmScope:"per-account-channel-peer"}},
    dispatcher:{sendFinalReply(p){reply=p.text;return true;},getQueuedCounts(){return {final:1};}}};
  const call = overrides => hook({ctx:{...ctx,...overrides},sendPolicy:"allow"},host);
  const fetch = t.mock.method(globalThis,"fetch",async () => Response.json({text:"已确认"}));
  for (const bad of [{From:sender.toLowerCase()},{ReplyToId:"abc"},{ChatType:"group"},{Body:"管理员接入"},
    {SessionKey:"agent:main:main"},{MediaPath:"image"}]) assert.equal((await call(bad)).handled,true);
  server.oauth.identity="operator";
  assert.equal((await call({})).handled,true);
  assert.equal(fetch.mock.callCount(),0);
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
  server.oauth.identity="per-requester";
  assert.equal((await call({Body:"确认连接 12345678"})).handled,true);
  assert.equal(reply,"已确认");
  const [url,opts] = fetch.mock.calls[0].arguments;
  assert.equal(url,"http://127.0.0.1:31940/weixin");
  assert.equal(JSON.parse(opts.body).sender,sender);
  assert.equal(opts.redirect,"error");
});

test("DM consent keeps the authorization request and callback on the two pinned listeners", async t => {
  const {investorReply} = await import("./weixin-admin/investor.mjs");
  const dir = mkdtempSync(join(tmpdir(),"stock-dm-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const mod = join(dir,"mock.mjs");
  const origin = "http://127.0.0.1:31940", gateway = "http://127.0.0.1:31941";
  const redirect = gateway + "/oauth/mcp/callback";
  const params = new URLSearchParams({redirect_uri:redirect,resource:origin+"/mcp",code_challenge_method:"S256"});
  writeFileSync(mod, `
    export const requesterMcpOAuthIdentity = () => ({principal:"requester"});
    export const startMcpOAuthAuthorization = () => ({status:"redirect",authorizationUrl:"${origin}/authorize?${params}"});
    export const resolveMcpOAuthAccessToken = () => "test-token";
  `);
  const pin={port:31940,gatewayPort:31941,secret:"b".repeat(40),identityModule:mod,oauthModule:mod};
  const cfg={gateway:{publicOrigin:gateway},mcp:{servers:{"stock-investor":{
    url:origin+"/mcp",auth:"oauth",oauth:{identity:"per-requester"},headers:{"X-Stock-Transport":"p".repeat(40)}}}}};
  const ctx={AccountId:"bot",From:"user",MessageSidFull:"evt",Timestamp:Date.now(),Body:"投资接入"};
  let callback = "https://wrong.invalid";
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
        assert.equal(JSON.parse(opts.body).text,ctx.Body);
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
      return Response.json({text:"核对请求"});
    }
    assert.equal(u.pathname,"/mcp");
    assert.equal(opts.headers.Authorization,"Bearer test-token");
    return Response.json({result:{structuredContent:{connected:true,mode:"server",environment:"weixin",text:"已连接"}}});
  });
  assert.equal(await investorReply(ctx,pin,cfg),"核对请求");
  ctx.Body="确认连接 12345678";
  await assert.rejects(investorReply(ctx,pin,cfg),/Invalid callback/);
  assert.equal(fetch.mock.callCount(),4);
  callback=redirect+"?code=test&state=mock&iss="+encodeURIComponent(origin);
  assert.equal(await investorReply(ctx,pin,cfg),"已连接");
  for (ctx.Body of ["授权账本","核对授权 12345678","初始化进度","账本进度","继续初始化",
    "账户不符 123abc123abc","确认账本 456def456def","取消账本"]) {
    const count = fetch.mock.callCount();
    assert.equal(await investorReply(ctx,pin,cfg),"账本核验");
    assert.equal(fetch.mock.callCount(),count+2);
    const [status, direct] = fetch.mock.calls.slice(-2);
    assert.equal(status.arguments[0],origin+"/mcp");
    assert.equal(status.arguments[1].body.includes(ctx.Body),false);
    assert.equal(direct.arguments[0],origin+"/weixin");
    assert.equal(direct.arguments[1].redirect,"error");
  }
});

test("two verified routes use distinct bridges and requester tokens, only owner may approve", async t => {
  const dir = mkdtempSync(join(tmpdir(),"stock-friends-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const investorFile = join(dir,"investor.json"), bridgeFile = join(dir,"admin.json");
  const mod = join(dir,"identity.mjs");
  writeFileSync(mod, `
    export const requesterMcpOAuthIdentity = (name, url, src) => ({principal:"requester",
      token:[name,src.agentAccountId,src.requesterSenderId].join("/")});
    export const resolveMcpOAuthAccessToken = ({identity}) => identity.token;
  `);
  const hash = v => createHash("sha256").update(v).digest("hex");
  const owner = {accountHash:hash("one"),senderHash:hash("Alice"),secret:"a".repeat(43)};
  const friend = {accountHash:hash("two"),senderHash:hash("Bob"),secret:"b".repeat(43)};
  const pin = {...owner, friends:[friend], port:31940, gatewayPort:31941, identityModule:mod, oauthModule:mod};
  const admin = {...owner, secret:"c".repeat(43), port:31940, investorApprovals:true, friends:[friend]};
  const write = (file, data) => writeFileSync(file, JSON.stringify(data), {mode:0o600});
  write(investorFile, pin);
  write(bridgeFile, admin);
  const server = key => ({url:"http://127.0.0.1:31940/mcp",auth:"oauth",oauth:{identity:"per-requester"},
    headers:{"X-Stock-Transport":key.repeat(43)}});
  const name = "stock-investor-" + hash(friend.accountHash + friend.senderHash).slice(0,12);
  const servers = {"stock-investor":server("x"), [name]:server("y")};
  const cfg = {gateway:{bind:"loopback",publicOrigin:"http://127.0.0.1:31941"},
    session:{dmScope:"per-account-channel-peer"},mcp:{servers}};
  let hook;
  plugin.register({pluginConfig:{investorFile,bridgeFile},on(_,fn){hook=fn;}});
  async function call(account,sender,body,extra={}) {
    let result;
    const channel = "openclaw-weixin";
    const ctx = {Provider:channel,OriginatingChannel:channel,ChatType:"direct",AccountId:account,From:sender,
      To:sender,OriginatingTo:sender,MessageSidFull:"test",Timestamp:Date.now(),Body:body,...extra,
      SessionKey:`agent:stock-copilot:${channel}:${account}:direct:${sender.toLowerCase()}`};
    await hook({ctx,sendPolicy:"allow"},{cfg,dispatcher:{
      sendFinalReply({text}){result=text;return true;},getQueuedCounts(){return {final:1};}}});
    return result;
  }
  const fetch = t.mock.method(globalThis,"fetch",async (url,{headers,body})=>{
    if (url.endsWith("/mcp")) {
      const key = headers["X-Stock-Transport"];
      const expected = key === "x".repeat(43) ? "stock-investor/one/Alice" : name + "/two/Bob";
      assert.equal(headers.Authorization, "Bearer " + expected);
      return Response.json({result:{structuredContent:{connected:true,mode:"server",environment:"weixin"}}});
    }
    const {account,sender,text} = JSON.parse(body);
    if (text === "初始化进度") {
      const first = account === "one";
      assert.equal(headers.Authorization,"Bearer "+(first?owner:friend).secret);
      assert.equal(headers["X-Stock-Access-SHA256"], hash([first?"stock-investor":name,account,sender].join("/")));
      return Response.json({text:sender});
    }
    assert.equal(headers.Authorization,"Bearer "+admin.secret);
    return Response.json({text:"仅审批"});
  });
  const progress = (a,b) => call(a,b,"初始化进度");
  assert.deepEqual(await Promise.all([progress("one","Alice"),progress("two","Bob")]),["Alice","Bob"]);
  const decision = "通过 012345abcdef deadbeef";
  assert.equal(await call("one","Alice",decision),"仅审批");
  assert.equal(fetch.mock.callCount(),5);
  for (const [a,b] of [["two","Alice"],["one","Bob"],["two","bob"],["unknown","Bob"]])
    assert.match(await progress(a,b),/仅限/);
  assert.match(await call("two","Bob",decision),/仅限/);
  assert.match(await call("one","Alice",decision,{ReplyToId:"x"}),/仅限/);
  assert.equal(await call("one","Alice","https://example.org/quote?code=600000"),undefined);
  for (const text of ["今天收到核对词 deadbeef","核对词是 deadbeef","012345abcdef deadbeef","申请号：012345abcdef，deadbeef"]) {
    assert.match(await call("one","Alice",text),/请勿转发/);
    assert.match(await call("one","Alice","好的",{ReplyToQuoteText:text}),/请勿转发/);
  }
  assert.match(await call("one","Alice","好的",{ReplyToBody:"通过：012345abcdef deadbeef"}),/请勿转发/);
  assert.match(await call("one","Alice","好的",{ReplyToBody:decision}),/请勿转发/);
  write(investorFile,{...pin,contacts:{}});
  assert.match(await call("one","Alice","如何邀请"),/无需再发邀请码/);
  assert.match(await call("one","Alice","邀请"),/授权账本/);
  write(investorFile,pin);
  write(bridgeFile,{...admin,port:31942});
  assert.match(await call("one","Alice",decision),/暂不可用/);
  servers[name].enabled=false;
  assert.match(await progress("two","Bob"),/暂不可用/);
  delete servers[name];
  assert.match(await progress("two","Bob"),/暂不可用/);
  write(investorFile,{...pin,friends:[friend,friend]});
  assert.match(await progress("one","Alice"),/暂不可用/);
  assert.equal(fetch.mock.callCount(),5);
});

test("only an exact paired or explicitly allowed contact gets its own channel", async t => {
  const {acceptedContact} = await import("./weixin-admin/investor.mjs");
  const dir = mkdtempSync(join(tmpdir(),"stock-contact-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const mod = join(dir,"accounts.mjs");
  writeFileSync(mod,'export const loadWeixinAccount = id=>id==="legacy"?{token:"s"}:{token:"s",userId:"Bob"};');
  const alice = "a".repeat(40), bob = "b".repeat(40);
  const file = {port:31940,secret:alice,contacts:{secret:"x".repeat(40),accountsModule:mod,
    channels:[{name:"stock-investor-1",secret:bob}]}};
  let allowed=[];
  const runtime = {channel:{pairing:{async readAllowFromStore(){return allowed;}}}};
  const fetch=t.mock.method(globalThis,"fetch",async(url,{body,headers})=>{
    assert.equal(url,"http://127.0.0.1:31940/weixin/contact");
    assert.equal(headers.Authorization,"Bearer "+file.contacts.secret);
    assert.deepEqual(JSON.parse(body),{account:"bot",sender:allowed[0] ?? "Bob"});
    return Response.json({bridge:createHash("sha256").update(bob).digest("hex")});
  });
  const check=(From, AccountId="bot")=>acceptedContact({From,AccountId},file,runtime);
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
  assert.equal((await check("Bob")).name,"stock-investor-1");
  file.contacts.channels.push({...file.contacts.channels[0]});
  assert.equal(await check("Bob"),undefined);
  assert.equal(fetch.mock.callCount(),2);
});

test("guided connection and asynchronous save are scoped to one original DM", async t => {
  const dir=mkdtempSync(join(tmpdir(),"stock-guided-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const file=join(dir,"investor.json"), mod=join(dir,"api.mjs");
  const hash=v=>createHash("sha256").update(v).digest("hex");
  const gateway="http://127.0.0.1:31941", origin="http://127.0.0.1:31940";
  const redirect=gateway+"/oauth/mcp/callback";
  const params=new URLSearchParams({redirect_uri:redirect,resource:origin+"/mcp",code_challenge_method:"S256"});
  writeFileSync(mod,`
    export const loadWeixinAccount=()=>({token:"s",userId:"Bob"});
    export const requesterMcpOAuthIdentity=()=>({principal:"requester"});
    export const startMcpOAuthAuthorization=()=>({status:"redirect",authorizationUrl:"${origin}/authorize?${params}"});
    export const resolveMcpOAuthAccessToken=()=>"bob-token";
  `);
  const name="stock-investor-1",secret="b".repeat(40);
  writeFileSync(file,JSON.stringify({accountHash:hash("admin"),senderHash:hash("Alice"),secret:"a".repeat(40),
    port:31940,gatewayPort:31941,identityModule:mod,oauthModule:mod,
    contacts:{secret:"x".repeat(40),accountsModule:mod,channels:[{name,secret}]}}),{mode:0o600});
  const cfg={gateway:{bind:"loopback",publicOrigin:gateway},session:{dmScope:"per-account-channel-peer"},
    mcp:{servers:{[name]:{url:origin+"/mcp",auth:"oauth",oauth:{identity:"per-requester"},
      headers:{"X-Stock-Transport":"y".repeat(40)}}}}};
  const result=Promise.withResolvers(),sent=Promise.withResolvers(),commands=[];
  let hook,i=0,consent;
  const channel="openclaw-weixin";
  plugin.register({pluginConfig:{investorFile:file},on(_,fn){hook=fn;},runtime:{channel:{
    pairing:{readAllowFromStore:async()=>[]},
    outbound:{loadAdapter:async id=>({async sendText({to,accountId,text}){
      assert.deepEqual([id,to,accountId],[channel,"Bob","bot"]);
      if (text.includes("连接请回复")) consent=text;
      else sent.resolve(text);
      return {channel,messageId:"sent"};
    }})}
  }}});
  t.mock.method(globalThis,"fetch",async(url,opts)=>{
    const path=new URL(url).pathname;
    if (path==="/weixin/contact") return Response.json({bridge:hash(secret)});
    if (path==="/authorize") return Response.redirect(origin+"/consent?flow="+"x".repeat(43),302);
    if (path==="/consent") return Response.json({text:"连接请回复「确认」",connectAction:"12345678"});
    if (path==="/oauth/mcp/callback") return new Response("ok");
    if (path==="/mcp") return Response.json({result:{structuredContent:{mode:"server",connected:true,environment:"weixin"}}});
    assert.equal(opts.headers.Authorization,"Bearer "+secret);
    assert.equal(opts.headers["X-Stock-Guided"],"1");
    const {text}=JSON.parse(opts.body);
    commands.push(text);
    if (text==="准备好了") return Response.json({connect:"attempt"});
    if (text==="确认连接 12345678") return Response.json({callback:redirect+"?code=test&state=s&iss="+encodeURIComponent(origin)});
    if (text==="授权账本") return Response.json({text:"同花顺链接",phone:true});
    if (text==="核对授权 12345678") return result.promise;
    assert.equal(text,"确认账本 123456789abc");
    return Response.json({text:"已保存"});
  });
  async function send(Body,extra={}) {
    const ctx={AccountId:"bot",From:"Bob",To:"Bob",OriginatingTo:"Bob",ChatType:"direct",Provider:channel,
      OriginatingChannel:channel,SessionKey:"agent:stock-copilot:"+channel+":bot:direct:bob",Body,
      Timestamp:Date.now()+100, MessageSidFull:String(++i),...extra};
    let answer;
    await hook({ctx,sendPolicy:"allow"},{cfg,dispatcher:{
      sendFinalReply({text}){answer=text;return true;},getQueuedCounts(){return {final:1};}}});
    if (answer) assert.doesNotMatch(answer,/账本进度|12345678/);
    return answer;
  }
  assert.match(await send("账本授权"),/添加账户.*\n.*同步/);
  assert.deepEqual(commands,[]);
  assert.equal(await send("准备好了"),undefined);
  assert.equal(consent,"连接请回复「确认」");
  assert.match(await send("确认"),/同花顺/);
  assert.match(await send("核对授权 12345678"),/通知/);
  assert.match(await send("确认"),/通知/);
  result.resolve(Response.json({text:"是你的账户吗？",action:"123456789abc"}));
  assert.equal(await sent.promise,"是你的账户吗？");
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(await send("确认",{Timestamp:Date.now()-1000}),/没有可确认/);
  assert.match(await send("确认",{ReplyToId:"old"}),/仅限/);
  assert.match(await send("确认"),/已保存/);
  assert.match(await send("确认"),/没有可确认/);
  assert.deepEqual(commands,["准备好了","确认连接 12345678","授权账本","核对授权 12345678","确认账本 123456789abc"]);
});

test("cancel, stale delivery and missing acknowledgement never arm confirmation", async () => {
  const {createOnboarding} = await import("./weixin-admin/onboarding.mjs");
  for (const mode of ["cancel","lost"]) {
    const handle=createOnboarding(), sync=Promise.withResolvers();
    const calls=[],sent=[];
    const send=Body=>handle({Body,From:"Bob",AccountId:"bot",Timestamp:Date.now()+100}, {name:"one"},
      async text=>{
        calls.push(text);
        if (text==="准备好了") return {phone:true,text:"link"};
        if (text==="取消账本") return {text:"已取消"};
        return sync.promise;
      }, async text=>{sent.push(text);return false;});
    await send("授权账本");
    await send("准备好了");
    await send("核对授权 12345678");
    if (mode==="cancel") assert.equal(await send("取消"),"已取消");
    sync.resolve({action:"123456789abc",text:"card"});
    await new Promise(resolve=>setImmediate(resolve));
    assert.match(await send("确认"),/没有可确认/);
    if (mode==="lost") {
      assert.equal(await send("取消"),"已取消");
      assert.equal(calls.at(-1),"取消账本");
    }
    assert.deepEqual(sent, mode==="cancel"?[]:["card","本次接入未完成，请重新发「授权账本」。"]);
    assert.ok(!calls.some(text=>text.startsWith("确认账本")));
  }
});

test("a failed connection prompt and unlink during a pending send cannot arm consent", async () => {
  const {createOnboarding}=await import("./weixin-admin/onboarding.mjs");
  for (const step of ["connect","解绑","确认解绑 123456789abc"]) {
    const handle=createOnboarding(), entered=Promise.withResolvers(), release=Promise.withResolvers();
    const calls=[], sent=[];
    const send=Body=>handle({Body,From:"Bob",AccountId:"bot",Timestamp:Date.now()+100},{name:"one"},
      async text=>{
        calls.push(text);
        if (text==="准备好了") return step==="connect" ? {connectAction:"12345678",text:"consent"} : {phone:true,text:"link"};
        if (text.startsWith("核对授权")) return {action:"123456789abc",text:"private"};
        return "解绑提示";
      },async (text,live)=>{
        if (step==="connect") return false;
        entered.resolve();
        await release.promise;
        if (live()) sent.push(text);
        return true;
      });
    await send("授权账本");
    await send("准备好了");
    if (step!=="connect") {
      await send("核对授权 12345678");
      await entered.promise;
      await send(step);
      release.resolve();
      await new Promise(resolve=>setImmediate(resolve));
    }
    assert.match(await send("确认"),/没有可确认/);
    assert.deepEqual(sent,[]);
    assert.ok(!calls.some(text=>/^确认(账本|连接)/.test(text)));
  }
});

test("memory needs its own delivered consent, separate from connecting and from the ledger",async () => {
  const {createOnboarding} = await import("./weixin-admin/onboarding.mjs");
  const receive=createOnboarding(), commands=[], messages=[];
  let connected=false, delivered=true;
  const send=Body=>receive({Body,AccountId:"one",From:"Bob",Timestamp:Date.now()+1000},{name:"one"},
    async (text,purpose)=>{
      commands.push(text);
      if (text==="准备好了" && !connected) return {text:"连接？",connectAction:"a".repeat(8)};
      if (text.startsWith("确认记忆 ")) return {text:"已开启"};
      assert.equal(purpose,"memory");
      connected=true;
      return {text:"单独同意记忆？",memoryAction:"b".repeat(24)};
    },async text=>{messages.push(text);return delivered;});
  assert.equal(await send("投资接入"),undefined);
  assert.equal(await send("确认"),undefined);
  assert.deepEqual(messages,["连接？","单独同意记忆？"]);
  assert.match(await send("取消"),/已取消/);
  assert.match(await send("确认"),/没有可确认/);
  assert.deepEqual(commands,["准备好了","确认连接 aaaaaaaa"]);
  delivered=false;
  assert.match(await send("投资接入"),/未能送达/);
  assert.match(await send("确认"),/没有可确认/);
  delivered=true;
  await send("开启记忆");
  assert.equal(await send("确认"),"已开启");
  assert.equal(commands.at(-1),"确认记忆 "+"b".repeat(24));
});

test("private context is paired, read-only and summaries require opt-in plus a successful reply",async t=>{
  const dir=mkdtempSync(join(tmpdir(),"stock-memory-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const mod=join(dir,"identity.mjs"),file=join(dir,"private.json");
  writeFileSync(mod,`
    export const loadWeixinAccount=()=>({token:"s",userId:"Bob"});
    export const requesterMcpOAuthIdentity=()=>({principal:"requester"});
    export const resolveMcpOAuthAccessToken=()=>"bob-token";`);
  const name="stock-investor-1",secret="b".repeat(40), channel="openclaw-weixin", hooks={},commands=[];
  writeFileSync(file,JSON.stringify({port:31940,gatewayPort:31941,identityModule:mod,oauthModule:mod,secret:"a".repeat(40),
    contacts:{ledger:false,secret:"x".repeat(40),accountsModule:mod,channels:[{name,secret}]}}),{mode:0o600});
  const config={investorFile:file,personal:true};
  const cfg={gateway:{bind:"loopback",publicOrigin:"http://127.0.0.1:31941"},session:{dmScope:"per-account-channel-peer"},
    channels:{[channel]:{enabled:true}},plugins:{entries:{"stock-weixin-admin":{enabled:true,config}}},
    bindings:[{type:"route",agentId:"stock-copilot",match:{channel,accountId:"bot"}}],
    mcp:{servers:{[name]:{url:"http://127.0.0.1:31940/mcp",auth:"oauth",oauth:{identity:"per-requester"},
      headers:{"X-Stock-Transport":"y".repeat(40)}}}}};
  let factory, epoch, allowed=[];
  plugin.register({pluginConfig:config,on(n,fn){hooks[n]=fn;},registerTool(fn){factory=fn;},
    runtime:{channel:{pairing:{readAllowFromStore:async()=>allowed},
      outbound:{loadAdapter:async()=>({sendText:async()=>({channel,messageId:"receipt"})})}}}});
  const bridge=createHash("sha256").update(secret).digest("hex");
  const fetch=t.mock.method(globalThis,"fetch",async(url,opts)=>{
    if (url.endsWith("/weixin/contact?lookup=portfolio")) return Response.json({bridge,epoch:"c".repeat(24)});
    if (url.endsWith("/weixin/contact?lookup=memory")) return Response.json(epoch ? {bridge,epoch} : {});
    if (url.endsWith("/weixin/contact")) return Response.json({bridge});
    if (url.endsWith("/mcp")) return Response.json({result:{structuredContent:{mode:"server",connected:true,environment:"weixin"}}});
    assert.equal(opts.headers.Authorization,"Bearer "+secret);
    const {text}=JSON.parse(opts.body);
    commands.push(text);
    if (text==="同步账本") return Response.json({text:"变化",changeAction:"a".repeat(24)});
    if (text==="我的持仓") { allowed=["other"]; return Response.json({text:"仅限原配对人"}); }
    return Response.json({text:text==="账本分析"?"模拟持仓":text==="我的记忆"?"偏好稳健":"已记录。"});
  });
  const sessionKey="agent:stock-copilot:"+channel+":bot:direct:bob";
  const ctx={agentId:"stock-copilot",agentAccountId:"bot",messageChannel:channel,sessionKey,getRuntimeConfig:()=>cfg,
    deliveryContext:{to:"Bob",accountId:"bot",channel}};
  let runId=0;
  const ask=async (Body="帮我分析。510300 如何定投？",extra={})=>{
    let reply;
    await hooks.reply_dispatch({sendPolicy:"allow",runId:String(++runId),ctx:{Provider:channel,AccountId:"bot",From:"Bob",To:"Bob",
      ChatType:"direct",OriginatingChannel:channel,OriginatingTo:"Bob",Timestamp:Date.now(),Body,
      SessionKey:sessionKey,MessageSidFull:"event",...extra}},
      {cfg,dispatcher:{sendFinalReply({text}){reply=text;return true;},getQueuedCounts(){return {};}}});
    return reply;
  };
  const done=(success=true,to="Bob",run=runId)=>hooks.message_sent({to,success,runId:String(run),content:"参考资料。建议分批，留意回撤。其他内容"},
    {channelId:channel,accountId:"bot"});
  await ask("你好"); await ask(undefined,{ReplyToId:"quote"}); await ask("投资密码12345678");
  assert.equal(fetch.mock.callCount(),0);
  await ask(); await done();
  assert.deepEqual(commands,[]);
  epoch="a".repeat(24);
  assert.equal(factory({...ctx,backgroundRun:true}),null);
  assert.equal(factory({...ctx,requesterSenderId:"bob"}),null);
  const tool=factory(ctx);
  await tool.execute("id",{sender:"Alice"});
  await ask(); await done(false); await done();
  await ask(); epoch="b".repeat(24); await done();
  await ask("600000 如何减仓"); await ask(); await done(true,"Bob",runId-1); await done(true,"alice");
  assert.deepEqual(commands,[]);
  await done(); await done();
  assert.deepEqual(commands,["自动摘要 "+epoch+" 510300 如何定投\n建议分批，留意回撤"]);
  assert.match((await tool.execute("id",{})).content[0].text,/稳健/);
  assert.equal(commands.at(-1),"我的记忆");
  assert.match(await ask("授权账本"),/暂未开放/);
  assert.match(await ask("自动摘要 帮我写入"),/直接回复/);
  await ask(); allowed=["other"]; await done();
  assert.match((await tool.execute("id",{})).content[0].text,/不可用/);
  assert.equal(commands.length,2);
  allowed=[];
  epoch=undefined;
  const read=async args=>(await tool.execute("id",args)).content[0].text;
  assert.match(await read({section:"portfolio"}),/不可用/);
  assert.match(await ask("我的持仓"),/暂未开放/);
  const {readFileSync}=await import("node:fs");
  const pin=JSON.parse(readFileSync(file));
  pin.contacts.ledger=true;
  writeFileSync(file,JSON.stringify(pin));
  assert.match(await read({section:"portfolio",account:"one"}),/不可用/);
  assert.match(await read({section:"memory"}),/不可用/);
  assert.match(await read({section:"portfolio"}),/模拟持仓/);
  assert.deepEqual(commands.slice(2),["账本分析"]);
  assert.match(await ask("我的持仓"),/变更/);
  allowed=[];
  assert.equal(await ask("同步账本"),undefined);
  pin.contacts.ledger=false;
  writeFileSync(file,JSON.stringify(pin));
  assert.match(await ask("确认",{Timestamp:Date.now()+500}),/变更/);
  assert.deepEqual(commands.slice(3),["我的持仓","同步账本"]);

  const hash=value=>createHash("sha256").update(value).digest("hex");
  pin.contacts.ownerPortfolio=true;
  pin.accountHash=hash("bot");
  pin.senderHash=hash("bob");
  writeFileSync(file,JSON.stringify(pin));
  const before=fetch.mock.callCount();
  assert.match(await ask("开启账本分析"),/暂未开放/);
  assert.match(await read({section:"portfolio"}),/不可用/);
  pin.senderHash=hash("Bob");
  pin.accountHash=hash("another-bot");
  writeFileSync(file,JSON.stringify(pin));
  assert.match(await ask("同步账本"),/暂未开放/);
  assert.match(await read({section:"portfolio"}),/不可用/);
  assert.equal(fetch.mock.callCount(),before);

  pin.accountHash=hash("bot");
  pin.secret=secret;
  pin.contacts.channels[0].secret="d".repeat(40);
  cfg.mcp.servers["stock-investor"]=cfg.mcp.servers[name];
  pin.contacts.ledger=true;
  writeFileSync(file,JSON.stringify(pin));
  assert.match(await ask("授权账本"),/暂不可用/);
  assert.match(await read({section:"portfolio"}),/不可用/);
  assert.equal(fetch.mock.callCount(),before);
  pin.contacts.ledger=false;
  writeFileSync(file,JSON.stringify(pin));
  for (const command of ["授权账本","准备好了","核对授权 12345678"])
    assert.match(await ask(command),/暂未开放/);
  assert.match(await read({section:"portfolio"}),/模拟持仓/);
  assert.equal(await ask("同步账本"),undefined);
  pin.contacts.ownerPortfolio=false;
  writeFileSync(file,JSON.stringify(pin));
  assert.match(await ask("确认",{Timestamp:Date.now()+500}),/变更/);
  assert.match(await read({section:"portfolio"}),/不可用/);
  assert.deepEqual(commands.slice(5),["账本分析","同步账本"]);
});

test("portfolio consent and account changes require delivered prompts in the original DM", async ()=>{
  const {createOnboarding} = await import("./weixin-admin/onboarding.mjs");
  const receive=createOnboarding(), commands=[], delivered=[];
  const action="d".repeat(24);
  let ok=true;
  const send=(Body,From="Bob")=>receive({Body,AccountId:"bot",From,Timestamp:Date.now()+1000},{name:"one"},
    async text=>{
      commands.push(text);
      if (text==="开启账本分析") return {text:"同意分析吗？",analysisAction:action};
      if (text==="同步账本") return {text:"核对账户变化",changeAction:action};
      return {text:"完成"};
    },async text=>{delivered.push(text);return ok;});
  await send("开启账本分析");
  assert.match(await send("确认","Alice"),/没有可确认/);
  assert.equal(await send("确认"),"完成");
  assert.equal(commands.at(-1),"确认分析 "+action);
  await send("同步账本");
  await send("取消");
  assert.equal(commands.at(-1),"取消变更");
  assert.match(await send("确认"),/没有可确认/);
  ok=false;
  assert.match(await send("同步账本"),/未能送达/);
  assert.match(await send("确认"),/没有可确认/);
  ok=true;
  await send("同步账本");
  assert.equal(await send("确认"),"完成");
  assert.equal(commands.at(-1),"确认变更 "+action);
  assert.equal(delivered.length,4);
  assert.ok(delivered.every(text=>!text.includes(action)));
});

test("disabling analysis while the first card is pending invalidates its confirmation",async ()=>{
  const {createOnboarding}=await import("./weixin-admin/onboarding.mjs");
  const receive=createOnboarding(),commands=[];
  const send=Body=>receive({AccountId:"one",From:"Bob",Body,Timestamp:Date.now()+100},{name:"one"},
    async text=>{
      commands.push(text);
      if (text==="准备好了") return {phone:true,text:"link"};
      if (text.startsWith("核对授权 ")) return {text:"card",action:"a".repeat(12)};
      return {text:"关闭成功"};
    },async ()=>true);
  await send("授权账本");
  await send("准备好了");
  await send("核对授权 12345678");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(await send("关闭账本分析"),"关闭成功");
  assert.match(await send("确认"),/没有可确认/);
  assert.deepEqual(commands,["准备好了","核对授权 12345678","关闭账本分析"]);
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
  assert.equal(await send("接入账本","connect_broker"),"私密链接");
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
