import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from stock_copilot.auth import Credentials, KeyStore, local_workspace
from stock_copilot.cli import build_parser, dispatch
from stock_copilot.ledger_db import LedgerDatabase, SyncRejected
from stock_copilot.market import alerts
from stock_copilot.mcp_server import (
    copilot_execution_memo, copilot_get_alerts, copilot_get_daily_brief, copilot_get_flash,
    copilot_get_trades, memory_upsert_thesis,
)
from stock_copilot.models import TradeItem
from stock_copilot.sync import tzzb_adapter as adapter
from test_sync_integrity import sample


def test_trade_history_multiplicity_ids_and_dates(monkeypatch):
    day = "2026-01-05"
    row = dict(stockCode="600001", stockName="fixture", entryDate="20260105", entryCount="100",
               entryPrice="3", opName="证券买入")
    other = dict(row, entryPrice="4", entryDate="2026-01-06")
    async def call(pages, name, **kw):
        assert name == "queryMoneyHistory" and kw["startDate"] == day and kw["endDate"] == "2026-01-06"
        page = int(kw["page"])
        return {"list": pages[page-1], "maxPage": len(pages), "page": page}
    monkeypatch.setattr(adapter, "_call", call)
    def read(pages):
        return asyncio.run(adapter._trades(pages, "common:a", day, "2026-01-06", {}))
    a, b = read([[row, other], [row]]), read([[other], [row, row]])
    assert {t.trade_id for t in a} == {t.trade_id for t in b}
    assert len({t.trade_id for t in a}) == 3
    assert a[1].trade_date == "2026-01-06"
    with pytest.raises(adapter.BrokerError):
        read([[dict(row, entryDate="2026-01-07")]])
    with pytest.raises(adapter.BrokerError, match="日期格式"):
        read([[dict(row, entryDate="202615")]])


def test_read_only_history_does_not_replace_snapshot(monkeypatch):
    with local_workspace(Credentials()):
        db = LedgerDatabase()
        batch = sample()
        db.save_batch(batch)
        day = batch.snapshot_date
        local = copilot_get_trades(day, day, True)
        assert local["snapshot_dates"] == [day] and local["trades"] == []
        fetch = Mock(return_value={"last_broker_sync_at": {"common:a": None}, "trades": []})
        monkeypatch.setattr(adapter, "_authorized_fetch", fetch)
        with pytest.raises(ValueError):
            copilot_get_trades("2026-01-04", "2025-12-31")
        assert not fetch.called
        assert copilot_get_trades(day, day)["missing_accounts"] == ["common:b"]
        assert db.sync_status()["status"] == "complete"


def test_memo_reconciles_only_new_matching_fill_in_complete_batch():
    with local_workspace(Credentials()):
        db = LedgerDatabase()
        batch = sample(ids="a")
        trade = TradeItem(trade_date=batch.snapshot_date, trade_id="one", symbol="600001.SH",
                          code="600001", name="fixture", direction="BUY", direction_label="买入",
                          shares=10, price=3, amount=30)
        batch.accounts[0].today_trades = [trade]
        db.save_batch(batch)
        note = dict(ref="a1", account_key="common:a", symbol="600001", direction="BUY",
                    state="FILLED", price="3.00", shares=10)
        assert copilot_execution_memo(note)["recorded"] == "a1"
        with pytest.raises(ValueError):
            copilot_execution_memo(note)
        with pytest.raises(ValueError):
            copilot_execution_memo(dict(note, ref="a2", account_key="common:unknown"))
        db.save_batch(batch)
        assert not copilot_get_daily_brief()["positions_recent"]
        with pytest.raises(SyncRejected):
            db.save_batch(sample(ids="a", truncated=True))
        assert db.sync_status()["unmatched_memos"]
        batch.accounts[0].today_trades.append(trade.model_copy(update={"trade_id": "two"}))
        assert not db.save_batch(batch)["unmatched_memos"]
        copilot_execution_memo(dict(note, ref="a3", state="PENDING"))
        assert db.save_batch(batch)["unmatched_memos"]
        assert copilot_execution_memo({"resolve": "a3"})["resolved"] == "a3"
        copilot_execution_memo(dict(note, ref="a4"))
        copilot_execution_memo(dict(note, ref="a5"))
        batch.accounts[0].today_trades.append(trade.model_copy(update={"trade_id": "three"}))
        assert len(db.save_batch(batch)["unmatched_memos"]) == 2
        copilot_execution_memo({"resolve": "a4"})
        assert [m["ref"] for m in db.save_batch(batch)["unmatched_memos"]] == ["a5"]


def test_alert_edges_missing_prices_and_revocation():
    row = {"symbol": "600001.SH", "quote": {"fresh": True, "price": 10, "as_of": "now"},
           "minute": {"fresh": True, "as_of": "minute", "vwap": 9, "volume_5m_vs_prior": 2.1}}
    previous = set()
    card = SimpleNamespace(status="HOLDING", target_price=10, stop_loss_price=None)
    def scan():
        result = {"events": alerts.evaluate(row, card, {})}
        return [e["rule"] for e in alerts.new_events(result, previous)["events"]]
    assert scan() == ["target", "volume_5m"]
    assert not scan()
    row["quote"]["price"] = 8
    assert scan() == ["below_vwap"]
    row["quote"]["fresh"] = False
    assert not scan()
    row["quote"]["fresh"] = True
    card.status = "CLEARED"
    assert not scan()
    with local_workspace(Credentials()):
        memory_upsert_thesis("600001", target_price=10, stop_loss_price=7)
        data = memory_upsert_thesis("600001", clear_target_price=True)["thesis_card"]
        assert data["target_price"] is None and data["stop_loss_price"] == 7


def test_watch_flash_and_local_history_via_http(monkeypatch, capsys, sdk_remote):
    store = KeyStore()
    key = store.issue()["api_key"]
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 17, 16, tzinfo=alerts.CN_TZ)
    monkeypatch.setattr(alerts, "datetime", clock)
    fetch = Mock(return_value=pd.DataFrame([{"标题":"测试", "内容":"板块", "发布日期":"2026-12-17", "发布时间":"10:01"}]))
    monkeypatch.setattr(alerts.ak, "stock_news_global_cls", fetch)
    with local_workspace(Credentials(key)):
        assert copilot_get_alerts() == {"session": "CLOSED", "events":[]}
        assert copilot_get_flash("其他")["count"] == 0
        db = LedgerDatabase()
        db.save_batch(sample())
    monkeypatch.setenv("STOCK_COPILOT_API_KEY", key)
    monkeypatch.setenv("STOCK_COPILOT_SERVER", "http://127.0.0.1:8000/mcp")
    def cli(*args):
        assert dispatch(build_parser().parse_args(args)) == 0
        return json.loads(capsys.readouterr().out)
    assert cli("flash", "板块")["count"] == 1 and fetch.call_count == 1
    assert cli("watch", "--once")["events"] == []
    assert cli("trades", "--start", "2025-01-01", "--end", "2025-01-02", "--local")["source"] == "local"
    monkeypatch.setattr("sys.stdin.read", lambda: json.dumps(dict(ref="local", account_key="common:a",
        symbol="600001", direction="BUY", state="PENDING", price=3, shares=10)))
    assert cli("memo", "--stdin")["recorded"] == "local"
    with local_workspace(Credentials()):
        assert not LedgerDatabase().sync_status()["unmatched_memos"]


def test_live_scan_preserves_edges_and_uses_source_time(monkeypatch):
    monkeypatch.setattr(alerts, "session_at", lambda now: "MORNING")
    svc = Mock()
    row = {"symbol": "600001.SH", "quote": {"fresh": True, "as_of": "10:05:15", "price": 9},
           "levels": {}, "minute": {"fresh": True, "as_of": "10:04:00", "vwap": 10, "change_5m_pct": 2.6}}
    svc.get_intraday_pulse.return_value = dict(status="complete", session="MORNING", instruments=[row],
                                             snapshot_date="2026-12-17", positions_recent=False)
    svc.memory.get_thesis.return_value = None
    previous = set()
    def poll():
        return alerts.new_events(alerts.scan(svc), previous)["events"]
    first = poll()
    assert len(first) == 1 and first[0]["as_of"] == "10:04:00"
    row["quote"]["price"] = 10
    assert poll() == []
    row["minute"]["fresh"] = False
    assert poll() == []
    row["minute"]["fresh"] = True
    row["quote"]["price"] = 11
    assert [e["rule"] for e in poll()] == ["above_vwap"]


def test_daily_levels_retry_after_short_failure(tmp_path, monkeypatch):
    import os
    from stock_copilot.market.pulse import cached
    path = tmp_path / "levels.json"
    fetch = Mock(side_effect=[TimeoutError, {"high": 11, "low": 9}])
    assert "error" in cached(path, 86400, "prior", "2026-12-17", fetch)
    os.utime(path, (0, path.stat().st_mtime - 61))
    assert cached(path, 86400, "prior", "2026-12-17", fetch)["high"] == 11
