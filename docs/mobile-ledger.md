# 微信手机账本接入与回调服务

## 网络要求

**运行 OpenClaw 的电脑只需出站联网。** 不给它开放公网端口，不做端口映射或反向隧道。网关、微信桥、管理和 MCP 服务都保留原回环监听。微信通过腾讯 iLink 长轮询接收私聊，投资服务主动请求授权回执，同花顺只把手机浏览器带回独立站点。

独立站点由项目方或受信组织集中部署一次，可供多套安装使用。普通微信用户不操作终端。当前仓库不提供已上线的公共站点。没有受信站点或同花顺不接受该站点的回调时，保留助理连接，暂停手机账本授权。不要让用户发回浏览器地址、授权码或任何密码。

## 由站点运营者配置

1. 使用独立主机和独立 HTTPS 域名。向同花顺登记公共客户端，精确回调为 `https://consent.example.org/broker/oauth/callback`，替换示例域名。确认获准使用该回调且令牌端点允许公共客户端。仅在已获准动态注册时，可在安装本项目的独立服务器执行下列命令一次。失败时停止，不能换用公共回显服务。

   ```sh
   uv sync --locked
   uv run --locked python -c 'from stock_copilot.sync.oauth import register_client; print(register_client("https://consent.example.org/broker/oauth/callback"))'
   ```

2. 各安装自行生成独立凭证。下面的命令在 **OpenClaw 所在机器** 的新私有目录中运行，把同花顺返回的公共客户端标识替换到示例中。文件留在本机，仅将输出的 SHA-256 摘要交给站点运营者。禁止把密钥放在仓库、命令行参数、聊天或日志中。

   ```sh
   umask 077
   python3 - <<'PY'
   import hashlib, json, secrets
   secret = secrets.token_urlsafe(32)
   with open("mobile.json", "x") as f:
       json.dump(dict(origin="https://consent.example.org", client_id="<client-id>", secret=secret), f)
   print(hashlib.sha256(secret.encode()).hexdigest())
   PY
   ```

3. 运营者把以下 JSON 存在 **独立服务器** 的仓库外，只允许服务用户读写。不同安装的摘要分开登记。撤销时移除相应摘要并重启，所有待完成授权都会作废。若没有剩余安装，停用服务。

   ```json
   {
     "origin": "https://consent.example.org",
     "client_id": "<client-id>",
     "installations": ["<安装凭证的64位小写十六进制摘要>"]
   }
   ```

4. 在独立服务器运行单实例。只在该服务器的回环端口后面接 HTTPS 反向代理。保留原始 Host 和 Origin，关闭代理、CDN 和监控中的访问日志、请求采样与缓存，包括查询串、正文、Cookie、Authorization 和响应重定向地址。禁止第三方脚本、流量分析、共享域名下的其他应用和明文访问。禁止把请求转发到 OpenClaw 主机。限制连接速率，确保 TLS 证书与域名匹配。

   ```sh
   uv run --locked python -m stock_copilot.openclaw.relay /private/relay.json --port 8190
   ```

   例如在同一台独立服务器使用 Caddy，保持访问日志关闭。

   ```caddyfile
   consent.example.org {
       reverse_proxy 127.0.0.1:8190
   }
   ```

站点可见短时授权码和浏览器网络信息，不接收 PKCE verifier、同花顺访问令牌、账本、微信身份或本机地址。授权事务只保留在进程内存中，最多 5 分钟。启动多进程或多副本会导致回调丢失。启用前需用受控测试身份在手机网络上验证同花顺回调、授权码时限、取消、换票和实读。详情见[方案与验收](dev/2026-12-21-mobile-ledger-consent.md)。
