"""Only for the dedicated container behind the trusted HTTPS ingress."""

from pathlib import Path

import uvicorn

from stock_copilot.openclaw.relay import RelayConfig, create_relay


if __name__ == "__main__":
    try:
        config = RelayConfig.model_validate_json(Path("/run/secrets/relay.json").read_bytes())
    except (OSError, ValueError):
        raise SystemExit("Invalid relay configuration") from None
    uvicorn.run(create_relay(config), host="0.0.0.0", port=8080, workers=1,
                access_log=False, proxy_headers=False, ws="none")
