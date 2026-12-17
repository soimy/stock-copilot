"""Dual-engine financial web search & URL Markdown reader (Bocha + DeepSeek Search/Fetch API).

Features:
1. Bocha AI Web Search (`POST https://api.bocha.cn/v1/web-search` / `api.bochaai.com`):
   - Explicit time-window filtering (`oneDay`, `oneWeek`, `oneMonth`, `oneYear`),
     Chinese media `siteName`, `datePublished`, and AI `summary`.
   - Best for daily post-market news & ETF sector catalyst tracking.
2. DeepSeek Official Search & Fetch API (`https://api.deepseek.com/v1/tools/search` & `/fetch`):
   - Search API: ¥5 / 1,000 successful calls (0 cost on empty/error), returns `rerank_score` (0..3),
     600-800 char `summary`, and optional full `content` (`need_content=True`).
   - Fetch API: converts any research report / article URL directly into clean Markdown
3. Quota-protecting 6-hour local disk cache + local usage counter per workspace.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import requests

from ..auth import workspace
from ..config import load_dotenv_file, private_dir

CN_TZ = timezone(timedelta(hours=8))

BOCHA_ENDPOINTS = (
    "https://api.bocha.cn/v1/web-search",
    "https://api.bochaai.com/v1/web-search",
)
DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"


def _extract_domain(url: str) -> str:
    try:
        return urlparse(url).netloc or ""
    except Exception:
        return ""


def _days_to_bocha_freshness(days: int) -> str:
    if days <= 1:
        return "oneDay"
    if days <= 7:
        return "oneWeek"
    if days <= 31:
        return "oneMonth"
    if days <= 365:
        return "oneYear"
    return "noLimit"


class FinancialWebSearchService:
    """Unified Bocha + DeepSeek Search/Fetch client with disk caching and quota tracking."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        cache_ttl_seconds: int = 6 * 3600,
        http_post: Any = None,
    ):
        ws = workspace()
        self.cache_dir = cache_dir or private_dir(ws.root) / "search_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.usage_file = self.cache_dir / "_quota_usage.json"
        self.cache_ttl_seconds = cache_ttl_seconds
        self._post = http_post or requests.post

    @staticmethod
    def _bocha_key() -> str:
        if not (os.getenv("BOCHA_API_KEY") or os.getenv("BOCHA_API_KEYS")):
            load_dotenv_file(only={"BOCHA_API_KEY", "BOCHA_API_KEYS"})
        raw = os.environ.get("BOCHA_API_KEY") or os.environ.get("BOCHA_API_KEYS") or ""
        return raw.split(",")[0].strip()

    @staticmethod
    def _deepseek_key() -> str:
        if not os.getenv("DEEPSEEK_API_KEY"):
            load_dotenv_file(only={"DEEPSEEK_API_KEY"})
        return (os.environ.get("DEEPSEEK_API_KEY") or "").strip()

    def configured_providers(self) -> dict[str, bool]:
        return {
            "bocha": bool(self._bocha_key()),
            "deepseek": bool(self._deepseek_key()),
        }

    def get_usage_stats(self) -> dict[str, Any]:
        if not self.usage_file.exists():
            return {"bocha_calls": 0, "deepseek_search_calls": 0, "deepseek_fetch_calls": 0, "cache_hits": 0}
        try:
            return json.loads(self.usage_file.read_text(encoding="utf-8"))
        except Exception:
            return {"bocha_calls": 0, "deepseek_search_calls": 0, "deepseek_fetch_calls": 0, "cache_hits": 0}

    def _bump_usage(self, field: str) -> None:
        stats = self.get_usage_stats()
        stats[field] = int(stats.get(field, 0)) + 1
        stats["updated_at"] = datetime.now(tz=CN_TZ).isoformat(timespec="seconds")
        try:
            self.usage_file.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _cache_file(self, namespace: str, key_str: str) -> Path:
        digest = hashlib.sha1(key_str.encode("utf-8")).hexdigest()[:20]
        return self.cache_dir / f"{namespace}_{digest}.json"

    def search(
        self,
        query: str,
        provider: Literal["auto", "bocha", "deepseek"] = "auto",
        days: int = 7,
        max_results: int = 6,
        need_content: bool = False,
        ori_question: str = "",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Execute financial web search with provider routing, failover, and 6h disk cache."""
        clean_q = query.strip()
        if not clean_q:
            return {"ok": False, "error": "搜索关键词不能为空", "results": []}

        bocha_key = self._bocha_key()
        ds_key = self._deepseek_key()

        # Routing order:
        # - explicit provider requested -> try requested first
        # - `auto` + `need_content=True` (deep research) -> prefer DeepSeek if configured, else Bocha
        # - `auto` (standard time-filtered news) -> prefer Bocha (`freshness`), fallback DeepSeek
        order: list[str] = []
        if provider == "bocha":
            order = ["bocha"]
        elif provider == "deepseek":
            order = ["deepseek"]
        else:
            default_pref = os.environ.get("SEARCH_DEFAULT_PROVIDER", "auto").strip().lower()
            research = default_pref == "auto" and any(word in clean_q for word in ("研报", "财报", "业绩"))
            if default_pref == "deepseek" or (ds_key and (need_content or research)):
                order = [p for p in ("deepseek", "bocha") if (p == "deepseek" and ds_key) or (p == "bocha" and bocha_key)]
            else:
                order = [p for p in ("bocha", "deepseek") if (p == "bocha" and bocha_key) or (p == "deepseek" and ds_key)]

        if not order:
            return {
                "ok": False,
                "query": clean_q,
                "provider": "none",
                "error": "未配置 BOCHA_API_KEY 或 DEEPSEEK_API_KEY，请在 .env 中配置",
                "results": [],
            }

        errors: list[str] = []
        for target in order:
            cache_key = f"{target}|{clean_q}|days={days}|n={max_results}|content={need_content}"
            cfile = self._cache_file("search", cache_key)
            if not force_refresh and cfile.exists():
                if (time.time() - cfile.stat().st_mtime) <= self.cache_ttl_seconds:
                    try:
                        cached = json.loads(cfile.read_text(encoding="utf-8"))
                        cached["cached"] = True
                        self._bump_usage("cache_hits")
                        return cached
                    except Exception:
                        pass

            if target == "bocha":
                res = self._search_bocha(clean_q, bocha_key, days=days, max_results=max_results)
            else:
                res = self._search_deepseek(
                    clean_q,
                    ds_key,
                    days=days,
                    max_results=max_results,
                    need_content=need_content,
                    ori_question=ori_question,
                )

            if res.get("ok"):
                res["cached"] = False
                try:
                    cfile.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError:
                    pass
                return res
            errors.append(f"{target}: {res.get('error', 'unknown error')}")

        return {
            "ok": False,
            "query": clean_q,
            "provider": ",".join(order),
            "error": " ; ".join(errors),
            "results": [],
        }

    def _search_bocha(
        self, query: str, api_key: str, days: int, max_results: int
    ) -> dict[str, Any]:
        if not api_key:
            return {"ok": False, "provider": "bocha", "error": "未配置 BOCHA_API_KEY", "results": []}

        payload = {
            "query": query,
            "freshness": _days_to_bocha_freshness(days),
            "summary": True,
            "count": max(1, min(int(max_results), 20)),
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        last_err = ""
        for endpoint in BOCHA_ENDPOINTS:
            try:
                resp = self._post(endpoint, headers=headers, json=payload, timeout=12)
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    if resp.status_code in (401, 403):
                        break
                    continue

                data = resp.json()
                code_val = data.get("code")
                if code_val is not None and int(code_val) != 200:
                    return {
                        "ok": False,
                        "provider": "bocha",
                        "error": str(data.get("msg") or f"Bocha code={code_val}"),
                        "results": [],
                    }

                self._bump_usage("bocha_calls")
                raw_items = (
                    (data.get("data") or {}).get("webPages", {}).get("value")
                    or data.get("webPages", {}).get("value")
                    or []
                )
                results = []
                for item in raw_items[:max_results]:
                    if not isinstance(item, dict):
                        continue
                    summary_txt = str(item.get("summary") or item.get("snippet") or "").strip()
                    url = str(item.get("url") or "").strip()
                    results.append(
                        {
                            "title": str(item.get("name") or "").strip(),
                            "url": url,
                            "source": str(item.get("siteName") or _extract_domain(url)),
                            "published_at": str(item.get("datePublished") or ""),
                            "summary": summary_txt[:700],
                        }
                    )

                return {
                    "ok": True,
                    "provider": "bocha",
                    "query": query,
                    "freshness": payload["freshness"],
                    "count": len(results),
                    "results": results,
                }
            except Exception as exc:
                last_err = str(exc)

        return {"ok": False, "provider": "bocha", "error": last_err, "results": []}

    def _search_deepseek(
        self,
        query: str,
        api_key: str,
        days: int,
        max_results: int,
        need_content: bool = False,
        ori_question: str = "",
    ) -> dict[str, Any]:
        if not api_key:
            return {
                "ok": False,
                "provider": "deepseek",
                "error": "未配置 DEEPSEEK_API_KEY",
                "results": [],
            }

        # DeepSeek Search query limit is 1..128 chars; inject year-month hint when short window requested
        effective_q = query
        if days <= 7 and not re.search(r"202\d", effective_q):
            ym_tag = datetime.now(tz=CN_TZ).strftime("%Y年%m月")
            candidate = f"{effective_q} {ym_tag}"
            if len(candidate) <= 128:
                effective_q = candidate
        effective_q = effective_q[:128]

        payload: dict[str, Any] = {
            "query": effective_q,
            "count": max(1, min(int(max_results), 30)),
            "need_content": bool(need_content),
        }
        if ori_question:
            payload["ori_question"] = ori_question.strip()[:128]

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        try:
            resp = self._post(DEEPSEEK_SEARCH_URL, headers=headers, json=payload, timeout=15)
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "provider": "deepseek",
                    "error": f"HTTP {resp.status_code}: {resp.text[:240]}",
                    "results": [],
                }

            data = resp.json()
            raw_results = data.get("results") or []
            if raw_results:
                self._bump_usage("deepseek_search_calls")

            results = []
            for item in raw_results[:max_results]:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                score = item.get("rerank_score")
                summary_txt = str(item.get("summary") or item.get("snippet") or "").strip()
                entry: dict[str, Any] = {
                    "title": str(item.get("title") or "").strip(),
                    "url": url,
                    "source": _extract_domain(url),
                    "rerank_score": round(float(score), 3) if isinstance(score, (int, float)) else None,
                    "high_authority": bool(isinstance(score, (int, float)) and float(score) >= 1.5),
                    "summary": summary_txt[:900],
                }
                if need_content and item.get("content"):
                    entry["content"] = str(item["content"])[:4000]
                results.append(entry)

            return {
                "ok": True,
                "provider": "deepseek",
                "query": effective_q,
                "count": len(results),
                "results": results,
            }
        except Exception as exc:
            return {"ok": False, "provider": "deepseek", "error": str(exc), "results": []}

    def fetch_url_markdown(self, url: str, max_chars: int = 8000) -> dict[str, Any]:
        """Fetch full webpage article as Markdown via DeepSeek `/v1/tools/fetch`."""
        clean_url = url.strip()
        if not clean_url.startswith(("http://", "https://")):
            return {"ok": False, "url": clean_url, "error": "URL 必须以 http:// 或 https:// 开头"}

        cfile = self._cache_file("fetch", clean_url)
        if cfile.exists() and (time.time() - cfile.stat().st_mtime) <= self.cache_ttl_seconds:
            try:
                cached = json.loads(cfile.read_text(encoding="utf-8"))
                cached["cached"] = True
                self._bump_usage("cache_hits")
                return cached
            except Exception:
                pass

        ds_key = self._deepseek_key()
        if ds_key:
            try:
                resp = self._post(
                    DEEPSEEK_FETCH_URL,
                    headers={
                        "Authorization": f"Bearer {ds_key}",
                        "Content-Type": "application/json",
                    },
                    json={"url": clean_url},
                    timeout=18,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    content = str(
                        data.get("content")
                        or data.get("markdown")
                        or (data.get("data") or {}).get("content")
                        or ""
                    ).strip()
                    if content:
                        self._bump_usage("deepseek_fetch_calls")
                        out = {
                            "ok": True,
                            "provider": "deepseek_fetch",
                            "url": clean_url,
                            "title": str(data.get("title") or ""),
                            "content": content[:max_chars],
                            "cached": False,
                        }
                        try:
                            cfile.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
                        except OSError:
                            pass
                        return out
            except Exception:
                pass

        return {"ok": False, "error": "无法获取网页正文，请检查 DeepSeek Fetch 配置及服务状态"}
