import json
from unittest.mock import Mock

import pytest

from stock_copilot.auth import Credentials, local_workspace
from stock_copilot.market import dossier
from stock_copilot.openclaw import market


@pytest.fixture
def public(tmp_path, monkeypatch):
    home = tmp_path / "public"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(dossier, "workspace", Mock(side_effect=AssertionError))
    monkeypatch.setattr(dossier, "FinancialWebSearchService", Mock(side_effect=AssertionError))
    return home / "market_cache"


def ask(operation, **params):
    return json.loads(market.reply(json.dumps(dict(operation=operation, **params)).encode()))


def test_public_pulse_and_local_news_filter(public, monkeypatch):
    pulse = Mock(return_value={"instruments": [{"quote": {"fresh": False}}]})
    monkeypatch.setattr(market, "intraday_pulse", pulse)
    assert not ask("pulse", symbols=["600001", "SZ159001", "600001.SH"])["instruments"][0]["quote"]["fresh"]
    pulse.assert_called_once_with(public, ["600001.SH", "159001.SZ"], include_market_breadth=True)
    ask("pulse")
    assert pulse.call_args.args[1] == []
    ask("pulse", symbols=["000001.SH", "000001"])
    assert pulse.call_args.args[1] == ["000001.SH", "000001.SZ"]
    news = Mock(return_value={"items": [{"text": "快讯" * 400}] * 10})
    monkeypatch.setattr(market, "flash", news)
    result = ask("flash", keywords="新能源")
    news.assert_called_once_with(public, "新能源")
    assert result["count"] == 8 and result["total_matches"] == 10
    assert len(result["items"]) == 8 and len(result["items"][0]["text"]) == 360


def test_public_dossier_never_uses_private_workspace(public, monkeypatch):
    svc = market.MarketDossierService
    for method, value in {
        "_fetch_technicals": {"error": "sensitive upstream details"},
        "_fetch_tencent_orderbook_and_quote": {"name": "模拟ETF", "price": 1.25},
        "_fetch_capital_flow_and_late_session": {"late_session_30m": {"status": "complete"}},
        "_fetch_news_and_announcements": {"official_announcements": [], "recent_media_news": [],
                                           "note": "private search instructions"},
        "_fetch_fundamentals_or_etf_profile": {"profile_type": "ETF"},
    }.items():
        monkeypatch.setattr(svc, method, Mock(return_value=value))
    with local_workspace(Credentials()):
        result = ask("dossier", symbols=["510001"])
    assert result["symbol"] == "510001.SH" and result["quote"]["price"] == 1.25
    assert result["fundamentals"]["profile_type"] == "ETF"
    assert "sensitive" not in str(result) and "private" not in str(result)
    svc._fetch_technicals.assert_called_once_with("510001.SH")
    assert list(public.glob("510001.SH_*_v2.json"))
    assert not (public.parent / "search_cache").exists()
    with pytest.raises(ValueError):
        svc(public_cache_dir=public).build_dossier("510001", include_web_search=True)


@pytest.mark.parametrize("args", [
    ("pulse", {"symbols": ["ALL"]}), ("pulse", {"symbols": ["../file"]}),
    ("pulse", {"symbols": ["600001.SZ"]}), ("pulse", {"symbols": ["00001.HK"]}),
    ("pulse", {"symbols": ["600001"] * 4}), ("pulse", {"user_id": "personal"}),
    ("dossier", {}), ("dossier", {"symbols": ["000001.SH"]}),
    ("dossier", {"symbols": ["510001"], "include_web_search": True}),
    ("flash", {"keywords": "x" * 41}), ("flash", {"symbols": ["510001"]}),
    ("flash", {"url": "http://localhost"}), ("sync", {}), ("memory", {}),
])
def test_public_rejects_unsafe_or_ambiguous_input(public, monkeypatch, args):
    for method in ("flash", "intraday_pulse", "MarketDossierService"):
        monkeypatch.setattr(market, method, Mock(side_effect=AssertionError))
    assert "核对" in ask(args[0], **args[1])["error"]
    for method in ("flash", "intraday_pulse", "MarketDossierService"):
        getattr(market, method).assert_not_called()


def test_errors_are_safe(public, monkeypatch):
    monkeypatch.setattr(market, "flash", Mock(side_effect=TimeoutError("sensitive url")))
    assert "暂不可用" in ask("flash")["error"]
    assert "error" in json.loads(market.reply(b"not json"))


def test_worker_refuses_shared_cache_before_import(tmp_path, monkeypatch):
    import os
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(market, "__file__", str(tmp_path / "pkg/openclaw/market.py"))
    monkeypatch.setattr(market, "find_spec", Mock(return_value=Mock(origin=str(tmp_path / "__init__.py"))))
    monkeypatch.setattr(os, "umask", Mock())
    ef = Mock()
    monkeypatch.setitem(sys.modules, "efinance", ef)
    (tmp_path / "data").mkdir()
    for file in (tmp_path / ".env", tmp_path / "data/search-cache-v2.json"):
        file.touch()
        with pytest.raises(SystemExit):
            market.isolate_worker()
        file.unlink()
    market.isolate_worker()
    assert ef.utils.SEARCH_RESULT_CACHE_PATH == os.devnull
