"""Public TZZB endpoints and consent request. No token or workspace access."""

from urllib.parse import urlencode

ORIGIN = "https://tzzb.10jqka.com.cn"
MCP_URL = ORIGIN + "/mcp"
SCOPE = "tools.read"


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
