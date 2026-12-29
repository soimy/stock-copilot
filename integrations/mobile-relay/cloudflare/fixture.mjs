import { Miniflare, convertV4MiniflareOptions } from "miniflare";
import { createHash, randomBytes } from "node:crypto";
import { readFileSync } from "node:fs";

export const origin = "https://stock.nanoo.app";
export const hash = value => createHash("sha256").update(value).digest("hex");
export const nonce = () => randomBytes(32).toString("base64url");
export const keys = ["s".repeat(43), "b".repeat(43)];
export const config = { origin, mode: "broker", client_id: "test-client", installations: keys.map(hash) };
export const drill = { ...config, mode: "drill", client_id: "stock-copilot-drill-v1" };

export function runtime({ persist, settings = config, source } = {}) {
  const shared = { compatibilityDate: "2026-12-01", modules: true };
  const binding = { className: "Receipts", useSQLite: true };
  return new Miniflare(convertV4MiniflareOptions({
    resourcePersistencePath: persist, logRequests: false, cf: false,
    workers: [
      {
        ...shared, name: "pages", scriptPath: "pages/_worker.js",
        durableObjects: { RECEIPTS: { ...binding, scriptName: "stock-nano-receipts" } },
        serviceBindings: { ASSETS: () => new Response(readFileSync("pages/index.html")) },
      },
      {
        ...shared, name: "stock-nano-receipts",
        modules: [
          { type: "ESModule", path: "receipts.js", contents: source || readFileSync("receipts.js", "utf8") },
          { type: "ESModule", path: "phone.js" },
        ],
        durableObjects: { RECEIPTS: binding },
        bindings: { RELAY_CONFIG: JSON.stringify(settings) },
      },
    ],
  }));
}
