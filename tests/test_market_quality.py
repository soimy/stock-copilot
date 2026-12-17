import json
import os
from datetime import datetime, timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

from stock_copilot.auth import Credentials, local_workspace
from stock_copilot.ledger_db import position_freshness
from stock_copilot.market import dossier as d
from stock_copilot.market.session import CN_TZ, session_at


@pytest.fixture
def market():
    with local_workspace(Credentials()):
        yield d.MarketDossierService()


def at(clock):
    return datetime.fromisoformat("2026-12-17T" + clock).replace(tzinfo=CN_TZ)


def test_late_session_requires_full_current_day(monkeypatch, market):
    assert session_at(at("09:20")) == "OPEN_AUCTION"
    assert session_at(at("12:00")) == "LUNCH_BREAK"
    assert session_at(at("14:57")) == "CLOSE_AUCTION"
    assert session_at(at("14:57").replace(month=10, day=1)) == "NON_TRADING_DAY"
    assert session_at(at("14:57").replace(year=2099)) == "CALENDAR_UNKNOWN"
    assert d.late_session("600001", at("14:29"))["status"] == "not_in_late_session"
    assert d.late_session("600001", at("14:46")) == {"date": "2026-12-17", "status": "in_progress"}
    bars = pd.DataFrame({
        "日期": [t.strftime("%Y-%m-%d %H:%M") for start in ("09:45","13:15")
                 for t in pd.date_range(at(start), periods=8, freq="15min")],
        "开盘": 10, "收盘": 11, "成交额": 100,
    })
    monkeypatch.setattr(d, "minute_bars", Mock(return_value=[]))
    fetch = Mock(return_value=bars.iloc[:-1])
    monkeypatch.setattr(d.ef.stock, "get_quote_history", fetch)
    assert d.late_session("600001", at("15:01"))["status"] == "incomplete"
    fetch.return_value = bars
    result = d.late_session("600001", at("15:01"))
    assert result["change_1430_to_1500_pct"] == 10
    assert result["amount_share_of_day_pct"] == 12.5
    clock = Mock()
    monkeypatch.setattr(d, "datetime", clock)
    clock.now.return_value = at("09:14")
    before = market._cache_path("600001.SH")
    clock.now.return_value = at("09:26")
    assert before != market._cache_path("600001.SH")
    clock.now.return_value = at("14:46")
    old = market._cache_path("600001.SH")
    clock.now.return_value = at("15:01")
    assert old != market._cache_path("600001.SH")


def test_unavailable_flow_is_not_neutral(monkeypatch, market):
    flow = d.daily_flow(pd.DataFrame([{"日期": "2026-12-16", "主力净流入": "--"}]))
    assert flow["as_of_date"] == "2026-12-16" and not flow["is_intraday_realtime"]
    assert flow["today_main_net_inflow_wan"] is flow["5d_cumulative_main_net_wan"] is None
    assert flow["flow_verdict"] is None
    for method in ("_fetch_tencent_orderbook_and_quote", "_fetch_news_and_announcements",
                   "_fetch_fundamentals_or_etf_profile"):
        monkeypatch.setattr(market, method, Mock(return_value={}))
    monkeypatch.setattr(market, "_fetch_technicals", Mock(return_value={"price": float("inf")}))
    monkeypatch.setattr(market, "_fetch_capital_flow_and_late_session", Mock(return_value={
        "capital_flow": flow, "late_session_30m": {"status": "complete"}}))
    for _ in range(2):
        packet = market.build_dossier("600001")
        json.dumps(packet, allow_nan=False)
        assert packet["1_price_and_technicals"]["price"] is None


def test_fundamental_fallback_preserves_field_age(market, monkeypatch):
    fetch = Mock(side_effect=[{"ROE": 0, "净利润": 1e8}, {"净利润": 2e8}, OSError()])
    monkeypatch.setattr(d.ef.stock, "get_base_info", fetch)
    first = market._fetch_fundamentals_or_etf_profile("600001", "STOCK", {})
    second = market._fetch_fundamentals_or_etf_profile("600001", "STOCK", {})
    other = market._fetch_fundamentals_or_etf_profile("00001.HK", "STOCK", {})
    assert other["roe_pct"] is None and (market.cache_dir / "base_00001.HK.json").exists()
    assert first["roe_pct"] == second["roe_pct"] == 0
    assert second["degraded_fields"]["roe_pct"]
    assert second["latest_net_profit_yi"] == 2 and second["industry"] is None


def test_search_reload_only_provider_keys(tmp_path, monkeypatch, market):
    monkeypatch.setenv("BOCHA_API_KEY", "fixture")
    (tmp_path / ".env").write_text("DEEPSEEK_API_KEY=fake\nSTOCK_COPILOT_SERVER=ignored\n")
    search = market.web_search
    monkeypatch.setattr(search, "_search_deepseek", Mock(return_value={"ok": True, "results": []}))
    monkeypatch.setattr(search, "_search_bocha", Mock(side_effect=AssertionError()))
    assert search.search("测试研报")["ok"]
    assert "STOCK_COPILOT_SERVER" not in os.environ


def test_old_broker_timestamp_does_not_qualify_for_intraday():
    now = datetime.now(CN_TZ)
    report = {"status": "complete", "stale": False, "latest_snapshot_date": now.date().isoformat(),
              "last_broker_sync_at": {"one": now.isoformat()}}
    assert position_freshness(report)["positions_recent"]
    for stamp in (None, "invalid", (now - timedelta(days=2)).isoformat()):
        report["last_broker_sync_at"]["two"] = stamp
        assert not position_freshness(report)["positions_recent"]


def test_close_fallback_keeps_auction_and_excludes_after_hours(monkeypatch):
    monkeypatch.setattr(d.ef.stock, "get_quote_history", Mock(side_effect=ConnectionError))
    bars = [{"day": t.strftime("%Y-%m-%d %H:%M:%S"), "open": 10, "close": 11,
             "high": 11, "low": 10, "volume": 10, "amount": 100}
            for start in ("09:31", "13:01") for t in pd.date_range(at(start), periods=120, freq="min")
            if t.strftime("%H:%M") not in ("14:58", "14:59")]
    bars.append(dict(bars[-1], day="2026-12-17 15:05:00", amount=1e9))
    monkeypatch.setattr(d, "minute_bars", Mock(return_value=bars))
    result = d.late_session("600001.SH", at("16:01"))
    assert result["source"] == "sina_1m" and result["change_1430_to_1500_pct"] == 10
    assert result["amount_share_of_day_pct"] == round(28 / 238 * 100, 2)
    del bars[5]
    assert d.late_session("600001.SH", at("16:01"))["status"] == "incomplete"
