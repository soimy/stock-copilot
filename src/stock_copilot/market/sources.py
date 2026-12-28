"""Shared upstream source controls: cooldowns, workspace cache and optional Tushare Pro client."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests
from filelock import FileLock

from ..auth import AuthError, save_private_json, workspace
from ..config import dotenv_values, private_dir

TUSHARE_API_URL = "https://api.tushare.pro"
DEFAULT_COOLDOWN_SECONDS = 180.0

_LOCK = threading.RLock()
_COOLING_UNTIL: dict[str, float] = {}
_FAILURES: dict[str, int] = {}
_current_token = ""


def is_cooling(source: str) -> bool:
    """Return True while a recently failed upstream source is in cooldown."""
    now = time.monotonic()
    with _LOCK:
        until = _COOLING_UNTIL.get(source, 0.0)
        if until <= now:
            _COOLING_UNTIL.pop(source, None)
            return False
        return True


def record_success(source: str) -> None:
    """Reset consecutive failure count for a healthy upstream source."""
    with _LOCK:
        _FAILURES.pop(source, None)


def record_failure(source: str, *, threshold: int = 2, cooldown: float = DEFAULT_COOLDOWN_SECONDS) -> bool:
    """Count a failure and open the circuit breaker once threshold is reached."""
    with _LOCK:
        count = _FAILURES.get(source, 0) + 1
        if count >= threshold:
            _FAILURES[source] = 0
            _COOLING_UNTIL[source] = max(_COOLING_UNTIL.get(source, 0.0), time.monotonic() + max(0.0, cooldown))
            return True
        _FAILURES[source] = count
        return False


def trip(source: str, seconds: float = DEFAULT_COOLDOWN_SECONDS) -> None:
    """Immediately place an upstream source into short-term cooldown."""
    record_failure(source, threshold=1, cooldown=seconds)


def reset_breakers(source: str | None = None) -> None:
    """Clear cooldown and failure state (all sources or a single named source)."""
    with _LOCK:
        if source is None:
            _COOLING_UNTIL.clear()
            _FAILURES.clear()
        else:
            _COOLING_UNTIL.pop(source, None)
            _FAILURES.pop(source, None)


def record_transport_failure(source: str, exc: Exception) -> None:
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else 0
        if status and status != 429 and status < 500:
            return
    elif not isinstance(exc, (requests.Timeout, requests.ConnectionError, TimeoutError, ConnectionError)):
        return
    record_failure(source)


def read_cache(path: Path, ttl: float | None = None) -> dict:
    try:
        if ttl is not None and not 0 <= time.time() - path.stat().st_mtime <= ttl:
            return {}
        saved = json.loads(path.read_text(encoding="utf-8"))
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(path: Path, payload: dict, started: int) -> None:
    """Serialize only publication, never hold a filesystem lock across network I/O."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with FileLock(str(path) + ".lock", timeout=1):
            old = read_cache(path)
            if old.get("_started_ns", 0) > started:
                return
            if "rows" in payload and old.get("as_of") == payload["as_of"]:
                if old.get("start", "") and old["start"] < payload["start"] and old.get("_started_ns"):
                    return
            save_private_json(path, {**payload, "_started_ns": started})
    except (OSError, TypeError, ValueError):
        pass


def workspace_market_cache_dir() -> Path | None:
    """Return the bound workspace's private market_cache dir, or None if unbound."""
    try:
        return private_dir(workspace().root) / "market_cache"
    except AuthError:
        return None


def tushare_token() -> str:
    global _current_token
    with _LOCK:
        token = (os.getenv("TUSHARE_TOKEN") or dotenv_values().get("TUSHARE_TOKEN", "")).strip()
        if token != _current_token:
            _current_token = token
            for name in _FAILURES.keys() | _COOLING_UNTIL.keys():
                if name == "tushare" or name.startswith("tushare:"):
                    reset_breakers(name)
        return token


def tushare_enabled() -> bool:
    return bool(tushare_token()) and not is_cooling("tushare")


class TushareError(RuntimeError):
    def __init__(self, api_name, code):
        self.api_name, self.code = api_name, code
        super().__init__(f"Tushare {api_name} 请求失败 ({code})")


class AdjustmentUnavailable(ValueError):
    pass


def failure_reason(exc: Exception) -> str:
    """Keep credentials, request URLs and arbitrary upstream text out of responses and caches."""
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, AdjustmentUnavailable):
        return "adjustment_unavailable"
    if isinstance(exc, TushareError):
        if exc.code == "unavailable":
            return "cooldown"
        return "permission_or_quota" if exc.code in (2002, 40203, 40204) else "api_error"
    if isinstance(exc, (KeyError, IndexError)):
        return "missing_fields"
    if isinstance(exc, (ValueError, TypeError, AttributeError, OverflowError)):
        return "invalid_data"
    if isinstance(exc, OSError):
        return "network"
    return "unavailable"


def tushare_query(api_name: str, params: dict[str, Any], *, fields: str = "", timeout: float = 4.0) -> list[dict]:
    token = tushare_token()
    source = f"tushare:{api_name}"
    if not token or is_cooling("tushare") or is_cooling(source):
        raise TushareError(api_name, "unavailable")
    payload = {"api_name": api_name, "token": token, "params": params, "fields": fields}
    try:
        response = requests.post(TUSHARE_API_URL, json=payload, timeout=timeout)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, OSError) as exc:
        with _LOCK:
            if token == _current_token:
                status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else None
                if status == 401:
                    trip("tushare")
                elif status in (403, 429):
                    trip(source)
                else:
                    record_transport_failure("tushare", exc)
        raise
    if not isinstance(body, dict):
        raise ValueError("Tushare 响应格式异常")
    code = body.get("code")
    if code != 0:
        # 40101 also covers malformed parameters. Never echo an upstream message containing credentials.
        msg = str(body.get("msg") or "").lower()
        with _LOCK:
            if token == _current_token:
                if code == 40101 and any(t in msg for t in (
                    "认证失败", "鉴权失败", "凭证无效", "无效的token", "token不正确", "token码不对", "token无效", "token错误",
                    "token已过期", "invalid token", "token is invalid", "token expired",
                )):
                    trip("tushare")
                elif code in (2002, 40203, 40204):
                    trip(source)
        raise TushareError(api_name, code)
    data = body.get("data")
    if not isinstance(data, dict):
        raise ValueError("Tushare 数据格式异常")
    cols, items = data.get("fields"), data.get("items")
    if (not isinstance(cols, list) or not all(isinstance(c, str) and c for c in cols)
            or len(cols) != len(set(cols)) or not isinstance(items, list)
            or any(not isinstance(row, list) or len(row) != len(cols) for row in items)):
        raise ValueError("Tushare 字段或行宽异常")
    if data.get("has_more") or body.get("has_more"):
        raise ValueError("Tushare 数据截断")
    with _LOCK:
        if token == _current_token:
            record_success("tushare")
    return [dict(zip(cols, row)) for row in items]
