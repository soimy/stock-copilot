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
    monkeypatch.setattr(d, "eastmoney_klines", fetch)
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
    monkeypatch.setattr(d, "_eastmoney_base", fetch)
    monkeypatch.setattr(d, "_eastmoney_f10_fundamentals", Mock(return_value={}))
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
    monkeypatch.setattr(d, "eastmoney_klines", Mock(side_effect=ConnectionError))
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


def test_capital_flow_sina_fallback_and_tushare_priority(market, monkeypatch):
    from stock_copilot.market import sources

    clock = Mock(wraps=datetime)
    clock.now.return_value = at("16:01")
    monkeypatch.setattr(d, "datetime", clock)
    monkeypatch.setattr(d, "late_session", Mock(return_value={"date": "2026-12-17", "status": "complete"}))
    monkeypatch.setattr(d, "_eastmoney_daily_flow", Mock(side_effect=ConnectionError("EOF")))

    sina_rows = [
        {"opendate": f"2026-12-{day:02d}", "r0": "10000000", "r1": "10000000", "r2": "0", "r3": "0",
         "r0_net": "6000000", "r1_net": "4000000", "r3_net": "-1000000"}
        for day in (17, 16, 15, 14, 11)
    ]
    sina_get = Mock(return_value=Mock(json=Mock(return_value=sina_rows)))
    monkeypatch.setattr(d.requests, "get", sina_get)

    res = market._fetch_capital_flow_and_late_session("510300.SH")
    flow = res["capital_flow"]
    assert flow["source"] == "sina"
    assert flow["today_main_net_inflow_wan"] == 1000.0
    assert flow["5d_cumulative_main_net_wan"] == 5000.0
    assert flow["today_main_net_ratio_pct"] == 50.0
    assert flow["flow_verdict"] == "主力明显净流入"

    # Warm cache serves repeat CLOSED call without hitting upstream again
    assert market._fetch_capital_flow_and_late_session("510300.SH")["capital_flow"]["source"] == "sina"
    assert sina_get.call_count == 1

    # When TUSHARE_TOKEN is set, stocks prioritize Tushare moneyflow on refresh
    monkeypatch.setenv("TUSHARE_TOKEN", "ts-demo")
    ts_items = [
        ["600001.SH", f"202612{day:02d}", 200.0, 50.0, 100.0, 50.0, 10.0, 20.0]
        for day in (11, 14, 15, 16, 17)
    ]
    monkeypatch.setattr(
        sources.requests, "post",
        Mock(return_value=Mock(json=Mock(return_value={
            "code": 0,
            "data": {
                "fields": ["ts_code", "trade_date", "buy_elg_amount", "sell_elg_amount",
                           "buy_lg_amount", "sell_lg_amount", "buy_sm_amount", "sell_sm_amount"],
                "items": ts_items,
            },
        }))),
    )
    ts_flow = market._fetch_capital_flow_and_late_session("600001.SH", force_refresh=True)["capital_flow"]
    assert ts_flow["source"] == "tushare"
    assert ts_flow["today_main_net_inflow_wan"] == 200.0
    assert ts_flow["5d_cumulative_main_net_wan"] == 1000.0


def test_fundamental_f10_fallback_and_cold_cache_overlay(market, monkeypatch):
    monkeypatch.setattr(d, "_eastmoney_base", Mock(side_effect=ConnectionError("push2 EOF")))

    f10_calls = []

    def fake_get(url, *, params=None, headers=None, timeout=None):
        f10_calls.append(url)
        resp = Mock()
        if "ZYZBAjaxNew" in url:
            resp.json.return_value = {"data": [{
                "SECURITY_CODE": "600519", "ROEJQ": 24.5, "XSMLL": 89.6, "XSJLL": 50.9, "PARENTNETPROFIT": 6.4e10,
            }]}
        else:
            resp.json.return_value = {"jbzl": [{"SECURITY_CODE": "600519", "EM2016": "食品饮料-白酒"}]}
        return resp

    monkeypatch.setattr(d.requests, "get", fake_get)
    first = market._fetch_fundamentals_or_etf_profile("600519.SH", "STOCK", {"pe_ttm": 22.0, "pb": 7.5, "total_mkt_cap_yi": 19000.0})
    assert first["source"] == "eastmoney_f10"
    assert first["industry"] == "食品饮料-白酒"
    assert first["roe_pct"] == 24.5 and first["latest_net_profit_yi"] == 640.0
    assert first["pe_ttm"] == 22.0 and len(f10_calls) == 2

    # Second call hits cold cache (no extra F10 HTTP calls) while overlaying live quote valuation
    second = market._fetch_fundamentals_or_etf_profile("600519.SH", "STOCK", {"pe_ttm": 23.5, "pb": 8.0, "total_mkt_cap_yi": 19500.0})
    assert second["pe_ttm"] == 23.5 and second["total_market_cap_yi"] == 19500.0
    assert second["roe_pct"] == 24.5 and len(f10_calls) == 2


def test_stale_flow_not_cached_and_valid_fallback_wins(market, monkeypatch):
    day = "2026-12-17"
    stale = {"as_of_date": "2026-12-16", "today_main_net_inflow_wan": 1}
    fresh = {"as_of_date": day, "today_main_net_inflow_wan": 0}
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    monkeypatch.setattr(d, "late_session", Mock(return_value={"date": day, "status": "complete"}))
    ts = Mock(return_value=stale)
    monkeypatch.setattr(d, "_tushare_daily_flow", ts)
    monkeypatch.setattr(d, "_eastmoney_daily_flow", Mock(return_value=dict(fresh, today_main_net_inflow_wan=None)))
    monkeypatch.setattr(d, "_sina_daily_flow", Mock(side_effect=[TimeoutError, fresh]))
    path = market.cache_dir / "warm_flow_600001.SH.json"
    for expected in (stale, fresh, fresh):
        actual = market._fetch_capital_flow_and_late_session("600001.SH", now=at("15:02"))
        assert expected.items() <= actual["capital_flow"].items()
        assert path.exists() == (expected == fresh)
    assert ts.call_count == 2


def test_sina_flow_requires_unique_dates_and_complete_denominator(monkeypatch):
    row = {"opendate": "2026-12-17", "r0_net": 3000, "r1_net": 7000, "r0": 1000}
    rows = [dict(row, opendate="2026-12-16"), row]
    monkeypatch.setattr(d.requests, "get", Mock(return_value=Mock(json=Mock(return_value=rows))))
    flow = d._sina_daily_flow("600001.SH")
    assert flow["as_of_date"] == "2026-12-17" and flow["today_main_net_inflow_wan"] == 1
    assert flow["today_main_net_ratio_pct"] is None and flow["5d_cumulative_main_net_wan"] is None
    rows.append(row)
    with pytest.raises(ValueError, match="日期"):
        d._sina_daily_flow("600001.SH")


def test_consolidated_profit_and_bank_margin(market, monkeypatch):
    sym = "000001.SZ"
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    row = dict(ts_code=sym, end_date="20260930", ann_date="20261030", update_flag="1",
               roe=6, roe_waa=8, netprofit_margin=38, grossprofit_margin=None, profit_dedt=-2e8)
    query = Mock(side_effect=[
        [{"ts_code": sym, "industry": "银行"}],
        [dict(row, update_flag="0", roe_waa=7), row],
        [dict(row, report_type="2", n_income_attr_p=-1e8), dict(row, report_type="1", n_income_attr_p=10e8)],
    ])
    monkeypatch.setattr(d, "tushare_query", query)
    (market.cache_dir / f"base_{sym}.json").write_text(json.dumps({"gross_margin_pct": {"value": 99}}))
    fund = market._fetch_fundamentals_or_etf_profile(sym, "STOCK", {})
    assert fund["roe_pct"] == 8 and fund["latest_net_profit_yi"] == 10
    assert fund["gross_margin_pct"] is None and "gross_margin_pct" not in fund["degraded_fields"]
    assert "profit_dedt" not in query.call_args_list[1].kwargs["fields"]
    assert query.call_args.args[1]["period"] == "20260930"


def test_partial_push2_f10_live_overlay_and_stale_core(market, monkeypatch):
    sym = "600001.SH"
    push = Mock(side_effect=[{"所处行业": "合成", "总市值": 1e9, "市净率": 2}, {}, {}])
    f10 = Mock(side_effect=[{"ROE": 5, "毛利率": 20, "净利率": 15, "净利润": 2e8}, {}, {"ROE": 9}])
    monkeypatch.setattr(d, "_eastmoney_base", push)
    monkeypatch.setattr(d, "_eastmoney_f10_fundamentals", f10)
    quote = {"pb": 3, "total_mkt_cap_yi": 20}
    path = market.cache_dir / f"cold_fund_{sym}.json"
    first = market._fetch_fundamentals_or_etf_profile(sym, "STOCK", quote)
    assert first["roe_pct"] == 5 and first["pb"] == 3 and first["total_market_cap_yi"] == 20
    assert "pb" not in json.loads(path.read_text())["fields"]
    second = market._fetch_fundamentals_or_etf_profile(sym, "STOCK", {"pb": 0}, force_refresh=True)
    assert second["pb"] == 0 and second["total_market_cap_yi"] is None and push.call_count == 1
    os.utime(path, (0, 0))
    stale = market._fetch_fundamentals_or_etf_profile(sym, "STOCK", {})
    assert stale["roe_pct"] == 5 and stale["degraded_fields"]["roe_pct"]
    assert path.stat().st_mtime == 0
    assert market._fetch_fundamentals_or_etf_profile(sym, "STOCK", {}, force_refresh=True)["roe_pct"] == 9


def test_news_partial_failure_retry_and_force(market, monkeypatch):
    notice = Mock(json=Mock(return_value={"data": {"list": [{"notice_date": "2026-12-17", "title": "A"}]}}))
    get = Mock(side_effect=[TimeoutError, notice, notice])
    news = Mock(return_value=pd.DataFrame([{"新闻标题": "B"}]))
    monkeypatch.setattr(d.requests, "get", get)
    monkeypatch.setattr(d.ak, "stock_news_em", news)
    fetch = market._fetch_news_and_announcements
    assert fetch("600001.SH", "STOCK")["unavailable"] == ["official_announcements"]
    assert fetch("600001.SH", "STOCK")["official_announcements"][0]["title"] == "A"
    assert get.call_count == 2 and news.call_count == 1
    fetch("600001.SH", "STOCK", force_refresh=True)
    assert get.call_count == 3 and news.call_count == 2


@pytest.mark.parametrize("start", ["09:16", "10:01", "14:57"])
def test_live_ttl_and_session_transition(start, market, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = at(start)
    monkeypatch.setattr(d, "datetime", clock)
    quote = Mock(side_effect=lambda *args: {"price": 10, "as_of": clock.now.return_value.isoformat()})
    monkeypatch.setattr(market, "_fetch_tencent_orderbook_and_quote", quote)
    for method in ("_fetch_technicals", "_fetch_fundamentals_or_etf_profile", "_fetch_news_and_announcements"):
        monkeypatch.setattr(market, method, Mock(return_value={}))
    late = {"late_session_30m": {"status": "in_progress"}}
    monkeypatch.setattr(market, "_fetch_capital_flow_and_late_session", Mock(return_value=late))
    for prefix in ("cold_news_ann_", "cold_news_STOCK_", "cold_fund_"):
        (market.cache_dir / f"{prefix}600001.SH.json").write_text("{}")
    market.build_dossier("600001")
    clock.now.return_value += timedelta(seconds=14)
    market.build_dossier("600001")
    assert quote.call_count == 1
    clock.now.return_value += timedelta(seconds=2)
    market.build_dossier("600001")
    assert quote.call_count == 2

    def crossing(*args, **kwargs):
        assert kwargs["now"] == at("14:59:59")
        clock.now.return_value = at("15:00:01")
        return {}
    clock.now.return_value = at("14:59:59")
    monkeypatch.setattr(market, "_fetch_technicals", crossing)
    result = market.build_dossier("600002")
    assert result["session"] == "CLOSE_AUCTION" and result["session_changed"]
    assert result["quote"]["fresh"] is False
    assert not list(market.cache_dir.glob("600002*"))


def test_direct_eastmoney_requests_do_not_search_or_retry(monkeypatch):
    data = {"market": 1, "code": "600001", "klines": ["2026-12-17,10000,20,30,40,50,5"]}
    get = Mock(side_effect=[Mock(json=Mock(return_value={"data": data})),
                            Mock(json=Mock(return_value={"data": {"f107": 1, "f57": "600001", "f173": 6}})),
                            d.requests.Timeout()])
    monkeypatch.setattr(d.requests, "get", get)
    assert d._eastmoney_daily_flow("600001.SH")["today_main_net_inflow_wan"] == 1
    assert d._eastmoney_base("600001.SH") == {"ROE": 6}
    assert d._eastmoney_base("600001.SH") == {}
    assert get.call_count == 3
    for call in get.call_args_list:
        assert call.kwargs["params"]["secid"] == "1.600001" and call.kwargs["timeout"] == 4


def test_etf_profile_ttl_and_iopv(monkeypatch, market):
    values = Mock(return_value=("2026-09-30", [{"code": "600001", "name": "合成", "weight_pct": 2}]))
    monkeypatch.setattr(d, "_etf_holdings", values)
    sym = "530060.SH"
    assert d.classify_asset_type(sym) == d.classify_asset_type("158001.SZ") == "ETF"
    path = market.cache_dir / f"cold_fund_{sym}.json"
    for age, force, expected in [(0, False, 1), (21599, True, 1), (21601, True, 2),
                                 (86399, False, 2), (86401, False, 3)]:
        if path.exists():
            os.utime(path, (d.time.time() - age,) * 2)
        item = market._fetch_fundamentals_or_etf_profile(
            sym, "ETF", {"total_mkt_cap_yi": 30, "iopv": age}, force_refresh=force)
        assert item["iopv_estimate"] == age and values.call_count == expected


def test_post_close_requires_closed_quote_technicals_and_flow(market, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = at("15:03")
    monkeypatch.setattr(d, "datetime", clock)
    sym = "600001.SH"
    day = "2026-12-17"
    quote = {"price": 12, "as_of": at("14:59").isoformat()}
    technicals = {"latest_trade_date": day}
    flow = {"capital_flow": {"as_of_date": day, "today_main_net_inflow_wan": 0},
            "late_session_30m": {"date": day, "status": "complete"}}
    for method, data in [("_fetch_tencent_orderbook_and_quote", quote), ("_fetch_technicals", technicals),
                         ("_fetch_capital_flow_and_late_session", flow), ("_fetch_news_and_announcements", {}),
                         ("_fetch_fundamentals_or_etf_profile", {})]:
        monkeypatch.setattr(market, method, Mock(return_value=data))
    for prefix in ("cold_news_ann_", "cold_news_STOCK_", "cold_fund_"):
        (market.cache_dir / f"{prefix}{sym}.json").write_text("{}")
    path = market._cache_path(sym)
    assert market.build_dossier(sym)["quote"]["fresh"] is False and not path.exists()
    quote["as_of"] = at("15:00").isoformat()
    for row, field in [(technicals, "latest_trade_date"), (flow["capital_flow"], "as_of_date")]:
        row[field] = "2026-12-16"
        market.build_dossier(sym)
        assert not path.exists()
        row[field] = day
    market.build_dossier(sym)
    assert path.exists()
    quote["price"] = 13
    assert market.build_dossier(sym)["quote"]["price"] == 12
    assert market.build_dossier(sym, force_refresh=True)["quote"]["price"] == 13
    assert market.build_dossier(sym)["quote"]["price"] == 13
    quote["price"] = 14
    os.utime(market.cache_dir / f"cold_news_ann_{sym}.json", (0, 0))
    assert market.build_dossier(sym)["quote"]["price"] == 14


def test_late_session_identity_error_is_visible(monkeypatch):
    monkeypatch.setattr(d, "eastmoney_klines", Mock(side_effect=d.SymbolMismatch("600001.SH")))
    monkeypatch.setattr(d, "minute_bars", Mock(side_effect=AssertionError))
    result = d.late_session("600001.SH", at("15:02"))
    assert result["status"] == "incomplete" and "标的不匹配" in result["error"]
    d.minute_bars.assert_not_called()


def test_dated_ratios_and_profit_cannot_mix_reporting_periods(market, monkeypatch):
    monkeypatch.setattr(d, "_eastmoney_base", Mock(return_value={"所处行业": "测试", "毛利率": 50, "ROE": 4}))
    monkeypatch.setattr(d, "_eastmoney_f10_fundamentals", Mock(return_value={
        "报告期": "2026-06-30", "净利润": 1e8, "ROE": 5, "净利率": 10}))
    sym = "600001.SH"
    result = market._fetch_fundamentals_or_etf_profile(sym, "STOCK", {})
    assert result["roe_pct"] == 5 and result["gross_margin_pct"] is None
    assert not (market.cache_dir / f"cold_fund_{sym}.json").exists()
    monkeypatch.setenv("TUSHARE_TOKEN", "demo")
    monkeypatch.setattr(d, "_tushare_fundamentals", Mock(return_value={
        "报告期": "2026-09-30", "ROE": 6, "净利率": 11, "毛利率": 12, "所处行业": "测试"}))
    result = market._fetch_fundamentals_or_etf_profile(sym, "STOCK", {})
    assert result["roe_pct"] == 6 and result["degraded_fields"]["latest_net_profit_yi"]
    assert not (market.cache_dir / f"cold_fund_{sym}.json").exists()


def test_flow_source_switch_preserves_primary_and_recovers(market, monkeypatch):
    sym = "600001.SH"
    day = "2026-12-17"
    base = {"as_of_date": day, "today_main_net_inflow_wan": -15, "5d_cumulative_main_net_wan": -32}
    main = Mock(side_effect=[dict(base, source="eastmoney"), TimeoutError("private"), dict(base, source="eastmoney")])
    fallback = Mock(return_value=dict(base, source="sina", today_main_net_inflow_wan=3, **{"5d_cumulative_main_net_wan": 5}))
    monkeypatch.setattr(d, "_eastmoney_daily_flow", main)
    monkeypatch.setattr(d, "_sina_daily_flow", fallback)
    monkeypatch.setattr(d, "late_session", Mock(return_value={"date": day, "status": "complete"}))
    fetch = market._fetch_capital_flow_and_late_session
    first = fetch(sym, now=at("15:01"))["capital_flow"]
    assert first["unit"] == "wan_cny" and not first["is_fallback"]
    second = fetch(sym, now=at("15:02"), force_refresh=True)["capital_flow"]
    assert second["source"] == "sina" and second["methodology"] == "r0_net_plus_r1_net"
    assert second["source_changed"] and second["is_fallback"] and not second["cross_source_comparable"]
    assert second["source_errors"] == {"eastmoney": "timeout"}
    assert second["5d_cumulative_main_net_wan"] == 5
    assert fetch(sym, now=at("15:03"))["capital_flow"] == second
    for name, expected in [("sina", 3), ("eastmoney", -15)]:
        saved = json.loads((market.cache_dir / f"flow_{name}_{sym}.json").read_text())
        assert saved["today_main_net_inflow_wan"] == expected and saved["fetched_at"]
    third = fetch(sym, now=at("15:06"))["capital_flow"]
    assert third["source"] == "eastmoney" and third["source_changed"] and not third["is_fallback"]


def test_dossier_and_risk_daily_errors_are_safe(market, monkeypatch):
    from stock_copilot.market import risk
    monkeypatch.setattr(risk, "eastmoney_klines", Mock(side_effect=TimeoutError("credential")))
    monkeypatch.setattr(risk, "_tencent_daily_history", Mock(side_effect=KeyError("credential")))
    sym = "600001.SH"
    result = market._fetch_technicals(sym, now=at("15:05"))
    assert result["source_errors"] == {"eastmoney": "timeout", "tencent": "missing_fields"}
    panel = risk.price_panel([sym], risk.closed_days()[-61:])
    assert panel.attrs["price_sources"][sym]["source_errors"]["tencent"] == "missing_fields"
    assert "credential" not in str(result) + str(panel.attrs)


def test_upgrade_preserves_previous_closing_source(market, monkeypatch):
    day = "2026-12-17"
    previous = {"source": "eastmoney", "as_of_date": day, "today_main_net_inflow_wan": -8}
    late = {"date": day, "status": "complete"}
    path = market.cache_dir / "warm_flow_600001.SH.json"
    path.write_text(json.dumps({"capital_flow": previous, "late_session_30m": late,
                                "_started_ns": d.time.time_ns() - 10**9}))
    monkeypatch.setattr(d, "_eastmoney_daily_flow", Mock(side_effect=ConnectionError))
    monkeypatch.setattr(d, "_sina_daily_flow", Mock(return_value=dict(previous, source="sina", today_main_net_inflow_wan=4)))
    monkeypatch.setattr(d, "late_session", Mock(return_value=late))
    result = market._fetch_capital_flow_and_late_session("600001.SH", now=at("15:05"))
    assert result["capital_flow"]["source_changed"]
    old = json.loads((market.cache_dir / "flow_eastmoney_600001.SH.json").read_text())
    assert old["today_main_net_inflow_wan"] == -8 and old["fetched_at"]


def test_broker_warning_boundaries(monkeypatch):
    from stock_copilot import ledger_db

    clock = Mock(wraps=datetime)
    monkeypatch.setattr(ledger_db, "datetime", clock)
    report = {"status": "complete", "stale": False, "latest_snapshot_date": "2026-12-17"}
    for now, delta, expected in [
        ("15:05", 300, None), ("15:05", 300.1, "BROKER_SYNC_OLD"),
        ("00:01", 61, "BROKER_SYNC_OLD"), ("15:05", -1, "BROKER_SYNC_UNKNOWN"),
    ]:
        clock.now.return_value = at(now)
        stamp = (at(now) - timedelta(seconds=delta)).isoformat()
        result = position_freshness({**report, "last_broker_sync_at": {"sim": stamp}})
        assert result["positions_recent"] == (expected is None)
        assert [warning["code"] for warning in result["broker_warnings"]] == ([expected] if expected else [])
