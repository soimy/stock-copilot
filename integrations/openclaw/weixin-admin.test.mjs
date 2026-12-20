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
