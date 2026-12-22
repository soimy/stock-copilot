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
from stock_copilot.market import risk
from stock_copilot.market.session import CN_TZ
from stock_copilot.models import TradeItem
from stock_copilot.review import _by_verdict
from test_sync_integrity import sample


@pytest.fixture
def prices(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2025, 12, 18, 14, 59, tzinfo=CN_TZ)
    monkeypatch.setattr(risk, "datetime", clock)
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
