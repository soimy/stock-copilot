import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from stock_copilot.auth import Credentials, KeyStore, local_workspace
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.market import pulse as p, risk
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


def test_prior_levels_uses_newfqkline_and_supports_bj(monkeypatch):
    days = [d for d in p.trading_days() if d < "20261228"][-20:]
    rows = [[f"{d[:4]}-{d[4:6]}-{d[6:]}", "9.0", "9.5", f"{10 + i * 0.1:.2f}", f"{8 - i * 0.05:.2f}", "100"]
            for i, d in enumerate(days)]
    seen = []

    def fake_get(url, *, params=None, timeout=None):
        seen.append((url, params["param"]))
        resp = Mock()
        resp.json.return_value = {"data": {"bj920001": {"qfqday": rows, "qt": {"bj920001": ["62", "测试", "920001"]}}}}
        return resp

    monkeypatch.setattr(p.requests, "get", fake_get)
    levels = p.prior_levels("920001.BJ", "2026-12-28")
    assert seen == [(risk.TENCENT_KLINE_URL, "bj920001,day,,,25,qfq")]
    assert levels == {"high": 11.9, "low": 7.05}


def test_prior_levels_rejects_wrong_security_suspension_and_short_history(monkeypatch, tmp_path):
    tx = "sh510300"
    dates = [day for day in p.trading_days() if day < "20261228"][-20:]
    rows = [[f"{day[:4]}-{day[4:6]}-{day[6:]}", 4, 4, 4.019, 3.997, 100] for day in dates]
    data = {"qt": {tx: ["1", "合成", "510300"]}, "qfqday": rows}
    monkeypatch.setattr(p.requests, "get", Mock(return_value=Mock(json=Mock(return_value={"data": {tx: data}}))))
    rows.append(["2026-12-28", 4, 4, 100, 1, 100])
    assert p.prior_levels("510300.SH", "2026-12-28") == {"high": 4.019, "low": 3.997}
    rows[3][-1] = 0
    assert not p.prior_levels("510300.SH", "2026-12-28")
    del rows[3]
    assert not p.prior_levels("510300.SH", "2026-12-28")
    data["qt"][tx][0] = "51"
    with pytest.raises(risk.SymbolMismatch):
        p.prior_levels("510300.SH", "2026-12-28")
    cached = tmp_path / "levels.json"
    result = p.cached(cached, 86400, "prior_v2", "2026-12-28", p.prior_levels, "510300.SH", "2026-12-28")
    assert "标的不匹配" in result["error"] and not cached.exists()


def test_breadth_cards_and_legacy_table(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(p, "datetime", clock)
    page = Mock()
    monkeypatch.setattr(p.requests, "get", Mock(return_value=page))
    counts = {"上涨": 10, "下跌": 12, "平盘": 1, "停牌": 2, "涨停": 3, "跌停": 4, "真实涨停": 1}
    stamp = "2026-12-17 10:01:00"
    cards = f'<div class="ma-meta-line">更新时间：{stamp}</div><div class="ma-kpi-sub">样本 25 家</div>'
    cards += "".join(f'<div class="ma-metric-card"><span class="ma-metric-label">{k}</span>'
                     f'<strong class="ma-metric-value is-up">{v}</strong></div>' for k, v in counts.items())
    page.content = cards.encode()
    expected = {"as_of": stamp, "up": 10, "down": 12, "limit_up": 3, "limit_down": 4}
    assert p.breadth() == expected
    for broken in (cards.replace("25 家", "26 家"), cards.replace("17 10", "16 10"),
                   cards.replace("17 10", "17 11"), cards.replace(">涨停<", ">ST涨停<")):
        page.content = broken.encode()
        with pytest.raises(ValueError):
            p.breadth()
    page.content = (f'<div class="market-activity-time">{stamp}</div><table><tr>'
                    '<td>上涨</td><td>10</td><td>下跌</td><td>12</td></tr>'
                    '<tr><td>涨停</td><td>3</td><td>跌停</td><td>4</td></tr></table>').encode()
    assert p.breadth() == expected


@pytest.mark.parametrize("error,reason", [(TimeoutError(), "timeout"), (ValueError(), "invalid_data"),
                                           (KeyError(), "missing_fields"), (ConnectionError(), "network")])
def test_pulse_diagnoses_failed_sources(tmp_path, error, reason):
    result = p.cached(tmp_path / "breadth.json", 60, "CLOSED", "2026-12-28", Mock(side_effect=error))
    assert result["reason"] == reason and "error" in result


def test_quote_inherits_batch_failure_reason(tmp_path, monkeypatch):
    symbol = "600001.SH"
    monkeypatch.setattr(p.MarketDossierService, "batch_quotes", Mock(side_effect=TimeoutError))
    result = p.intraday_pulse(tmp_path, [symbol], False, sources={symbol: {"quote"}})
    quote = result["instruments"][0]["quote"]
    assert quote["reason"] == "timeout" and not quote["fresh"]
