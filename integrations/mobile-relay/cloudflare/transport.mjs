// JSON-lines bridge for the Python investor test suite. No external redirects or listeners.
import { createInterface } from "node:readline";
import { drill, origin, runtime } from "./fixture.mjs";

const mf = runtime(process.argv.includes("--drill") ? { settings: drill } : {});
try {
  for await (const line of createInterface({ input: process.stdin })) {
    const { path, method, headers, body } = JSON.parse(line);
    const response = await mf.dispatchFetch(origin + path, {
      method, headers, body: body || undefined, redirect: "manual",
    });
    process.stdout.write(JSON.stringify({
      status: response.status, headers: Object.fromEntries(response.headers), text: await response.text(),
    }) + "\n");
  }
} finally {
  await mf.dispose();
}
