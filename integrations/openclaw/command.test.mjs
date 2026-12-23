import test from "node:test";
import assert from "node:assert/strict";
import plugin from "./index.mjs";

test("only the isolated TUI main session may submit commands", async (t) => {
  let cmd;
  plugin.register({ pluginConfig: { port: 31940 }, registerCommand(c) { cmd = c; } });
  assert.equal(cmd.requireAuth, true);
  const ctx = {
    config: { gateway: { bind: "loopback", auth: { mode: "token" } } },
    channel: "webchat", channelId: "webchat", sessionKey: "agent:main:main",
    isAuthorizedSender: true, args: "开通",
  };
  const previous = process.env.STOCK_COPILOT_LAB_BOT;
  process.env.STOCK_COPILOT_LAB_BOT = "x".repeat(40);
  t.after(() => {
    if (previous === undefined) delete process.env.STOCK_COPILOT_LAB_BOT;
    else process.env.STOCK_COPILOT_LAB_BOT = previous;
  });
  const send = t.mock.method(globalThis, "fetch", async () => Response.json({ text: "ok" }));
  // A routed, authorized Weixin DM does not grant access to the TUI's Bot credential.
  const weixin = {
    channel: "openclaw-weixin", channelId: "openclaw-weixin", agentId: "stock-copilot",
    accountId: "lab-im-bot", senderId: "alice@im.wechat", from: "alice@im.wechat", to: "alice@im.wechat",
    sessionKey: "agent:stock-copilot:openclaw-weixin:lab-im-bot:direct:alice@im.wechat",
    args: "确认申请",
  };
  for (const bad of [{isAuthorizedSender:false}, {channel:"wechat"}, {senderId:"other"},
    {sessionKey:"agent:main:group"}, {config:{}}, {messageThreadId:1}, weixin]) {
    assert.match((await cmd.handler({...ctx, ...bad})).text, /仅限/);
  }
  assert.equal(send.mock.callCount(), 0);
  assert.deepEqual(await cmd.handler(ctx), {text:"ok"});
  const [url, options] = send.mock.calls[0].arguments;
  assert.equal(url,"http://127.0.0.1:31940/bot");
  assert.equal(options.redirect,"error");
  assert.deepEqual(Object.keys(JSON.parse(options.body)).sort(),["event","text","timestamp"]);
});

test("the proxy lab must allow exactly one identity and one loopback proxy", async (t) => {
  let cmd;
  plugin.register({pluginConfig: {port:31940,profileId:"owner"}, registerCommand(c) { cmd = c; }});
  const previous = process.env.STOCK_COPILOT_LAB_BOT;
  process.env.STOCK_COPILOT_LAB_BOT = "x".repeat(40);
  t.after(() => {
    if (previous === undefined) delete process.env.STOCK_COPILOT_LAB_BOT;
    else process.env.STOCK_COPILOT_LAB_BOT = previous;
  });
  const send = t.mock.method(globalThis, "fetch", async () => Response.json({text:"ok"}));
  const trustedProxy = {allowLoopback:true, allowUsers:[]};
  const gateway = {bind:"loopback", trustedProxies:["127.0.0.1"], auth:{mode:"trusted-proxy", trustedProxy}};
  const ctx = {config:{gateway}, channel:"webchat", channelId:"webchat",
    sessionKey:"agent:main:main", senderId:"owner", isAuthorizedSender:true};
  for (const users of [[],[""],["a","b"]]) {
    trustedProxy.allowUsers=users;
    await cmd.handler(ctx);
  }
  assert.equal(send.mock.callCount(), 0);
  trustedProxy.allowUsers=["a"];
  assert.match((await cmd.handler({...ctx,senderId:"other"})).text, /仅限/);
  assert.deepEqual(await cmd.handler(ctx), {text:"ok"});
});
