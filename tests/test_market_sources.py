"""Source boundaries. No real credentials or network."""

from unittest.mock import Mock

import pytest

from stock_copilot.market import sources as s


def response(body):
    return Mock(json=Mock(return_value=body))


def test_token_rotation_permission_and_inflight_success(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TUSHARE_TOKEN=one\nSTOCK_COPILOT_SERVER=ignored\n")
    post = Mock(side_effect=[
        response({"code": 40203, "msg": "当前token权限不足"}),
        response({"code": 40101, "msg": "认证失败"}),
        response({"code": 0, "data": {"fields": ["id"], "items": [[1]]}}),
    ])
    monkeypatch.setattr(s.requests, "post", post)
    with pytest.raises(s.TushareError) as failure:
        s.tushare_query("moneyflow", {})
    assert failure.value.code == 40203 and s.tushare_enabled()
    with pytest.raises(s.TushareError):
        s.tushare_query("moneyflow", {})
    assert post.call_count == 1
    with pytest.raises(s.TushareError):
        s.tushare_query("daily", {})
    s.record_success("tushare")
    assert not s.tushare_enabled()
    env.write_text("TUSHARE_TOKEN=two\n")
    assert s.tushare_query("moneyflow", {}) == [{"id": 1}]
    assert post.call_args.kwargs["json"]["token"] == "two"
    assert post.call_args.kwargs["timeout"] == 4
    monkeypatch.setenv("TUSHARE_TOKEN", "process")
    assert s.tushare_token() == "process"
    monkeypatch.delenv("TUSHARE_TOKEN")
    env.unlink()
    assert not s.tushare_enabled()
    assert "STOCK_COPILOT_SERVER" not in s.os.environ


@pytest.mark.parametrize("body", [
    [], {"code": 0, "data": []}, {"code": 0, "data": {"fields": ["a"], "items": [[1, 2]]}},
    {"code": 0, "data": {"fields": ["a", "a"], "items": [[1, 2]]}},
    {"code": 0, "data": {"fields": ["a"], "items": [[1]], "has_more": True}},
])
def test_malformed_tushare_responses(body, monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "demo")
    monkeypatch.setattr(s.requests, "post", Mock(return_value=response(body)))
    with pytest.raises(ValueError):
        s.tushare_query("daily", {})
    assert s.tushare_enabled()


def test_only_transport_errors_open_circuit(monkeypatch):
    clock = Mock(return_value=10)
    monkeypatch.setattr(s.time, "monotonic", clock)
    for exc in (ValueError(), KeyError(), s.requests.HTTPError(response=Mock(status_code=404))):
        s.record_transport_failure("test", exc)
    s.record_transport_failure("test", s.requests.Timeout())
    assert not s.is_cooling("test")
    s.record_transport_failure("test", s.requests.HTTPError(response=Mock(status_code=429)))
    s.record_success("test")
    assert s.is_cooling("test")
    clock.return_value += 180
    assert not s.is_cooling("test")


def test_tushare_parameter_errors_and_old_token_do_not_open_circuit(monkeypatch):
    monkeypatch.setenv("TUSHARE_TOKEN", "old")
    def rotate(*args, **kwargs):
        monkeypatch.setenv("TUSHARE_TOKEN", "new")
        assert s.tushare_enabled()
        return response({"code": 40101, "msg": "invalid token"})

    monkeypatch.setattr(s.requests, "post", rotate)
    with pytest.raises(s.TushareError):
        s.tushare_query("daily", {})
    assert s.tushare_enabled()
    monkeypatch.setattr(s.requests, "post", Mock(return_value=response({"code": 40101, "msg": "参数错误"})))
    with pytest.raises(s.TushareError):
        s.tushare_query("daily", {})
    assert s.tushare_enabled()
    error = s.requests.HTTPError(response=Mock(status_code=401))
    monkeypatch.setattr(s.requests, "post", Mock(side_effect=error))
    with pytest.raises(s.requests.HTTPError):
        s.tushare_query("daily", {})
    assert not s.tushare_enabled()
