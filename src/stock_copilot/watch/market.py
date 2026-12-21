"""Fetch only the extra feeds used by active rules."""

from ..market.dossier import MarketDossierService
from ..market.pulse import intraday_pulse
from ..market.session import trading_days


def fetch(requests):
    cache = MarketDossierService().cache_dir
    sources = {symbol: {name.split(".")[0] if not name.startswith("bar.") else "minute"
                        for name in fields}
               for symbol, fields in requests.items()}
    symbols = sorted(sources)
    rows = {}
    for start in range(0, len(symbols), 100):
        data = intraday_pulse(cache, symbols[start:start + 100], False, watch=True, sources=sources)
        day = data["generated_at"][:10].replace("-", "")
        prior = [d for d in trading_days() if d < day]
        for row in data["instruments"]:
            row["bars"] = row["minute"].pop("bars", [])
            if prior and row["levels"].get("high"):
                d = prior[-1]
                row["levels"]["as_of"] = f"{d[:4]}-{d[4:6]}-{d[6:]}T15:00:00+08:00"
            rows[row["symbol"]] = row
    return rows
