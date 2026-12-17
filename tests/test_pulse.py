import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from stock_copilot.auth import Credentials, KeyStore, local_workspace
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.market import pulse as p
from stock_copilot.mcp_server import copilot_get_intraday_pulse

NOW = datetime(2026, 12, 17, 10, 1, 5, tzinfo=p.CN_TZ)


def bars():
    return [
        {"day": (NOW - timedelta(minutes=30-i, seconds=5)).strftime("%Y-%m-%d %H:%M:%S"),
         "volume": 100, "amount": 1000, "open": 10, "high": 11, "low": 9, "close": 10}
        for i in range(31)
    ]


def test_vwap_and_missing_minutes():
    rows = bars()
    data = p.minute_metrics(rows, "2026-12-17")
    assert data["vwap"] == 10 and data["change_30m_pct"] == 0
    assert data["rolling_5m"]["volume"] == 500 and data["volume_5m_vs_prior"] == 1
    for time in ("09:31:15", "09:31:00"):
        with pytest.raises(ValueError):
            p.minute_metrics([rows[0], {**rows[1], "day": "2026-12-17 " + time}, rows[2]], "2026-12-17")
    del rows[3]
    assert p.minute_metrics(rows, "2026-12-17")["vwap"] is None
    assert "error" in p.minute_metrics(rows, "2026-12-18")
    rows[-1]["close"] = "NaN"
    with pytest.raises(ValueError):
        p.minute_metrics(rows, "2026-12-17")


def test_batch_preserves_exchange_and_handles_malformed_row(monkeypatch):
    def quote(tx, price, lots="100"):
        fields = [""] * 80
        fields[2], fields[3], fields[6], fields[10], fields[30] = tx[2:], price, "100", lots, "20261217100100"
        return f'v_{tx}="{"~".join(fields)}";'

    response = Mock(content=(quote("sz000001", "10") + quote("sh000001", "3000")
                             + quote("sh600001", "1", "bad")).encode())
    fetch = Mock(return_value=response)
    monkeypatch.setattr(p.requests, "get", fetch)
    result = p.MarketDossierService.batch_quotes(["000001.SH", "000001.SZ", "600001.SH"])
    assert fetch.call_count == 1 and result["000001.SH"]["price"] == 3000
    assert result["000001.SZ"]["price"] == 10 and "600001.SH" not in result


def test_pulse_isolated_caches_and_remote_parity(monkeypatch, capsys, sdk_remote):
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(p, "datetime", clock)
    fetch = Mock(return_value={"600001.SH": {"price": 11, "volume_lots": 10, "as_of": NOW.isoformat()}})
    monkeypatch.setattr(p.MarketDossierService, "batch_quotes", fetch)
    monkeypatch.setattr(p, "minute_bars", Mock(return_value=bars()))
    monkeypatch.setattr(p, "eastmoney", Mock(side_effect=TimeoutError))
    monkeypatch.setattr(p, "breadth", Mock(side_effect=AssertionError))
    monkeypatch.setattr(p, "turnover", Mock(side_effect=AssertionError))
    monkeypatch.setattr("stock_copilot.context_builder.sync_portfolio", Mock(side_effect=AssertionError))
    parser = build_parser()
    with local_workspace(Credentials()):
        assert copilot_get_intraday_pulse()["status"] == "no_snapshot"
        with pytest.raises(ValueError):
            CopilotContextService().get_intraday_pulse("600001,../bad")
        assert dispatch(parser.parse_args(["--personal", "pulse", "600001,600001", "--no-breadth"])) == 0
        first = json.loads(capsys.readouterr().out)
        assert first["count"] == 1 and first["breadth"] is None
        row = first["instruments"][0]
        assert row["quote"]["fresh"] and row["minute"]["vwap_deviation_pct"] == 10
        assert "error" in row["flow"] and not row["flow"]["is_intraday_realtime"]
        assert first == copilot_get_intraday_pulse("600001", False)
        clock.now.return_value += timedelta(seconds=21)
        assert not copilot_get_intraday_pulse("600001", False)["instruments"][0]["quote"]["fresh"]
        assert fetch.call_count == 1
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    clock.now.return_value = NOW
    assert dispatch(parser.parse_args(["pulse", "600001", "--no-breadth"])) == 0
    assert json.loads(capsys.readouterr().out) == first and fetch.call_count == 2
