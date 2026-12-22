"""One JSON request per process. Only public feeds, no portfolio service or MCP login."""

import json
import os
import sys
from contextlib import redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


def isolate_worker() -> None:
    # Both files are read at import time, even before the first request.
    package = Path(find_spec("efinance").origin).parent
    if (not os.getenv("HOME") or Path.home().resolve() != Path.cwd()
            or (Path(__file__).resolve().parents[2] / ".env").exists()
            or (package / "data/search-cache-v2.json").exists()):
        sys.exit(1)
    os.umask(0o077)
    import efinance
    # The locked efinance version otherwise writes every symbol to site-packages.
    efinance.utils.SEARCH_RESULT_CACHE_PATH = os.devnull


if __name__ == "__main__":
    isolate_worker()

from ..market.alerts import flash
from ..market.dossier import MarketDossierService, canonical_symbol
from ..market.pulse import INDICES, intraday_pulse


def instrument(value: str) -> str:
    symbol = canonical_symbol(value)
    # Bare codes are also used by the history provider. Reject conflicting markets.
    if symbol in INDICES:
        return symbol
    if not symbol.endswith((".SH", ".SZ", ".BJ")) or canonical_symbol(symbol[:6]) != symbol:
        raise ValueError("无效的证券代码或市场")
    return symbol


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["pulse", "dossier", "flash"]
    symbols: list[str] = Field(default_factory=list, max_length=3)
    keywords: str = Field(default="", max_length=40)

    @model_validator(mode="after")
    def check_targets(self):
        self.symbols = [instrument(v) for v in self.symbols]
        if self.operation == "flash" and self.symbols:
            raise ValueError("快讯只支持关键词")
        if self.operation != "flash" and self.keywords:
            raise ValueError("仅快讯支持关键词")
        if self.operation == "dossier" and (len(self.symbols) != 1 or self.symbols[0] in INDICES):
            raise ValueError("请指定一只股票或 ETF")
        return self


def query(request: Query) -> dict:
    cache = Path.home() / "market_cache"
    if request.operation == "flash":
        # Filter locally. No question text or arbitrary URL goes to the provider.
        data = flash(cache, request.keywords)
        if "items" in data:
            data["total_matches"] = len(data["items"])
            data["items"] = [{**item, "text": item["text"][:360]} for item in data["items"][:8]]
            data["count"] = len(data["items"])
        return data
    if request.operation == "pulse":
        return intraday_pulse(cache, list(dict.fromkeys(request.symbols)), include_market_breadth=True)

    packet = MarketDossierService(public_cache_dir=cache).build_dossier(request.symbols[0])
    # A historical-feed error can contain exception text. Do not relay it to chat.
    technicals = packet["1_price_and_technicals"]
    news = packet["3_news_and_announcements"]
    return {
        **{k: packet[k] for k in ("symbol", "name", "asset_type", "generated_at", "session", "quote")},
        "technicals": {"error": "日线数据缺失"} if "error" in technicals else technicals,
        "orderbook_and_flow": packet["2_orderbook_and_capital_flow"],
        "announcements": news["official_announcements"],
        "news": news["recent_media_news"],
        "fundamentals": packet["4_fundamentals_or_etf_profile"],
    }


def reply(raw: bytes) -> str:
    if len(raw) > 4096:
        return '{"error":"查询过长，请缩短后重试。"}'
    try:
        request = Query.model_validate_json(raw)
    except ValidationError:
        return '{"error":"请核对查询类型和证券代码，暂仅支持 A 股和场内 ETF。"}'
    try:
        data = query(request)
        return json.dumps(data, ensure_ascii=False, allow_nan=False)
    except Exception:
        return '{"error":"行情服务暂不可用，请稍后重试。"}'


if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        result = reply(sys.stdin.buffer.read(4097))
    print(result)
