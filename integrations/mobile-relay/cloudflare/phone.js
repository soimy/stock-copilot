const BROKER = "https://tzzb.10jqka.com.cn";
export const CALLBACK = "/broker/oauth/callback";
export const ISSUER = BROKER + "/";
export const COOKIE = "__Host-stock-browser";

export function redirect(location) {
  return new Response(null, { status: 303, headers: { Location: location } });
}

export function authorize(config, flow, cookie, deny) {
  const query = new URLSearchParams({
    client_id: config.client_id, response_type: "code", redirect_uri: config.origin + CALLBACK,
    scope: "tools.read", resource: BROKER + "/mcp", state: flow.state,
    code_challenge: flow.challenge, code_challenge_method: "S256",
  });
  const res = config.mode === "drill"
    ? redirect(CALLBACK + "?state=" + flow.state + (deny ? "&error=access_denied" : "&code=drill-" + flow.challenge))
    : redirect(BROKER + "/oauth2/authorize?" + query);
  res.headers.set("Set-Cookie", COOKIE + "=" + cookie + "; Max-Age=300; Path=/; Secure; HttpOnly; SameSite=Lax");
  return res;
}

// Values inserted into markup are validated base64url tickets or server-generated digits.
export function page(view, value) {
  const [title, body, action] = {
    trial: ["手机回调演练", "只测试这部手机能否完成回调。不登录同花顺，不读取或保存账本。",
      '<form method="post"><button>模拟同意</button><button formaction="/open?ticket=' + value + '&amp;deny=1">模拟拒绝</button></form>'],
    received: ["演练回调已到达", "在发起演练的设备上核对下方数字。没有发生真实授权。请勿发送到投资助理。",
      '<p class="phrase">演练核对 ' + value + '</p>'],
    refused: ["演练未完成", "已拒绝、链接失效或浏览器不匹配。没有发生真实授权。", ""],
    open: ["连接同花顺投资账本", "仅在你刚从微信发起授权时继续。下一步到同花顺官网登录，允许只读查询账户、持仓和交易流水。核对账户后才会保存，不会下单。",
      '<form method="post"><button>前往同花顺</button></form>'],
    done: ["回微信核对授权", "请长按复制下方整条指令，尽快发回原微信私聊。核对账户后才会保存账本。",
      '<p class="phrase">核对授权 ' + value + '</p>'],
    failed: ["授权未完成", "授权已取消、链接失效或浏览器不匹配。请回原微信私聊发「取消账本」，再重新发起授权。", ""],
  }[view];
  const nonce = crypto.randomUUID();
  return new Response(`<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>${title} · Stock-Copilot</title>
<style nonce="${nonce}">
*{box-sizing:border-box}body{margin:0;background:#f3f6f5;color:#14352f;font:16px/1.65 system-ui,sans-serif}
main{max-width:460px;margin:auto;padding:10vh 24px}header{font-size:15px;font-weight:700;color:#136550}
article{margin:28px 0 18px;background:white;padding:24px;border:1px solid #dae6e1;border-radius:20px}
h1{font-size:24px;line-height:1.35;margin:0 0 14px}p{margin:0;color:#415d56}
button,.phrase{margin-top:24px;padding:14px;border:0;border-radius:12px;background:#08644e;color:white;
width:100%;text-align:center;font-size:18px;font-weight:600}.phrase{user-select:all;-webkit-user-select:all}
small{display:block;color:#526b64;line-height:1.55}
</style><main><header>Stock-Copilot · 投资账本</header>
<article><h1>${title}</h1><p>${body}</p>${action}</article>
<small>请勿转发此页。不要在聊天中提供密码、短信验证码或浏览器地址。</small></main></html>`, {
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Referrer-Policy": view === "open" || view === "trial" ? "strict-origin" : "no-referrer",
      "Content-Security-Policy": `default-src 'none'; style-src 'nonce-${nonce}'; frame-ancestors 'none'; base-uri 'none'; form-action 'self' ${BROKER}`,
    },
  });
}
