import test from "node:test";
import assert from "node:assert/strict";
import {existsSync, mkdtempSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import plugin from "./weixin-market/index.mjs";

const channel = "openclaw-weixin";
function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(),"market-test-"));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const accountsModule = join(dir,"accounts.mjs"), python = join(dir,"stub.cjs");
  writeFileSync(accountsModule, 'export const loadWeixinAccount = a=>a==="off"?null:{token:"fake",userId:"Peer@im.wechat"};');
  writeFileSync(python, "#!"+process.execPath+'\n'+`
    const fs = require("node:fs");
    const input = JSON.parse(fs.readFileSync(0,"utf8"));
    if (input.fail) { console.error("sensitive"); process.exit(1); }
    console.log(JSON.stringify({args:process.argv.slice(2),input,env:Object.keys(process.env),
      local:fs.realpathSync(process.env.HOME)===process.cwd(),dir:require("node:path").basename(process.cwd())}));
  `, {mode:0o700});
  let factory;
  const cfg = {gateway:{bind:"loopback"},session:{dmScope:"per-account-channel-peer"},
    channels:{[channel]:{enabled:true}},plugins:{entries:{"stock-weixin-market":{enabled:true}}},
    bindings:["one","two","off"].map(accountId=>({type:"route",agentId:"stock-copilot",match:{accountId,channel}}))};
  const pairing = {async readAllowFromStore(){return [];}};
  plugin.register({
    pluginConfig:{python,accountsModule},
    runtime:{state:{resolveStateDir:()=>dir},channel:{pairing}},
    registerTool(fn,opts){factory=fn;assert.equal(opts.name,"stock_market");assert.equal(opts.optional,true);},
  });
  const ctx = (accountId="one",to="Peer@im.wechat")=>({
    agentId:"stock-copilot",messageChannel:channel,agentAccountId:accountId,
    deliveryContext:{accountId,to,channel}, getRuntimeConfig:()=>cfg,
    sessionKey:("agent:stock-copilot:"+channel+":"+accountId+":direct:"+to).toLowerCase(),
  });
  const run = async (context, args={operation:"pulse"}) => {
    const tool = factory(context);
    assert.equal(tool.name,"stock_market");
    return JSON.parse((await tool.execute("test",args)).content[0].text);
  };
  return {cfg,ctx,pairing,factory,run,dir};
}

test("stock tool is unavailable for other agents, channels, threads and confused recipients", t=>{
  const {ctx,factory}=fixture(t), dm=ctx().deliveryContext;
  for (const patch of [{agentId:"main"},{messageChannel:"webchat"},{agentAccountId:"two"},
    {backgroundRun:{}},{requesterSenderId:"other"},{sessionKey:"agent:stock-copilot:main"},
    {deliveryContext:{...dm,to:"Other"}},{deliveryContext:{...dm,threadId:"thread"}},
    {deliveryContext:{...dm,accountId:"two"}},{deliveryContext:{...dm,channel:"webchat"}},
    {deliveryContext:undefined}]) assert.equal(factory({...ctx(),...patch}),null);
});

test("requires exact active pairing and routing, without spawning on rejection", async t=>{
  const {ctx,cfg,run,dir,pairing}=fixture(t);
  for (const c of [ctx("off"),ctx("not-bound"),ctx("one","peer@im.wechat"),ctx("one","..:x")])
    assert.ok((await run(c)).error);
  pairing.readAllowFromStore=async()=>["*"];
  assert.ok((await run(ctx())).error);
  pairing.readAllowFromStore=async()=>[];
  cfg.gateway.bind="lan";
  assert.ok((await run(ctx())).error);
  cfg.gateway.bind="loopback";
  cfg.channels[channel].enabled=false;
  assert.ok((await run(ctx())).error);
  cfg.channels[channel].enabled=true;
  cfg.session.dmScope="main";
  assert.ok((await run(ctx())).error);
  assert.equal(existsSync(join(dir,"stock-weixin-market")),false);
});

test("separate homes, no inherited secrets, fixed command and stdin only", async t=>{
  const {ctx,run,pairing}=fixture(t);
  const query={operation:"flash",keywords:"$(echo text)"};
  const [a,b]=await Promise.all([run(ctx(),query),run(ctx("two"))]);
  assert.deepEqual(a.args,["-I","-B","-X","utf8","-m","stock_copilot.openclaw.market"]);
  assert.deepEqual(a.env.filter(k=>k!=="__CF_USER_TEXT_ENCODING").sort(),["HOME","PATH"]);
  assert.equal(a.local,true);
  assert.deepEqual(a.input,query);
  assert.match(a.dir,/^[a-f0-9]{64}$/);
  assert.notEqual(a.dir,b.dir);
  assert.equal(a.dir,(await run(ctx())).dir);
  pairing.readAllowFromStore=async()=>["Other"];
  const c=await run(ctx("one","Other"));
  assert.ok(c.dir && c.dir!==a.dir);
  assert.ok((await run(ctx())).error);
});

test("discards results after revocation and suppresses subprocess errors", async t=>{
  const {ctx,run,pairing}=fixture(t);
  const failed=await run(ctx(),{fail:true});
  assert.ok(failed.error && !failed.error.includes("sensitive"));
  assert.ok((await run(ctx(),{text:"x".repeat(4100)})).error);
  let count=0;
  pairing.readAllowFromStore=async()=> ++count===1 ? [] : ["Other"];
  assert.match((await run(ctx())).error,/变更/);
  assert.equal(count,2);
});
