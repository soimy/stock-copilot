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
  const login = '<form method="post"><button>前往同花顺</button></form>';
  const [title, body, form = ""] = {
    trial: ["微信授权演练", "仅测试微信授权流程，不登录同花顺，不读取账本。",
      '<form method="post"><button>模拟同意</button><button formaction="/open?ticket=' + value + '&amp;deny=1">模拟拒绝</button></form>'],
    received: ["回微信完成演练", "复制下方指令，回刚才的助理私聊粘贴发送。"],
    refused: ["演练未完成", "已拒绝或链接失效。回刚才的助理私聊发「取消演练」，再发「授权演练」可重试。"],
    origin: ["无法确认网页来源", "请回原微信私聊，重新打开助理发来的链接。不要从转发消息进入。"],
    verify: ["验证同花顺授权", "本次会真实登录并申请只读权限。助理只验证授权，不查询或保存账本。", login],
    verified: ["回微信完成验证", "复制下方指令，回原微信私聊粘贴发送。本次不查询或保存账本。"],
    open: ["连接同花顺账本", "请仅在刚发送「授权账本」后继续。只读查询账户、持仓和当日流水，不会下单。回微信确认后才保存。", login],
    done: ["回微信发送核对指令", "复制下方指令，回原微信私聊粘贴发送。核对账户后才保存。"],
    failed: ["授权未完成", "已取消或链接失效。如需重试，回原微信私聊先发「取消账本」，再发「授权账本」。"],
  }[view];
  const nonce = crypto.randomUUID();
  const result = view === "done" || view === "received" || view === "verified";
  const action = result ? `
<p id="phrase">${view === "received" ? "核对演练 " : "核对授权 "}${value}</p>
<button id="copy" hidden>复制整条指令</button>
<small role="status">长按上方整行，选择「复制」。</small>
<script nonce="${nonce}">
const button = document.getElementById("copy");
const statusLine = document.querySelector('[role="status"]');
if (navigator.clipboard && navigator.clipboard.writeText) {
  button.hidden = false;
  statusLine.textContent = "";
  button.onclick = async () => {
    try {
      await navigator.clipboard.writeText(document.getElementById("phrase").textContent);
      statusLine.textContent = "已复制";
    } catch {
      statusLine.textContent = "未能复制，请长按上方整行复制。";
    }
  };
}
</script>` : form;
  return new Response(`<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>${title} · Stock-Copilot</title>
<style nonce="${nonce}">
*{box-sizing:border-box}body{margin:0;background:#f4f7f4;color:#123b31;font:16px/1.6 "PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:460px;margin:auto;padding:clamp(24px,8vh,80px) 16px}header{font-size:15px;font-weight:700;color:#136550}
article{margin:20px 0 16px;background:white;padding:24px 20px;border:1px solid #dae6e1;border-radius:18px}
h1{font-size:23px;line-height:1.35;margin:0 0 12px}p{margin:0;color:#415d56}
button{margin-top:20px;padding:14px;border:0;border-radius:12px;background:#08644e;color:white;
width:100%;font:inherit;font-size:17px;font-weight:600;cursor:pointer}
button+button{margin-top:10px;background:#edf3f0;color:#24463e}
#phrase{margin-top:20px;padding:14px 0;border-block:1px dashed #abc8bc;color:#123b31;text-align:center;
font-size:21px;font-weight:600;font-variant-numeric:tabular-nums;user-select:all;-webkit-user-select:all}
small{display:block;color:#526b64;font-size:14px}small[role]{text-align:center;color:#08644e;margin-top:10px}
</style><main><header>Stock-Copilot · 投资账本</header>
<article><h1>${title}</h1><p>${body}</p>${action}</article>
<small>仅限本人操作，请勿转发。不要在聊天中发送密码、短信验证码或网页地址。</small></main></html>`, {
    status: view === "origin" ? 403 : 200,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      // A no-referrer form POST can send Origin: null. Only send the origin, never the ticket.
      "Referrer-Policy": form ? "strict-origin" : "no-referrer",
      "Content-Security-Policy": `default-src 'none'; style-src 'nonce-${nonce}'; ` +
        (result ? `script-src 'nonce-${nonce}'; ` : "") + `frame-ancestors 'none'; base-uri 'none'; form-action 'self' ${BROKER}`,
    },
  });
}
