// Single-owner loopback test Gateways only. A TUI session key is not a user ID.
import { randomUUID } from "node:crypto";

export default {
  id: "stock-admission",
  name: "Stock-Copilot admission",
  register(api) {
    api.registerCommand({
      name: "stock",
      description: "股票助理测试 · 开通、进度、待处理",
      acceptsArgs: true,
      requireAuth: true,
      async handler(ctx) {
        const key = process.env.STOCK_COPILOT_LAB_BOT;
        const { gateway } = ctx.config;
        const auth = gateway?.auth;
        // A named proxy identity enables per-requester OAuth in Gateway TUI.
        const singleProxy = auth?.mode === "trusted-proxy" &&
          auth.trustedProxy?.allowLoopback === true &&
          auth.trustedProxy.allowUsers?.length === 1 &&
          Boolean(auth.trustedProxy.allowUsers[0]?.trim()) &&
          Boolean(ctx.senderId) && ctx.senderId === api.pluginConfig.profileId &&
          gateway.trustedProxies?.length === 1 && gateway.trustedProxies[0] === "127.0.0.1";
        if (!key || !ctx.isAuthorizedSender || ctx.channel !== "webchat" ||
            ctx.channelId !== "webchat" || ctx.sessionKey !== "agent:main:main" ||
            ctx.accountId || ctx.messageThreadId != null || gateway?.bind !== "loopback" ||
            (!singleProxy && (auth?.mode !== "token" || ctx.senderId || api.pluginConfig.profileId))) {
          return { text: "仅限隔离的本地测试网关主会话。" };
        }
        try {
          const response = await fetch(`http://127.0.0.1:${api.pluginConfig.port}/bot`, {
            method: "POST", redirect: "error", signal: AbortSignal.timeout(10000),
            headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
            body: JSON.stringify({
              event: randomUUID(), timestamp: Math.floor(Date.now() / 1000), text: ctx.args ?? "",
            }),
          });
          if (response.ok) return { text: (await response.json()).text };
        } catch {
          // Never echo request headers, transport exceptions or user input to chat.
        }
        return { text: "接入服务暂不可用，请稍后发送 /stock 进度。" };
      },
    });
  },
};
