import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { runInNewContext } from "node:vm";
import { page } from "./phone.js";
import pages from "./pages/_worker.js";
import { config, drill, hash, keys, nonce, origin, runtime } from "./fixture.mjs";

test("only result pages offer copy, with a manual fallback and no automatic write", async () => {
  for (const view of ["open", "verify", "trial", "failed", "refused", "origin"]) {
    const response = page(view, nonce());
    assert.doesNotMatch(response.headers.get("Content-Security-Policy"), /script-src/);
    const html = await response.text();
    assert.doesNotMatch(html, /<script|id="copy"|「授权账本」|「取消账本」/);
    assert.equal(response.headers.get("Referrer-Policy"), html.includes("<form") ? "strict-origin" : "no-referrer");
  }
  for (const [view, expected] of [["done", "核对授权 00001234"], ["verified", "核对授权 00001234"],
    ["received", "核对演练 00001234"]]) {
    const response = page(view, "00001234");
    assert.equal(response.headers.get("Referrer-Policy"), "no-referrer");
    const html = await response.text();
    const [, id, script] = html.match(/<script nonce="([^"]+)">([\s\S]+?)<\/script>/);
    assert.ok(response.headers.get("Content-Security-Policy").includes("script-src 'nonce-" + id + "'"));
    assert.match(html, /id="copy" hidden/);
    assert.match(html, /长按/);
    const phrase = { textContent: html.match(/id="phrase">([^<]+)</)[1] };
    const copy = { hidden: true }, status = {}, navigator = {};
    const document = { getElementById: key => ({ copy, phrase })[key], querySelector: () => status };
    runInNewContext(script, { document, navigator });
    assert.equal(copy.hidden, true);
    let copied;
    navigator.clipboard = { writeText: async text => { copied = text; } };
    runInNewContext(script, { document, navigator });
    assert.equal(copy.hidden, false);
    assert.equal(copied, undefined);
    await copy.onclick();
    assert.equal(copied, expected);
    assert.equal(status.textContent, "已复制");
    navigator.clipboard.writeText = async () => { throw Error("denied"); };
    await copy.onclick();
    assert.match(status.textContent, /长按/);
  }
});

function fixture(t, opts) {
  const mf = runtime(opts);
  t.after(() => mf.dispose());
  const send = (path, init = {}) => mf.dispatchFetch(new URL(path, origin), { redirect: "manual", ...init });
  const api = (path, body, key = keys[0]) => send(path, {
    method: "POST", headers: { Authorization: "Bearer " + key }, body: JSON.stringify(body),
  });
  async function start() {
    const claim = nonce();
    const data = { claim_sha256: hash(claim), state: nonce(), challenge: nonce(), client_id: (opts?.settings || config).client_id };
    if (opts?.settings?.mode === "verify") data.purpose = "verify";
    const res = await api("/start", data);
    assert.equal(res.status, 200);
    const { ticket } = await res.json();
    assert.match(ticket, /^[A-Za-z0-9_-]{43}$/);
    return { data, receipt: { ticket, claim }, url: "/open?ticket=" + ticket };
  }
  const open = flow => send(flow.url, { method: "POST", headers: { Origin: origin } });
  async function connect(flow) {
    const res = await open(flow);
    assert.equal(res.status, 303);
    const url = new URL(res.headers.get("Location"));
    assert.equal(url.origin + url.pathname, "https://tzzb.10jqka.com.cn/oauth2/authorize");
    assert.deepEqual(Object.fromEntries(url.searchParams), {
      client_id: config.client_id, redirect_uri: origin + "/broker/oauth/callback",
      response_type: "code", code_challenge: flow.data.challenge, code_challenge_method: "S256",
      resource: "https://tzzb.10jqka.com.cn/mcp", scope: "tools.read", state: flow.data.state,
    });
    const cookie = res.headers.get("Set-Cookie");
    assert.match(cookie, /^__Host-stock-browser=.*Path=\/; Secure; HttpOnly; SameSite=Lax/);
    const headers = { Cookie: cookie.split(";")[0] };
    const callback = "/broker/oauth/callback?state=" + flow.data.state;
    return { headers, callback };
  }
  async function consent(phone, code = "mock-code") {
    const res = await send(phone.callback + "&code=" + code, phone);
    assert.equal(res.headers.get("Location"), "/done");
    const done = await send("/done", phone);
    assert.equal(done.headers.get("Cache-Control"), "no-store");
    const html = await done.text();
    assert.ok(!html.includes(code));
    return html.match(/核对授权 ([0-9]{8})/)[1];
  }
  return { mf, api, send, start, open, connect, consent };
}

async function failed(res) {
  assert.equal(res.status, 303);
  assert.equal(res.headers.get("Location"), "/failed");
  assert.equal(res.headers.get("Referrer-Policy"), "no-referrer");
  assert.equal(res.headers.get("Cache-Control"), "no-store");
}

test("verification needs both parties to opt in and never promises account saving", async t => {
  const check = fixture(t, {settings:{...config,mode:"verify"}});
  const normal = fixture(t);
  const flow = await check.start();
  const {purpose, ...ledger} = flow.data;
  assert.equal((await check.api("/start", {...ledger, state:nonce()})).status, 400);
  assert.equal((await check.api("/start", {...ledger, state:nonce(), purpose:"ledger"})).status, 409);
  assert.equal((await normal.api("/start", flow.data)).status, 400);
  const form = await check.send(flow.url);
  assert.equal(form.headers.get("Referrer-Policy"), "strict-origin");
  assert.match(await form.text(), /真实登录.*不查询或保存账本/);
  for (const headers of [{}, {Origin:"null"}, {Origin:"https://invalid.example"}]) {
    const denied = await check.send(flow.url, {method:"POST", headers});
    assert.equal(denied.status, 403);
    assert.equal(denied.headers.get("Referrer-Policy"), "no-referrer");
    assert.match(await denied.text(), /无法确认网页来源/);
  }
  const phone = await check.connect(flow);
  const phrase = await check.consent(phone);
  assert.match(await (await check.send("/done",phone)).text(), /回微信完成验证.*不查询或保存账本/s);
  assert.ok((await check.api("/collect", {...flow.receipt,phrase})).ok);
});

test("anonymous API requests never reach the binding", async () => {
  const env = {RECEIPTS:{getByName(){throw Error("unexpected DO request");}}};
  for (const path of ["/start","/collect","/cancel"]) {
    for (const headers of [{}, {Origin:origin,Authorization:"Bearer " + keys[0]}]) {
      const res = await pages.fetch(new Request(origin + path, {method:"POST",headers}),env);
      assert.equal(res.status,401);
      assert.equal(res.headers.get("Cache-Control"),"no-store");
    }
  }
});

test("public probe, deny by default, authenticated & bounded host requests", async t => {
  const { send, api, start } = fixture(t);
  assert.match(await (await send("/")).text(), /网络检测/);
  assert.equal(await (await send("/probe")).text(), "STOCK-NANOO-OK-v1");
  assert.equal((await send("/probe", { method: "HEAD" })).headers.get("X-Stock-Probe"), "v1");
  for (const url of ["/_worker.js", "/mcp", "/weixin", "https://stock-nano.pages.dev/open", "http://stock.nanoo.app/open"])
    assert.equal((await send(url)).status, 404);
  assert.equal((await api("/start", {}, nonce())).status, 401);
  assert.equal((await send("/start", { method: "POST", headers: { Origin: origin, Authorization: "Bearer " + keys[0] } })).status, 401);
  assert.equal((await api("/start", "x".repeat(4096))).status, 413);
  const flow = await start();
  assert.equal((await api("/start", flow.data)).status, 409);
  assert.equal((await api("/start", { ...flow.data, redirect_uri: origin })).status, 400);
  assert.equal((await api("/start", { ...flow.data, client_id: "other" })).status, 409);
  assert.equal((await api("/collect", { ...flow.receipt, phrase: "12345678" })).status, 409);
  assert.equal((await api("/cancel", flow.receipt, keys[1])).status, 404);
  assert.equal((await api("/cancel", flow.receipt)).status, 200);
  await failed(await send(flow.url));
});

test("per-installation start quota survives cancellation and restart without blocking collection", async t => {
  const persist = mkdtempSync(join(tmpdir(), "start-limit-"));
  t.after(() => rmSync(persist, { force: true, recursive: true }));
  const a = fixture(t, { persist });
  const flow = await a.start(), phrase = await a.consent(await a.connect(flow));
  for (let i = 1; i < 32; i++) {
    const temp = await a.start();
    assert.ok((await a.api("/cancel", temp.receipt)).ok);
  }
  await a.mf.dispose();
  const b = fixture(t, { persist });
  const data = {...flow.data, state:nonce()};
  assert.equal((await b.api("/start", data)).status, 429);
  assert.ok((await b.api("/start", data, keys[1])).ok);
  assert.ok((await b.api("/collect", {...flow.receipt,phrase})).ok);
  await b.mf.dispose();
  const source = readFileSync("receipts.js", "utf8").replaceAll("Date.now()", "(Date.now()+61000)");
  const c = fixture(t, { persist, source });
  assert.ok((await c.api("/start", {...data, state:nonce()})).ok);
});

test("preview is harmless, swaps and replay fail, concurrent claims return exactly one code", async t => {
  const { send, api, start, open, connect, consent } = fixture(t);
  const a = await start(), b = await start();
  for (let i = 0; i < 2; i++) {
    const view = await send(a.url);
    assert.match(await view.text(), /前往同花顺/);
    assert.equal(view.headers.get("Set-Cookie"), null);
    assert.match(view.headers.get("Content-Security-Policy"), /frame-ancestors 'none'/);
  }
  assert.equal((await send(a.url, { method: "POST" })).status, 403);
  assert.equal((await send(a.url, { method: "HEAD" })).status, 405);
  const [one, two] = await Promise.all([connect(a), connect(b)]);
  await failed(await open(a));
  for (const url of [two.callback + "&code=x", one.callback + "&code=x&code=y", one.callback + "&code=x&iss=other"])
    await failed(await send(url, one));
  await failed(await send(one.callback + "&code=x"));
  const [p, q] = await Promise.all([consent(one), consent(two)]);
  assert.notEqual(p, q);
  await failed(await send(one.callback + "&code=y", one));
  const body = { ...a.receipt, phrase: p };
  assert.equal((await api("/collect", body, keys[1])).status, 404);
  assert.equal((await api("/collect", { ...body, claim: nonce() })).status, 404);
  assert.equal((await api("/collect", { ...body, phrase: q })).status, 403);
  const results = await Promise.all([api("/collect", body), api("/collect", body)]);
  assert.deepEqual(results.map(r => r.status).sort(), [200, 404]);
  assert.deepEqual(await results.find(r => r.ok).json(), { state: a.data.state, code: "mock-code" });
  await failed(await send("/done", one));
  for (let i = 0; i < 5; i++) assert.equal((await api("/collect", { ...b.receipt, phrase: p })).status, 403);
  assert.equal((await api("/collect", { ...b.receipt, phrase: q })).status, 404);
  const c = await start(), phone = await connect(c);
  await failed(await send(phone.callback + "&error=access_denied&code=x", phone));
  await failed(await send(phone.callback + "&code=x", phone));
});

test("an issued phrase stays reserved after cancellation, and expired flows cannot be collected", async t => {
  const source = readFileSync("receipts.js", "utf8").replace("300_000", "800")
    .replace("crypto.getRandomValues(new Uint32Array(1))[0]", "7");
  const { send, api, start, connect, consent } = fixture(t, { source });
  const a = await start(), b = await start();
  assert.equal(await consent(await connect(a)), "00000007");
  assert.equal((await api("/cancel", a.receipt)).status, 200);
  const other = await connect(b);
  await failed(await send(other.callback + "&code=bad", other));
  const c = await start();
  await new Promise(resolve => setTimeout(resolve, 950));
  await failed(await send(c.url));
  assert.equal((await api("/cancel", c.receipt)).status, 404);
  assert.equal(await consent(await connect(await start())), "00000007");
});

test("encrypted receipt survives a runtime restart and consumption is durable", async t => {
  const persist = mkdtempSync(join(tmpdir(), "receipts-"));
  t.after(() => rmSync(persist, { force: true, recursive: true }));
  const a = fixture(t, { persist });
  const flow = await a.start(), code = "synthetic-code-" + nonce();
  const phrase = await a.consent(await a.connect(flow), code);
  await a.mf.dispose();
  const files = readdirSync(persist, { recursive: true }).filter(x => x.endsWith(".sqlite") || x.endsWith("-wal"));
  assert.ok(files.length);
  for (const path of files) {
    const raw = readFileSync(join(persist, path));
    for (const secret of [code, flow.receipt.ticket, flow.receipt.claim, keys[0]]) assert.ok(!raw.includes(secret));
  }
  const payload = { ...flow.receipt, phrase };
  const b = fixture(t, { persist });
  assert.deepEqual(await (await b.api("/collect", payload)).json(), { state: flow.data.state, code });
  await b.mf.dispose();
  const c = fixture(t, { persist });
  assert.equal((await c.api("/collect", payload)).status, 404);
});

test("fail closed on missing configuration and invalidate pending flows on credential rotation", async t => {
  const disabled = fixture(t, { settings: {} });
  assert.equal((await disabled.api("/start", {})).status, 503);
  assert.equal((await disabled.send("/probe")).status, 200);
  const persist = mkdtempSync(join(tmpdir(), "rotate-"));
  t.after(() => rmSync(persist, { force: true, recursive: true }));
  const a = fixture(t, { persist });
  const flow = await a.start();
  await a.mf.dispose();
  const b = fixture(t, { persist, settings: { ...config, installations: [hash(keys[1])] } });
  assert.equal((await b.api("/cancel", flow.receipt)).status, 401);
  await failed(await b.send(flow.url));
  await b.mf.dispose();
  const c = fixture(t, { persist });
  await failed(await c.send(flow.url));
});

test("DO binding cannot invoke internal handlers via RPC", async t => {
  const { mf } = fixture(t);
  const ns = await mf.getDurableObjectNamespace("RECEIPTS", "pages");
  for (const name of ["api", "phone", "purge"]) {
    await assert.rejects(async () => ns.getByName("mobile-v1")[name](), /does not implement/);
  }
});

test("drill cannot switch to live OAuth, handles both decisions, and never emits a real DM command", async t => {
  const { send, api, start, open } = fixture(t, { settings: drill });
  for (const deny of [false, true]) {
    const f = await start();
    const view = await (await send(f.url)).text();
    assert.match(view, /模拟同意/);
    assert.match(view, /模拟拒绝/);
    assert.ok(!view.includes("前往同花顺"));
    const decision = await open({ url: f.url + (deny ? "&deny=1" : "") });
    const location = decision.headers.get("Location");
    assert.match(location, /^\/broker\/oauth\/callback\?state=/);
    const headers = { Cookie: decision.headers.get("Set-Cookie").split(";")[0] };
    const result = await send(location, { headers });
    const target = result.headers.get("Location");
    assert.equal(target, deny ? "/failed" : "/done");
    const page = await (await send(target, { headers })).text();
    assert.doesNotMatch(page, /核对授权|取消账本/);
    if (deny) {
      assert.match(page, /演练未完成/);
      assert.equal((await api("/cancel", f.receipt)).status, 404);
    } else {
      const phrase = page.match(/id="phrase">核对演练 ([0-9]{8})</)[1];
      const res = await api("/collect", { ...f.receipt, phrase });
      assert.deepEqual(await res.json(), { state: f.data.state, code: "drill-" + f.data.challenge });
    }
  }
  assert.equal((await api("/start", { ...(await start()).data, client_id: "test-client" })).status, 409);
  for (const bad of [{ ...config, mode: "drill" }, { ...drill, mode: "broker" }, { ...config, mode: undefined }]) {
    assert.equal((await fixture(t, { settings: bad }).api("/start", {})).status, 503);
  }
});
