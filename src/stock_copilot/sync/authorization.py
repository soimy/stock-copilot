"""Public TZZB endpoints and consent request. No token or workspace access."""

import re
from urllib.parse import urlencode, urlsplit

ORIGIN = "https://tzzb.10jqka.com.cn"
MCP_URL = ORIGIN + "/mcp"
SCOPE = "tools.read"
MOBILE_CALLBACK = "/broker/oauth/callback"


def relay_origin(origin: str) -> str:
    if (not re.fullmatch(r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
                         r"(?::[1-9][0-9]{0,4})?", origin) or urlsplit(origin).port == 443):
        raise ValueError("须提供规范的 HTTPS 域名，不含路径和默认端口")
    return origin


def authorization_url(cid: str, redirect: str, state: str, challenge: str) -> str:
    return (
        ORIGIN
        + "/oauth2/authorize?"
        + urlencode(
            {
                "client_id": cid,
                "response_type": "code",
                "redirect_uri": redirect,
                "scope": SCOPE,
                "resource": MCP_URL,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )
