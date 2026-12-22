import { DurableObject } from "cloudflare:workers";
import { authorize, CALLBACK, COOKIE, ISSUER, page, redirect } from "./phone.js";

const TTL = 300_000;
const START_WINDOW = 60_000;
const NONCE = /^[A-Za-z0-9_-]{43}$/;
const HASH = /^[a-f0-9]{64}$/;
const bytes = new TextEncoder();
const random = n => crypto.getRandomValues(new Uint8Array(n));
const token = () => random(32).toBase64({ alphabet: "base64url", omitPadding: true });
const digest = async text => new Uint8Array(await crypto.subtle.digest("SHA-256", bytes.encode(text))).toHex();
const invalid = () => redirect("/failed");
const error = status => Response.json({}, { status });

// SQLite recovery history can outlive the flow. Never persist the ticket or a plaintext code.
async function codeKey(ticket) {
  const key = await crypto.subtle.digest("SHA-256", bytes.encode("code:" + ticket));
  return crypto.subtle.importKey("raw", key, "AES-GCM", false, ["encrypt", "decrypt"]);
}

async function seal(ticket, code) {
  const iv = random(12);
  const ciphertext = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, await codeKey(ticket), bytes.encode(code));
  return new Uint8Array([...iv, ...new Uint8Array(ciphertext)]);
}

async function unseal(ticket, blob) {
  const data = new Uint8Array(blob);
  const plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: data.slice(0, 12) },
    await codeKey(ticket), data.slice(12));
  return new TextDecoder().decode(plain);
}

async function apiInput(req, path, config) {
  const bearer = /^Bearer ([A-Za-z0-9_-]{43})$/.exec(req.headers.get("Authorization") || "");
  if (!bearer || req.headers.has("Origin")) return error(401);
  const owner = await digest(bearer[1]);
  if (!config.installations.includes(owner)) return error(401);
  if (Number(req.headers.get("Content-Length")) > 4096) return error(413);
  if (!req.body) return error(400);
  const body = new Uint8Array(4096);
  let size = 0;
  for await (const chunk of req.body) {
    if (size + chunk.length > body.length) return error(413);
    body.set(chunk, size);
    size += chunk.length;
  }
  let data;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body.subarray(0, size)));
  } catch {
    return error(400);
  }
  if (!data || typeof data !== "object" || Object.values(data).some(v => typeof v !== "string")) return error(400);
  const count = Object.keys(data).length;
  if (path === "/start") {
    const verify = config.mode === "verify";
    if (count !== (verify ? 5 : 4) || !NONCE.test(data.state) || !NONCE.test(data.challenge) ||
        !HASH.test(data.claim_sha256) || !data.client_id) return error(400);
    if (verify && data.purpose !== "verify") return error(409);
    if (data.client_id !== config.client_id) return error(409);
    const ticket = token();
    return { owner, id: await digest(ticket), ticket, ...data };
  }
  if (!NONCE.test(data.ticket) || !NONCE.test(data.claim)) return error(400);
  if (path === "/collect" ? count !== 3 || !/^[0-9]{8}$/.test(data.phrase) : count !== 2) return error(400);
  return { owner, id: await digest(data.ticket), claimHash: await digest(data.claim), ...data };
}

export class Receipts extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.db = ctx.storage.sql;
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS flows (
        id TEXT PRIMARY KEY, owner TEXT, claim TEXT, state TEXT UNIQUE, challenge TEXT,
        expires INTEGER, browser TEXT, code BLOB, phrase TEXT, failures INTEGER DEFAULT 0
      );
      CREATE INDEX IF NOT EXISTS expiry ON flows(expires);
      CREATE INDEX IF NOT EXISTS owners ON flows(owner);
      CREATE TABLE IF NOT EXISTS displayed (phrase TEXT PRIMARY KEY, expires INTEGER);
      CREATE INDEX IF NOT EXISTS release ON displayed(expires);
      CREATE TABLE IF NOT EXISTS starts (owner TEXT PRIMARY KEY, n INTEGER, expires INTEGER);
      CREATE INDEX IF NOT EXISTS start_expiry ON starts(expires);
    `);
  }

  #purge() {
    const now = Date.now();
    this.db.exec("DELETE FROM flows WHERE expires <= ?", now);
    this.db.exec("DELETE FROM displayed WHERE expires <= ?", now);
    this.db.exec("DELETE FROM starts WHERE expires <= ?", now);
  }

  async alarm() {
    this.#purge();
    const { next } = this.db.exec(`SELECT min(t) AS next FROM (
      SELECT min(expires) AS t FROM flows UNION ALL SELECT min(expires) FROM displayed
      UNION ALL SELECT min(expires) FROM starts)`).one();
    if (next !== null) await this.ctx.storage.setAlarm(next);
  }

  async fetch(req) {
    try {
      const cfg = JSON.parse(this.env.RELAY_CONFIG);
      const url = new URL(req.url);
      if (cfg.origin !== "https://stock.nanoo.app" || url.origin !== cfg.origin ||
          !["drill", "broker", "verify"].includes(cfg.mode) ||
          (cfg.mode === "drill") !== (cfg.client_id === "stock-copilot-drill-v1") ||
          typeof cfg.client_id !== "string" || !cfg.client_id || cfg.client_id.length > 512 ||
          !Array.isArray(cfg.installations) || !cfg.installations.length || cfg.installations.length > 1024 ||
          !cfg.installations.every(h => typeof h === "string" && HASH.test(h))) return error(503);
      const path = url.pathname, params = url.searchParams;
      if (params.size !== new Set(params.keys()).size) return path === CALLBACK ? invalid() : error(400);
      if (path === "/failed") return page(cfg.mode === "drill" ? "refused" : "failed");
      const api = ["/start", "/cancel", "/collect"].includes(path);
      // Do not block other users while reading a request body.
      const input = api ? await apiInput(req, path, cfg) : null;
      if (input instanceof Response) return input;
      // Serialize only local Web Crypto and SQLite work, including removal before delivery.
      return await this.ctx.blockConcurrencyWhile(async () => {
        // An updated installation list or broker registration invalidates all pending receipts.
        if (!this.ready) {
          const stored = this.ctx.storage.kv;
          const registration = [cfg.client_id, cfg.installations];
          if (cfg.mode === "verify") registration.push("verify");
          const version = JSON.stringify(registration);
          if (stored.get("registration") !== version) {
            this.db.exec("DELETE FROM flows");
            stored.put("registration", version);
          }
          this.ready = true;
        }
        this.#purge();
        if ((path === "/start" || path === CALLBACK) && await this.ctx.storage.getAlarm() === null)
          await this.ctx.storage.setAlarm(Date.now() + TTL);
        return api ? this.#api(path, input) : this.#phone(req, path, params, cfg);
      });
    } catch {
      return error(503);
    }
  }

  async #api(path, data) {
    const { id, owner, ticket } = data;
    if (path === "/start") {
      if (this.db.exec("SELECT 1 FROM flows WHERE state = ?", data.state).toArray().length) return error(409);
      if (this.db.exec("SELECT count(*) AS n FROM flows").one().n >= 2048 ||
          this.db.exec("SELECT count(*) AS n FROM flows WHERE owner = ?", owner).one().n >= 32) return error(429);
      // Cancellation and collection free a slot, but do not reset this installation's minute.
      if (!this.db.exec(`INSERT INTO starts VALUES(?,1,?)
          ON CONFLICT(owner) DO UPDATE SET n=n+1 WHERE n<32`, owner, Date.now() + START_WINDOW).rowsWritten)
        return error(429);
      this.db.exec("INSERT INTO flows(id,owner,claim,state,challenge,expires) VALUES(?,?,?,?,?,?)",
        id, owner, data.claim_sha256, data.state, data.challenge, Date.now() + TTL);
      return Response.json({ ticket });
    }
    const [flow] = this.db.exec("SELECT * FROM flows WHERE id=? AND owner=? AND claim=?",
      id, owner, data.claimHash).toArray();
    if (!flow) return error(404);
    if (path === "/collect") {
      if (!flow.code) return error(409);
      if (flow.phrase !== data.phrase) {
        if (flow.failures >= 4) this.db.exec("DELETE FROM flows WHERE id=?", id);
        else this.db.exec("UPDATE flows SET failures=failures+1 WHERE id=?", id);
        return error(403);
      }
    }
    this.db.exec("DELETE FROM flows WHERE id=?", id);
    if (path === "/cancel") return Response.json({});
    return Response.json({ state: flow.state, code: await unseal(ticket, flow.code) });
  }

  async #phone(req, path, params, cfg) {
    const drill = cfg.mode === "drill";
    const verify = cfg.mode === "verify";
    if (path === "/open") {
      const ticket = params.get("ticket");
      if (!NONCE.test(ticket)) return invalid();
      const id = await digest(ticket);
      const [f] = this.db.exec("SELECT * FROM flows WHERE id=? AND browser IS NULL", id).toArray();
      if (!f || !cfg.installations.includes(f.owner)) return invalid();
      if (req.method === "GET") return drill ? page("trial", ticket) : page(verify ? "verify" : "open");
      if (!drill && params.has("deny")) return invalid();
      if (req.headers.get("Origin") !== cfg.origin) return page("origin");
      const browser = token();
      this.db.exec("UPDATE flows SET browser=? WHERE id=?", await digest(browser), id);
      return authorize(cfg, f, ticket + "." + browser, params.has("deny"));
    }
    const cookies = (req.headers.get("Cookie") || "").split(/;\s*/).filter(c => c.startsWith(COOKIE + "="));
    if (cookies.length !== 1) return invalid();
    const pair = cookies[0].slice(COOKIE.length + 1).split(".");
    if (pair.length !== 2 || !pair.every(v => NONCE.test(v))) return invalid();
    const [ticket, browser] = pair;
    const id = await digest(ticket);
    const [f] = this.db.exec("SELECT * FROM flows WHERE id=? AND browser=?", id, await digest(browser)).toArray();
    if (!f || !cfg.installations.includes(f.owner)) return invalid();
    if (path === "/done") return f.phrase ? page(drill ? "received" : verify ? "verified" : "done", f.phrase) : invalid();
    if (path !== CALLBACK || f.code || params.get("state") !== f.state ||
        (params.has("iss") && params.get("iss") !== ISSUER)) return invalid();
    const code = params.get("code");
    if (!params.has("error") && code && (!drill || code === "drill-" + f.challenge) && /^[!-~]{1,4096}$/.test(code) &&
        this.db.exec("SELECT count(*) AS n FROM displayed").one().n < 4096) {
      for (let i = 0; i < 3; i++) {
        const word = crypto.getRandomValues(new Uint32Array(1))[0];
        if (word >= 42 * 1e8) continue;
        const phrase = String(word % 1e8).padStart(8, "0");
        if (this.db.exec("INSERT OR IGNORE INTO displayed VALUES(?,?)", phrase, Date.now() + TTL).rowsWritten) {
          this.db.exec("UPDATE flows SET code=?,phrase=? WHERE id=?", await seal(ticket, code), phrase, id);
          return redirect("/done");
        }
      }
    }
    this.db.exec("DELETE FROM flows WHERE id=?", id);
    return invalid();
  }
}

export default { fetch: () => new Response(null, { status: 404 }) };
