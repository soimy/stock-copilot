"""No broker, network, operator credentials or real journal entries."""

import json
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from stock_copilot import mcp_server as api
from stock_copilot.auth import Credentials, KeyStore, local_workspace
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.context_builder import CopilotContextService
from stock_copilot.ledger_db import LedgerDatabase
from stock_copilot.market import dossier, risk
from stock_copilot.market.session import CN_TZ
from stock_copilot.models import TradeItem
from stock_copilot.review import _by_verdict
from test_sync_integrity import sample


@pytest.fixture
def prices(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2025, 12, 18, 14, 59, tzinfo=CN_TZ)
    monkeypatch.setattr(risk, "datetime", clock)
    monkeypatch.setattr(dossier, "datetime", clock)
    days = risk.closed_days()[-100:]
    assert days[-1] == "2025-12-17"
    returns = np.tile([0.01, -0.01, 0.02], 33)
    series = {}
    for key, mult in [("1.600001", 2), ("0.000001", 1), ("1.000300", 1)]:
        close = 100 * np.cumprod(np.r_[1, 1 + mult * returns])
        series[key] = pd.DataFrame({"日期": days, "收盘": close, "最高": close,
                                    "最低": close, "成交额": 100, "涨跌幅": 0})
    def request(url, *, params, headers, timeout):
        market, code = params["secid"].split(".")
        frame = series[params["secid"]]
        if frame is None:
            raise TimeoutError
        response = Mock()
        rows = frame.reindex(columns=risk.EASTMONEY_KLINE_FIELDS.values(), fill_value=0)
        rows["开盘"] = rows["最高"] = rows["最低"] = rows["收盘"]
        rows["成交量"] = 100
        response.json.return_value = {"data": {
            "code": code, "market": int(market), "name": "合成",
            "klines": [",".join(map(str, r)) for r in rows.itertuples(index=False, name=None)],
        }}
        return response

    fetch = Mock(side_effect=request)
    monkeypatch.setattr(risk.requests, "get", fetch)
    return days, series, fetch


def record(svc, day, *, symbol="600001", verdict="BUY_ADD", created=None):
    return svc.memory.record_turn({
        "session_date": day, "created_at": created or day + "T16:00:00+08:00",
        "user_input_summary": "合成", "discussion_and_rationale": "测试",
        "decisions": [{"symbol": symbol, "verdict": verdict, "trigger_condition": "示例条件"}],
    })


def batch_at(day, assets=100, pnl=None):
    batch = sample("a")
    account = batch.accounts[0]
    batch.snapshot_date = account.snapshot_date = day
    batch.queried_at = account.queried_at = account.last_broker_sync_at = day + "T16:00:00+08:00"
    account.total_asset = Decimal(assets)
    account.cash_balance = Decimal(assets - 100)
    account.daily_pnl = None if pnl is None else Decimal(pnl)
    return batch


def test_dossier_uses_complete_aligned_sessions(prices):
    days, series, fetch = prices
    with local_workspace(Credentials()):
        market = CopilotContextService().market
        raw = market._fetch_technicals("600001.SH")
        assert raw["alpha_vs_csi300_20d_pct"] is not None
        r = raw["risk"]
        assert r["as_of"] == days[-1] and r["60d"]["beta"] == 2
        assert r["20d"]["max_drawdown_pct"] == 2
        assert 0 <= r["volatility_20d_percentile_vs_prior_60"] <= 100
        assert all(c.kwargs["timeout"] == 4 and c.kwargs["params"]["fqt"] == 1 for c in fetch.call_args_list)
        assert fetch.call_count == 2
        equity = series["1.600001"]
        benchmark = series["1.000300"].drop(index=96)
        result = risk.instrument_risk("600001.SH", equity, benchmark, days[-81:])
        assert result["20d"]["beta"] is result["20d"]["capm_alpha_rf0_pct"] is None
        assert result["20d"]["daily_volatility_pct"] > 0
        for bad in (equity.iloc[::-1], pd.concat([equity, equity.tail(1)]), equity.iloc[:-1]):
            assert "error" in risk.instrument_risk("600001.SH", bad, benchmark, days[-81:])["20d"]


def test_risk_locks_cutoff_before_fetch_and_refreshes_benchmark_after_close(prices):
    days, series, fetch = prices
    today = "2025-12-18"
    for frame in series.values():
        frame.loc[100] = [today, 10, 10, 10, 100, 0]
    request = fetch.side_effect

    def during_close(*args, **kwargs):
        risk.datetime.now.return_value = datetime(2025, 12, 18, 15, 0, tzinfo=CN_TZ)
        return request(*args, **kwargs)

    fetch.side_effect = during_close
    with local_workspace(Credentials()):
        market = CopilotContextService().market
        before = market._fetch_technicals("600001.SH")["risk"]
        after = market._fetch_technicals("600001.SH")["risk"]
        assert before["as_of"] == days[-1] and before["20d"]["max_drawdown_pct"] == 2
        assert after["as_of"] == today and after["20d"]["max_drawdown_pct"] > 90
        assert fetch.call_count == 4 and after["20d"]["beta"] is not None


def test_bad_benchmark_preserves_dossier(prices):
    _, series, _ = prices
    with local_workspace(Credentials()):
        market = CopilotContextService().market
        index = series["1.000300"]
        zero = index.copy()
        zero.loc[79, "收盘"] = 0
        for invalid in (zero, index.drop(columns="收盘"), index.drop(index=85)):
            market._csi300_cache = (risk.closed_days()[-1], invalid)
            raw = market._fetch_technicals("600001.SH")
            assert raw["alpha_vs_csi300_20d_pct"] is None
            assert raw["risk"]["20d"]["beta"] is None
            assert raw["risk"]["20d"]["max_drawdown_pct"] == 2


def test_panel_wrong_security_and_timeout(prices, monkeypatch):
    days, _, fetch = prices
    bad = Mock()
    bad.json.return_value = {"data": {"code": "000001", "market": 0, "name": "错配", "klines": []}}
    fetch.side_effect = None
    fetch.return_value = bad
    with pytest.raises(ValueError, match="标的不匹配"):
        risk.daily_history("000001.SH", days[0])
    monkeypatch.setattr(risk, "wait", lambda tasks, timeout: (set(), tasks))
    assert risk.price_panel(["600001.SH"], days).isna().all().all()


def test_portfolio_keeps_cash_and_all_brokers(prices):
    days, series, _ = prices
    with local_workspace(Credentials()):
        db = LedgerDatabase()
        batch = sample("abc")
        for acc in batch.accounts:
            acc.total_asset = Decimal(200)
            acc.cash_balance = Decimal(100)
        batch.accounts[2].positions[0].symbol = "000001.SZ"
        batch.accounts[2].positions[0].code = "000001"
        db.save_batch(batch)
        result = api.copilot_get_portfolio_risk()
        assert result["as_of"] == days[-1]
        assert result["weights_pct"] == {"600001.SH": 33.333333, "000001.SZ": 16.666667}
        metrics = result["risk"]
        assert metrics["beta"] == pytest.approx(5 / 6, abs=1e-6)
        assert metrics["risk_contribution_pct"] == {"600001.SH": 80, "000001.SZ": 20}
        assert metrics["correlations"]["000001.SZ"]["600001.SH"] == 1
        series["1.000300"] = None
        assert api.copilot_get_portfolio_risk()["risk"]["beta"] is None
        series["0.000001"].loc[75, "收盘"] = 0
        result = api.copilot_get_portfolio_risk()
        assert result["missing_closes"]["000001.SZ"] == 1 and "risk" not in result
        db.record_failure("合成故障")
        failed = api.copilot_get_portfolio_risk()
        assert failed["stale"] and failed["error"] and "risk" not in failed


def test_unavailable_and_constant(prices, monkeypatch):
    _, series, fetch = prices
    with local_workspace(Credentials()):
        db = LedgerDatabase()
        assert api.copilot_get_portfolio_risk()["status"] == "no_snapshot"
        db.save_batch(sample(empty=True))
        assert api.copilot_get_portfolio_risk()["reason"] == "空仓"
        assert not fetch.called
        db.save_batch(sample())
        series["1.600001"]["收盘"] = 100
        series["1.000300"]["收盘"] = 100
        r = api.copilot_get_portfolio_risk()["risk"]
        assert r["beta"] is r["risk_contribution_pct"] is None
        assert r["correlations"]["600001.SH"]["600001.SH"] is None
        json.dumps(r, allow_nan=False)
        monkeypatch.setattr(risk, "trading_days", lambda: ())
        assert "error" in api.copilot_get_portfolio_risk()
        assert "error" in api.copilot_get_decision_review()


def test_forward_sessions_no_backdating_or_lookahead(prices):
    days, series, fetch = prices
    with local_workspace(Credentials()):
        svc = CopilotContextService()
        record(svc, days[-90], created=days[-70] + "T17:30:00+00:00")
        record(svc, days[-1])
        record(svc, days[-50], symbol="000001")
        record(svc, days[-80], created="bad")
        out = api.copilot_get_decision_review("600001")
        assert len(out["decisions"]) == 3
        assert len(out["by_verdict"]) == 3
        assert {row.get("status") for row in out["decisions"]} == {"pending", "invalid_date", None}
        action = next(r for r in out["decisions"] if "outcomes" in r)
        result = action["outcomes"]["5d"]
        assert result["start"] == days[-68] and result["end"] == days[-63]
        x = series["1.600001"]["收盘"].to_numpy()
        assert result["return_pct"] == pytest.approx(100 * (x[-63] / x[-68] - 1), abs=1e-6)
        assert result["excess_pct"] == pytest.approx(result["return_pct"] - result["benchmark_pct"], abs=2e-6)
        assert action["conditional"] and not action["same_direction_trades"]["snapshot_dates"]
        assert fetch.call_count == 2 and all(c.kwargs["params"]["fqt"] == 2 for c in fetch.call_args_list)
        series["1.600001"] = series["1.600001"].drop(index=34)
        missing = api.copilot_get_decision_review("600001")
        assert not missing["by_verdict"]
        assert next(r for r in missing["decisions"] if "outcomes" in r)["outcomes"]["5d"]["status"] == "missing_prices"


def test_local_trade_evidence_and_incomplete_horizons(prices):
    days, _, _ = prices
    with local_workspace(Credentials()):
        svc = CopilotContextService()
        record(svc, days[-15], verdict="STOP_LOSS")
        batch = batch_at(days[-13])
        batch.accounts[0].today_trades = [
            TradeItem(trade_date=batch.snapshot_date, trade_id=side, symbol="600001.SH",
                      code="600001", direction=side, shares=3, price=4, amount=12)
            for side in ("BUY", "SELL")
        ]
        svc.db.save_batch(batch)
        out = api.copilot_get_decision_review()
        action = out["decisions"][0]
        assert action["outcomes"]["20d"]["status"] == "pending"
        assert len(out["by_verdict"]) == 1
        trades = action["same_direction_trades"]
        assert trades["direction"] == "SELL" and trades["observed_rows"] == 1
        assert trades["shares"] == 3 and trades["snapshot_dates"] == [days[-13]]
        assert trades["after_first_close_5d"]["start"] == days[-13]
        assert len(svc.memory.query_journal()) == 1


def test_sign_test_ignores_ties_and_overlapping_windows():
    rows = [{"verdict": "HOLD", "outcomes": {"5d": {
        "start": i, "end": i + 5, "return_pct": 1, "excess_pct": diff, "status": "complete",
    }}} for i, diff in [(1, 1), (2, -1), (6, 1), (11, 0), (16, 1)]]
    # Use ISO-like order as in the journal.
    for row in rows:
        for k in ("start", "end"):
            row["outcomes"]["5d"][k] = f"{row['outcomes']['5d'][k]:02}"
    summary, other = _by_verdict(rows + [dict(rows[0], verdict="WATCH")])
    assert summary["count"] == 5 and summary["nonoverlap_nonzero"] == 3
    assert summary["sign_test_p"] == 0.25 and summary["bonferroni_p"] == 0.5
    assert other["sign_test_p"] == 1


def test_nav_excludes_deposit_and_stops_at_gaps(prices):
    days, _, fetch = prices
    with local_workspace(Credentials()):
        db = LedgerDatabase()
        db.save_batch(batch_at(days[-5], 100))
        db.save_batch(batch_at(days[-3], 100))
        db.save_batch(batch_at(days[-2], 210, 10))
        db.save_batch(batch_at(days[-1], 189, -21))
        perf = api.copilot_get_decision_review()["account_performance"]
        assert perf["sessions"] == 2 and perf["return_pct"] == -1
        assert perf["max_drawdown_pct"] == 10 and perf["nav"][days[-2]] == 1.1
        bad = batch_at(days[-1], 189, -21)
        for stamp in ("T14:59:00", "T23:59:00"):
            bad.accounts[0].last_broker_sync_at = days[-1] + stamp
            db.save_batch(bad)
            assert "reason" in api.copilot_get_decision_review()["account_performance"]
        db.record_failure("故障")
        ledger = api.copilot_get_decision_review()["ledger"]
        assert ledger["stale"] and ledger["last_error"] == "故障"
        assert not fetch.called


def test_cli_http_parity_and_workspace_isolation(prices, sdk_remote, monkeypatch, capsys):
    days, _, _ = prices
    key = KeyStore().issue()["api_key"]
    with local_workspace(Credentials(key)):
        svc = CopilotContextService()
        svc.db.save_batch(sample())
        record(svc, days[-10])
        expected = [api.copilot_get_portfolio_risk(), api.copilot_get_decision_review("600001", 2)]
        for limit in (0, 201):
            with pytest.raises(ValueError):
                api.copilot_get_decision_review(limit=limit)
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    for server in (None, "http://127.0.0.1:8000/mcp"):
        if server:
            monkeypatch.setenv("STOCK_COPILOT_SERVER", server)
        for args, data in zip([["risk"], ["review", "--symbol", "600001", "--limit", "2"]], expected):
            assert dispatch(build_parser().parse_args(args)) == 0
            assert json.loads(capsys.readouterr().out) == data
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", KeyStore().issue()["api_key"])
    assert dispatch(build_parser().parse_args(["review"])) == 0
    assert not json.loads(capsys.readouterr().out)["decisions"]
    assert dispatch(build_parser().parse_args(["risk"])) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "no_snapshot"


def test_daily_history_falls_back_to_tencent_and_validates_identity(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2025, 12, 18, 16, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(risk, "datetime", clock)
    monkeypatch.setattr(dossier, "datetime", clock)
    days = risk.closed_days()[-100:]
    returns = np.tile([0.01, -0.01, 0.02], 33)
    closes = 100 * np.cumprod(np.r_[1, 1 + returns])
    stock_closes = 100 * np.cumprod(np.r_[1, 1 + 2 * returns])

    def tx_rows(prices):
        return [[d, f"{p:.2f}", f"{p:.2f}", f"{p * 1.01:.2f}", f"{p * 0.99:.2f}", "1000", {}, "0.50", "12345.67"]
                for d, p in zip(days, prices)]

    def fake_get(url, *, params=None, headers=None, timeout=None):
        if "eastmoney" in url:
            raise risk.requests.ConnectionError("upstream EOF")
        tx, _, _, _, _, adj = params["param"].split(",")
        if tx == "sh600001":
            key = f"{adj}day" if adj else "day"
            payload = {"data": {tx: {key: tx_rows(stock_closes), "qt": {tx: ["1", "测试股", "600001"]}}}}
        elif tx == "sh000300":
            payload = {"data": {tx: {"day": tx_rows(closes), "qt": {tx: ["1", "沪深300", "000300"]}}}}
        elif tx == "sz000001":
            payload = {"data": {tx: {"day": tx_rows(closes), "qt": {tx: ["1", "错配", "000001"]}}}}
        else:
            raise AssertionError(tx)
        resp = Mock()
        resp.json.return_value = payload
        return resp

    monkeypatch.setattr(risk.requests, "get", fake_get)
    with local_workspace(Credentials()):
        market = CopilotContextService().market
        tech = market._fetch_technicals("600001.SH")
        assert tech["name"] == "测试股"
        assert tech["latest_trade_date"] == days[-1]
        assert tech["moving_averages"]["ma20"] is not None
        assert tech["momentum_and_volatility"]["rsi14"] is not None
        assert tech["recent_5_daily_bars"][-1]["amount_yi"] == round(12345.67 * 1e4 / 1e8, 3)
        assert tech["recent_5_daily_bars"][-1]["turnover_pct"] == 0.5
        assert tech["recent_5_daily_bars"][-1]["change_pct"] == pytest.approx(4.0, abs=0.05)
        assert tech["alpha_vs_csi300_20d_pct"] is not None
        assert tech["risk"]["60d"]["beta"] == pytest.approx(2.0, abs=1e-3)
    with pytest.raises(ValueError, match="标的不匹配"):
        risk.daily_history("000001.SZ", days[0])


def test_tencent_fallback_pages_older_history(monkeypatch):
    monkeypatch.setattr(risk, "_TENCENT_PAGE_SIZE", 2)
    older = [
        ["2025-01-02", "10", "10", "10", "10", "100", {}, "0.1", "100"],
        ["2025-01-03", "10", "11", "11", "10", "100", {}, "0.2", "110"],
    ]
    newer = [
        ["2025-01-06", "11", "12.1", "12.1", "11", "100", {}, "0.3", "121"],
        ["2025-01-07", "12.1", "12.1", "12.1", "12.1", "100", {}, "0.4", "121"],
    ]

    def fake_get(url, *, params=None, headers=None, timeout=None):
        if "eastmoney" in url:
            raise risk.requests.HTTPError("502")
        end_date = params["param"].split(",")[3]
        page = older if end_date == "2025-01-05" else newer
        resp = Mock()
        resp.json.return_value = {"data": {"sh600001": {"qfqday": page, "qt": {"sh600001": ["1", "测试", "600001"]}}}}
        return resp

    monkeypatch.setattr(risk.requests, "get", fake_get)
    df = risk.daily_history("600001.SH", "2025-01-03")
    assert df["日期"].tolist() == ["2025-01-03", "2025-01-06", "2025-01-07"]
    assert df["涨跌幅"].tolist() == [10.0, 10.0, 0.0]
    assert df["成交额"].tolist() == [1100000.0, 1210000.0, 1210000.0]


def test_tushare_priority_fallback_breaker_and_closed_daily_cache(tmp_path, monkeypatch):
    from stock_copilot.market import sources

    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2025, 12, 18, 16, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(risk, "datetime", clock)
    (tmp_path / ".env").write_text("TUSHARE_TOKEN=fake-ts-token\n", encoding="utf-8")

    ts_calls = []

    def fake_post(url, *, json=None, timeout=None):
        ts_calls.append(json["api_name"])
        resp = Mock()
        if json["api_name"] == "daily":
            resp.json.return_value = {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "trade_date", "open", "high", "low", "close", "pre_close", "change", "pct_chg", "vol", "amount"],
                    "items": [
                        ["600001.SH", "20251218", 20.0, 21.0, 19.5, 20.5, 20.0, 0.5, 2.5, 1000.0, 2000.0],
                        ["600001.SH", "20251217", 40.0, 40.0, 40.0, 40.0, 40.0, 0.0, 0.0, 500.0, 1000.0],
                    ],
                },
            }
        elif json["api_name"] == "adj_factor":
            resp.json.return_value = {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "trade_date", "adj_factor"],
                    "items": [
                        ["600001.SH", "20251218", 2.0],
                        ["600001.SH", "20251217", 1.0],
                    ],
                },
            }
        else:
            resp.json.return_value = {"code": 40101, "msg": "invalid token"}
        return resp

    em_calls = []
    tx_calls = []

    def fake_get(url, *, params=None, headers=None, timeout=None):
        if "eastmoney" in url:
            em_calls.append(url)
            raise risk.requests.ConnectionError("EOF")
        tx_calls.append(params["param"])
        resp = Mock()
        resp.json.return_value = {
            "data": {
                "sh510300": {
                    "qfqday": [["2025-12-17", "4.0", "4.0", "4.0", "4.0", "100", {}, "1.0", "40"],
                               ["2025-12-18", "4.0", "4.1", "4.1", "4.0", "100", {}, "1.0", "41"]],
                    "qt": {"sh510300": ["1", "300ETF", "510300"]},
                }
            }
        }
        return resp

    monkeypatch.setattr(sources.requests, "post", fake_post)
    monkeypatch.setattr(risk.requests, "get", fake_get)

    with local_workspace(Credentials()):
        # 1. TUSHARE_TOKEN hot-reloaded from .env and prioritized with qfq adjustment (40 * 1/2 = 20.0)
        df1 = risk.daily_history("600001.SH", "2025-12-17", adjustment=1)
        assert df1["收盘"].tolist() == [20.0, 20.5]
        assert df1["成交额"].tolist() == [1000000.0, 2000000.0]
        assert ts_calls == ["daily", "adj_factor"] and not em_calls and not tx_calls

        # 2. Finalized CLOSED daily cache hits on repeat call without upstream requests
        df2 = risk.daily_history("600001.SH", "2025-12-17", adjustment=1)
        assert df2["收盘"].tolist() == [20.0, 20.5]
        assert len(ts_calls) == 2

        # 3. Invalid token (40101) trips tushare breaker and falls back to EastMoney -> Tencent;
        #    two EastMoney failures trip eastmoney_push2his breaker so 3rd call skips EastMoney.
        df_etf = risk.daily_history("510300.SH", "2025-12-17", adjustment=1, use_cache=False)
        assert df_etf["收盘"].tolist() == [4.0, 4.1]
        assert sources.is_cooling("tushare")
        assert len(em_calls) == 1 and len(tx_calls) == 1

        risk.daily_history("510300.SH", "2025-12-17", adjustment=1, use_cache=False)
        assert len(em_calls) == 2 and sources.is_cooling("eastmoney_push2his")

        risk.daily_history("510300.SH", "2025-12-17", adjustment=1, use_cache=False)
        assert len(em_calls) == 2 and len(tx_calls) == 3


def test_stale_close_falls_back_and_refresh_replaces_cache(prices, monkeypatch, tmp_path):
    days, series, _ = prices
    today = "2025-12-18"
    now = datetime(2025, 12, 18, 15, 3, tzinfo=CN_TZ)
    monkeypatch.setattr(risk, "_tencent_daily_history", Mock(side_effect=TimeoutError))
    cache = tmp_path / "market_cache"
    sym = "600001.SH"
    fetch = Mock(side_effect=lambda *a, **kw: old)
    old = series["1.600001"].reindex(columns=risk._KLINE_COLUMNS, fill_value=1)
    old["开盘"] = old["收盘"]
    monkeypatch.setattr(risk, "_tushare_daily_history", fetch)
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    assert risk.daily_history(sym, days[0], now=now, cache_dir=cache).iloc[-1]["日期"] == days[-1]
    path = cache / "daily" / f"{sym}_adj1.json"
    assert not path.exists()
    series["1.600001"].loc[100] = [today, 11, 11, 11, 100, 0]
    assert float(risk.daily_history(sym, days[0], now=now, cache_dir=cache).iloc[-1]["收盘"]) == 11
    series["1.600001"].loc[100, "收盘"] = 12
    risk.daily_history(sym, days[-1], now=now, cache_dir=cache, use_cache=False)
    assert float(risk.daily_history(sym, days[0], now=now, cache_dir=cache).iloc[-1]["收盘"]) == 12
    assert fetch.call_count == 3
    saved = json.loads(path.read_text())
    assert saved["as_of"] == today and saved["start"] == days[0]
    saved["rows"].pop()
    path.write_text(json.dumps(saved))
    assert risk.daily_history(sym, days[0], now=now, cache_dir=cache).iloc[-1]["日期"] == today
    assert fetch.call_count == 4


@pytest.mark.parametrize("factor", [None, 0, -1, "nan", "inf", "duplicate", "mismatch"])
def test_factor_validation_and_wrong_symbol_never_falls_back(monkeypatch, factor):
    sym = "510300.SH"
    price = dict(ts_code=sym, trade_date="20251218", open=10, high=11, low=9, close=10)
    item = dict(ts_code=sym, trade_date="20251218", adj_factor=factor)
    factors = [item]
    if factor == "duplicate":
        factors = [dict(item, adj_factor=1), dict(item, adj_factor=2)]
    if factor == "mismatch":
        factors = [dict(item, ts_code="510310.SH", adj_factor=1)]
    query = Mock(side_effect=[[price], factors])
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture")
    monkeypatch.setattr(risk, "tushare_query", query)
    free = Mock(side_effect=AssertionError("unexpected fallback"))
    monkeypatch.setattr(risk, "eastmoney_klines", free)
    if factor == "mismatch":
        with pytest.raises(risk.SymbolMismatch):
            risk.daily_history(sym, "20251218", use_cache=False)
        assert not free.called
    else:
        with pytest.raises((ValueError, TypeError)):
            risk._tushare_daily_history(sym, "20251218")
    assert [c.args[0] for c in query.call_args_list] == ["fund_daily", "fund_adj"]


def test_tencent_adjustment_and_ex_rights(monkeypatch):
    rows = [["2025-12-17", 10, 10, 10, 10, 100, {}],
            ["2025-12-18", 5, 5.1, 5.1, 5, 100, {"cqr": "2025-12-18"}]]
    data = {"day": rows, "qt": {"sh600001": ["1", "测试", "600001"]}}
    monkeypatch.setattr(risk.requests, "get", Mock(return_value=Mock(
        json=Mock(return_value={"data": {"sh600001": data}}))))
    for adjustment in (1, 2):
        with pytest.raises(ValueError, match="复权"):
            risk._tencent_daily_history("600001.SH", "20251217", adjustment=adjustment)
    raw = risk._tencent_daily_history("600001.SH", "20251217", adjustment=0)
    assert pd.isna(raw.iloc[-1]["涨跌幅"])
    rows[1][0] = "2025-02-30"
    with pytest.raises(ValueError):
        risk._tencent_daily_history("600001.SH", "20250101", adjustment=0)


def test_concurrent_daily_writes_keep_newer_longer_response(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()
    now = datetime(2025, 12, 18, 16, tzinfo=CN_TZ)

    def fetch(symbol, start, **kwargs):
        if start == "20251218":
            started.set()
            assert release.wait(3)
            dates, price = ["2025-12-18"], 10
        else:
            dates, price = ["2025-12-17", "2025-12-18"], 11
        return pd.DataFrame([{**dict.fromkeys(risk._KLINE_COLUMNS, price), "日期": day} for day in dates])

    monkeypatch.setattr(risk, "eastmoney_klines", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(risk.daily_history, "600001.SH", "20251218", now=now, cache_dir=tmp_path)
        assert started.wait(3)
        risk.daily_history("600001.SH", "20251217", now=now, cache_dir=tmp_path)
        release.set()
        old.result()
    saved = json.loads((tmp_path / "daily/600001.SH_adj1.json").read_text())
    assert len(saved["rows"]) == 2 and saved["rows"][-1]["收盘"] == 11


def test_tencent_pagination_overlap_and_long_review(monkeypatch):
    monkeypatch.setattr(risk, "_TENCENT_PAGE_SIZE", 2)
    rows = [[f"2025-01-{i:02d}", 1, 1, 1, 1, 1] for i in range(1, 10)]
    fetch = Mock(side_effect=[("合成", rows[i:i+2], "qfq") for i in range(7, -1, -1)])
    monkeypatch.setattr(risk, "tencent_page", fetch)
    frame = risk._tencent_daily_history("600001.SH", rows[0][0])
    assert frame["日期"].tolist() == [r[0] for r in rows] and fetch.call_count == 8


def test_concurrent_http_market_subcaches_are_private(prices, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from starlette.testclient import TestClient
    from stock_copilot.http_server import create_http_app
    from test_isolation import rpc

    _, series, _ = prices
    day = "2025-12-18"
    for frame in series.values():
        frame.loc[100] = [day, 10, 10, 10, 100, 0]
    risk.datetime.now.return_value = datetime(2025, 12, 18, 16, tzinfo=CN_TZ)
    monkeypatch.setattr(dossier.MarketDossierService, "batch_quotes", staticmethod(
        lambda symbols: {s: {"price": 10, "as_of": day + "T15:00:00+08:00"} for s in symbols}))
    monkeypatch.setattr(dossier, "_eastmoney_daily_flow", lambda s: {"as_of_date": day, "today_main_net_inflow_wan": 1})
    monkeypatch.setattr(dossier, "late_session", lambda s, now: {"date": day, "status": "complete"})
    monkeypatch.setattr(dossier, "_stock_fundamentals", lambda s: (
        {"所处行业": "测试", "ROE": 8, "净利润": 1e8, "毛利率": 20, "净利率": 5}, "eastmoney_f10"))
    monkeypatch.setattr(dossier.ak, "stock_news_em", lambda symbol: pd.DataFrame([{"新闻标题": symbol}]))
    get = risk.requests.get
    def request(url, **kwargs):
        if "np-anotice" in url:
            return Mock(json=Mock(return_value={"data": {"list": []}}))
        return get(url, **kwargs)
    monkeypatch.setattr(risk.requests, "get", request)
    store = KeyStore()
    users = [store.issue(), store.issue()]
    symbols = ["600001.SH", "000001.SZ"]
    with TestClient(create_http_app(), base_url="http://127.0.0.1:8000") as client:
        def fetch(user, symbol):
            reply = rpc(client, {"X-API-Key": user["api_key"]}, "copilot_get_stock_dossiers", symbols=symbol)
            packet = reply.json()["result"]["structuredContent"]["dossiers"][0]["market_4d_dossier"]
            assert packet["1_price_and_technicals"]["latest_trade_date"] == day
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(fetch, users, symbols))
    for user, sym, other in zip(users, symbols, reversed(symbols)):
        path = store.authenticate(user["api_key"]).root / "market_cache"
        for prefix in ("daily/", "warm_flow_", "cold_fund_", "cold_news_STOCK_", "cold_news_ann_"):
            target = path / (prefix + sym + ("_adj1.json" if prefix == "daily/" else ".json"))
            assert json.loads(target.read_text())["_started_ns"] > 0
        assert not list(path.rglob(f"*{other}*"))


@pytest.mark.parametrize("symbol,adjustment,expected,apis", [
    ("158001.SZ", 1, [5, 6], ["fund_daily", "fund_adj"]),
    ("530060.SH", 2, [20, 24], ["fund_daily", "fund_adj"]),
    ("000300.SH", 2, [10, 6], ["index_daily"]),
    ("600001.SH", 0, [10, 6], ["daily"]),
])
def test_tushare_adjustment_uses_price_date_and_units(monkeypatch, symbol, adjustment, expected, apis):
    prices = [dict(ts_code=symbol, trade_date=day, open=n, close=n, high=n, low=n, amount=1.25,
                   vol=100, change=1, pct_chg=20, pre_close=n-1)
              for day, n in [("20251218", 6), ("20251217", 10)]]
    factors = [dict(ts_code=symbol, trade_date=day, adj_factor=f)
               for day, f in [("20251217", 2), ("20251218", 4)]]
    query = Mock(side_effect=[prices, factors])
    monkeypatch.setattr(risk, "tushare_query", query)
    df = risk._tushare_daily_history(symbol, "20251217", adjustment=adjustment, end_date="20251218")
    assert [call.args[0] for call in query.call_args_list] == apis
    assert df["收盘"].tolist() == expected and df.iloc[-1]["涨跌幅"] == 20
    assert df.iloc[-1]["成交额"] == 1250 and df.iloc[-1]["成交量"] == 100


def test_symbol_mismatch_reaches_all_daily_callers(prices, monkeypatch):
    days, _, _ = prices
    def wrong_index(symbol, *args, **kwargs):
        if symbol == risk.BENCHMARK:
            raise risk.SymbolMismatch(symbol)
        return pd.DataFrame([{**dict.fromkeys(risk._KLINE_COLUMNS, 10), "日期": day} for day in days])
    monkeypatch.setattr(risk, "eastmoney_klines", wrong_index)
    with local_workspace(Credentials()):
        service = CopilotContextService()
        service.db.save_batch(batch_at(days[-1]))
        record(service, days[-5])
        for result in (service.market._fetch_technicals("600001.SH"), api.copilot_get_portfolio_risk(),
                       api.copilot_get_decision_review()):
            assert "标的不匹配" in result["error"] and risk.BENCHMARK in result["error"]


@pytest.mark.parametrize("symbol", ["515790.SH", "560860.SH", "159775.SZ", "159326.SZ"])
def test_verified_etf_raw_qfq_and_watch_levels(symbol, tmp_path, monkeypatch):
    from stock_copilot.market import pulse, sources
    now = datetime(2026, 12, 28, 16, tzinfo=CN_TZ)
    days = risk.closed_days(now)[-81:]
    code, market = symbol.split(".")
    ticker = market.lower() + code
    rows = [[day, 1, 1, 1.012, .981, 100, {}, 1, 100] for day in days]
    data = {"qt": {ticker: ["1" if market == "SH" else "51", "模拟ETF", code]}, "day": rows}
    html = (f"<title>模拟ETF({code})基金分红送配</title>"
            "<table><thead><tr><th>除息日</th></tr></thead><tbody><tr><td>暂无分红信息!</td></tr></tbody></table>"
            "<table><thead><tr><th>拆分折算日</th></tr></thead><tbody><tr><td>暂无拆分信息!</td></tr></tbody></table>")
    info = Mock(content=html.encode())
    def request(url, **kwargs):
        if url == risk.TENCENT_KLINE_URL:
            return Mock(json=Mock(return_value={"data": {ticker: data}}))
        assert url == f"https://fundf10.eastmoney.com/fhsp_{code}.html"
        return info
    sources.trip("eastmoney_push2his")
    monkeypatch.setattr(risk.requests, "get", Mock(side_effect=request))
    for _ in range(2):
        frame = risk.daily_history(symbol, days[-61], now=now, cache_dir=tmp_path)
        assert frame["日期"].tolist() == days[-61:]
        assert frame.attrs["source"] == "tencent" and frame.attrs["adjustment_basis"] == "raw_no_actions"
    assert risk.requests.get.call_count == 2
    levels = pulse.prior_levels(symbol, days[-1])
    assert levels["high"] == 1.012 and levels["low"] == .981
    assert levels["adjustment_basis"] == "raw_no_actions"
    with pytest.raises(ValueError, match="复权"):
        risk._tencent_daily_history(symbol, days[0], adjustment=2)
    for bad in (html.replace("暂无拆分信息!", "1:3"), html.replace("暂无分红信息!", "每份分红"),
                html.replace("除息日", "未知"), html.replace(code, "000000"), html + "<table><th>除息日</th></table>"):
        info.content = bad.encode()
        with pytest.raises(ValueError):
            risk._tencent_daily_history(symbol, days[0])
    info.content = html.encode()
    rows[-1][6] = {"cqr": days[-1]}
    with pytest.raises(ValueError):
        risk._tencent_daily_history(symbol, days[0])


def test_complete_snapshot_with_old_broker_sync_warns_without_changing_weights(prices, monkeypatch):
    with local_workspace(Credentials()):
        svc = CopilotContextService()
        batch = sample("ab")
        batch.accounts[0].last_broker_sync_at = sample("a", days_ago=5).queried_at
        batch.accounts[1].last_broker_sync_at = None
        svc.db.save_batch(batch)
        monkeypatch.setattr(svc.market, "build_dossier", Mock(return_value={}))
        brief = svc.get_portfolio_context()
        dossier_result = svc.get_stock_dossiers(["600001"])
        risk_result = api.copilot_get_portfolio_risk()
        for result in (brief, dossier_result, risk_result):
            assert result["status"] == "complete" and not result["stale"]
            assert not result["positions_recent"] and not result["sellable_verified"]
            assert {w["account_key"]: w["code"] for w in result["broker_warnings"]} == {
                "common:a": "BROKER_SYNC_OLD", "common:b": "BROKER_SYNC_UNKNOWN"}
        assert risk_result["model"] == "fixed_snapshot_weights"
        assert risk_result["snapshot_date"] == batch.snapshot_date
        assert risk_result["weights_pct"] == {"600001.SH": 100.0} and risk_result["risk"]
