"""Four-dimensional market intelligence collector for A-share stocks and ETFs.

Dimensions covered (100% free public feeds, zero API key required):
1. Technical & Price Trend (`efinance` / Tencent daily + 15m forward-adjusted K-lines):
   MA5/10/20/60 alignment, bias%, MACD(12,26,9), RSI(14), ATR(14) stop-loss band,
   20D/60D support & resistance, 5D/20D/60D returns & alpha vs CSI 300.
2. Orderbook & Capital Flow (Tencent L1 5-level snapshot + `efinance` capital bills + 15m tail):
   5-level bid/ask orderbook, order imbalance (委比), active buy/sell ratio (外盘/内盘),
   late-session 14:30-15:00 price/volume action, 1D & 5D main/super-large/large net inflows.
3. News & Official Announcements (EastMoney official exchange notices + `akshare` news):
   Official filings (S-tier) separated from financial media news (A-tier).
4. Fundamentals (Individual Stocks) / Fund Profile & Top Holdings (ETFs):
   Stocks: Industry, Market Cap, PE-TTM, PE-Dynamic, PB, ROE, Gross/Net Margin, Net Profit.
   ETFs: Fund Scale, IOPV & Premium/Discount%, Turnover%, Top 10 constituent stocks & weights.
"""

from __future__ import annotations

import json
import re
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import akshare as ak
import efinance as ef
import numpy as np
import pandas as pd
import requests

from ..auth import workspace
from ..config import private_dir
from .web_search import FinancialWebSearchService

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", message=".*inplace.*")

CN_TZ = timezone(timedelta(hours=8))


def normalize_code6(symbol_or_code: str) -> str:
    """Extract 6-digit security code from `600001.SH`, `sh600001`, or `600001`."""
    s = symbol_or_code.strip().upper()
    if "." in s:
        s = s.split(".", 1)[0]
    for prefix in ("SH", "SZ", "BJ"):
        if s.startswith(prefix) and len(s) > 6:
            s = s[len(prefix) :]
    return s


def canonical_symbol(symbol_or_code: str) -> str:
    """Normalize to `XXXXXX.SH` / `XXXXXX.SZ` / `XXXXXX.BJ`."""
    s = symbol_or_code.strip().upper()
    if re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)|[0-9]{5}\.HK", s):
        return s
    if not re.fullmatch(r"(?:SH|SZ|BJ)?[0-9]{6}", s):
        raise ValueError("无效的证券代码")
    code = normalize_code6(s)
    if s.startswith(("BJ","SH","SZ")):
        return f"{code}.{s[:2]}"
    if code.startswith("920"):
        return f"{code}.BJ"
    if code.startswith(("6", "5", "9", "110", "113", "118")):
        return f"{code}.SH"
    if code.startswith(("0", "3", "15", "16", "18", "12")):
        return f"{code}.SZ"
    if code.startswith(("4", "8")):
        return f"{code}.BJ"
    return code


def to_tencent_prefix_code(symbol_or_code: str) -> str:
    sym = canonical_symbol(symbol_or_code)
    code, _, suffix = sym.partition(".")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(suffix, "sh")
    return f"{prefix}{code}"


def classify_asset_type(symbol_or_code: str) -> str:
    """Distinguish exchange-traded funds (`ETF`) from individual equities (`STOCK`)."""
    code = normalize_code6(symbol_or_code)
    if code.startswith(("51", "52", "56", "58", "159", "16")):
        return "ETF"
    return "STOCK"


def _safe_float(val: Any) -> float | None:
    if val is None or val == "" or val == "-" or val == "--":
        return None
    try:
        f = float(str(val).replace(",", "").strip())
        if np.isnan(f) or np.isinf(f):
            return None
        return round(f, 4)
    except (ValueError, TypeError):
        return None


class MarketDossierService:
    """Fetches and caches 4D market intelligence packets for stocks and ETFs."""

    def __init__(self, cache_ttl_seconds: int = 1800):
        self.cache_dir = private_dir(workspace().root) / "market_cache"
        self.cache_dir.mkdir(exist_ok=True)
        self.cache_ttl_seconds = cache_ttl_seconds
        self._csi300_cache: pd.DataFrame | None = None
        self.web_search = FinancialWebSearchService()

    def _cache_path(self, symbol: str, include_web_search: bool = False) -> Path:
        date_tag = datetime.now(tz=CN_TZ).strftime("%Y%m%d")
        suffix = "_ws" if include_web_search else ""
        return self.cache_dir / f"{symbol}_{date_tag}{suffix}.json"

    def build_dossier(
        self,
        symbol_or_code: str,
        force_refresh: bool = False,
        include_web_search: bool = False,
    ) -> dict[str, Any]:
        """Collect complete 4D intelligence packet for a single stock or ETF."""
        symbol = canonical_symbol(symbol_or_code)
        code = normalize_code6(symbol)
        asset_type = classify_asset_type(code)

        cache_file = self._cache_path(symbol, include_web_search=include_web_search)
        if not force_refresh and cache_file.exists():
            age = time.time() - cache_file.stat().st_mtime
            if age <= self.cache_ttl_seconds:
                try:
                    return json.loads(cache_file.read_text(encoding="utf-8"))
                except Exception:
                    pass

        quote_orderbook = self._fetch_tencent_orderbook_and_quote(symbol, asset_type)
        technicals = self._fetch_technicals(code)
        sec_name = quote_orderbook.get("name") or technicals.get("name") or code
        capital_flow = self._fetch_capital_flow_and_late_session(code)
        news_catalysts = self._fetch_news_and_announcements(
            code, asset_type, sec_name=sec_name, include_web_search=include_web_search
        )
        fundamentals = self._fetch_fundamentals_or_etf_profile(code, asset_type, quote_orderbook)

        dossier: dict[str, Any] = {
            "symbol": symbol,
            "code": code,
            "name": quote_orderbook.get("name") or technicals.get("name") or code,
            "asset_type": asset_type,
            "generated_at": datetime.now(tz=CN_TZ).isoformat(timespec="seconds"),
            "1_price_and_technicals": technicals,
            "2_orderbook_and_capital_flow": {
                "orderbook_snapshot": quote_orderbook.get("orderbook", {}),
                "intraday_microstructure": {
                    "outer_active_buy_lots": quote_orderbook.get("outer_vol_lots"),
                    "inner_active_sell_lots": quote_orderbook.get("inner_vol_lots"),
                    "active_buy_ratio_pct": quote_orderbook.get("active_buy_ratio_pct"),
                    "volume_ratio": quote_orderbook.get("volume_ratio"),
                    "turnover_rate_pct": quote_orderbook.get("turnover_rate_pct"),
                    "late_session_30m": capital_flow.get("late_session_30m", {}),
                },
                "main_capital_flow": capital_flow.get("capital_flow", {}),
            },
            "3_news_and_announcements": news_catalysts,
            "4_fundamentals_or_etf_profile": fundamentals,
        }

        try:
            cache_file.write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return dossier

    def _get_csi300_history(self) -> pd.DataFrame | None:
        if self._csi300_cache is not None:
            return self._csi300_cache
        try:
            beg = (datetime.now(tz=CN_TZ) - timedelta(days=160)).strftime("%Y%m%d")
            df = ef.stock.get_quote_history("沪深300", beg=beg)
            if df is not None and not df.empty:
                self._csi300_cache = df
                return df
        except Exception:
            return None
        return None

    def _fetch_technicals(self, code: str) -> dict[str, Any]:
        beg = (datetime.now(tz=CN_TZ) - timedelta(days=160)).strftime("%Y%m%d")
        try:
            df = ef.stock.get_quote_history(code, beg=beg)
        except Exception as exc:
            return {"error": f"日线拉取失败: {exc}"}

        if df is None or df.empty:
            return {"error": "未获取到历史日线数据"}

        df = df.copy()
        for col in ("开盘", "收盘", "最高", "最低", "成交量", "成交额", "涨跌幅", "换手率"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["收盘"]).reset_index(drop=True)
        if df.empty:
            return {"error": "日线收盘价为空"}

        close = df["收盘"]
        high = df["最高"]
        low = df["最低"]
        amt = df["成交额"]

        ma5 = close.rolling(5).mean()
        ma10 = close.rolling(10).mean()
        ma20 = close.rolling(20).mean()
        ma60 = close.rolling(60).mean()

        # MACD (12, 26, 9)
        ema12 = close.ewm(span=12, adjust=False).mean()
        ema26 = close.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        dea = dif.ewm(span=9, adjust=False).mean()
        macd_hist = (dif - dea) * 2

        # RSI (14)
        delta = close.diff()
        gain = delta.clip(lower=0).rolling(14).mean()
        loss = (-delta.clip(upper=0)).rolling(14).mean()
        rs = gain / loss.replace(0, np.nan)
        rsi14 = 100 - (100 / (1 + rs))

        # ATR (14)
        prev_close = close.shift(1)
        tr = pd.concat(
            [(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1
        ).max(axis=1)
        atr14 = tr.rolling(14).mean()

        last_price = float(close.iloc[-1])
        v_ma5 = _safe_float(ma5.iloc[-1])
        v_ma10 = _safe_float(ma10.iloc[-1])
        v_ma20 = _safe_float(ma20.iloc[-1])
        v_ma60 = _safe_float(ma60.iloc[-1]) if len(df) >= 60 else None

        if v_ma5 and v_ma10 and v_ma20:
            if last_price > v_ma5 > v_ma10 > v_ma20:
                trend_state = "强势多头排列"
            elif v_ma5 > v_ma20 and last_price >= v_ma20:
                trend_state = "偏多震荡（站上20日线）"
            elif last_price < v_ma5 < v_ma10 < v_ma20:
                trend_state = "弱势空头排列"
            else:
                trend_state = "均线缠绕/震荡整理"
        else:
            trend_state = "样本不足"

        macd_signal = "中性"
        if len(dif) >= 2:
            if dif.iloc[-2] <= dea.iloc[-2] and dif.iloc[-1] > dea.iloc[-1]:
                macd_signal = "今日MACD金叉"
            elif dif.iloc[-2] >= dea.iloc[-2] and dif.iloc[-1] < dea.iloc[-1]:
                macd_signal = "今日MACD死叉"
            elif dif.iloc[-1] > dea.iloc[-1]:
                macd_signal = "MACD红柱多头区间" + (
                    "（红柱放大）" if macd_hist.iloc[-1] >= macd_hist.iloc[-2] else "（红柱缩短）"
                )
            else:
                macd_signal = "MACD绿柱空头区间" + (
                    "（绿柱收敛）" if macd_hist.iloc[-1] > macd_hist.iloc[-2] else "（绿柱放大）"
                )

        def _pct_ret(days: int) -> float | None:
            if len(close) <= days:
                return None
            base = float(close.iloc[-1 - days])
            return round(((last_price - base) / base) * 100, 2) if base > 0 else None

        ret_5d = _pct_ret(5)
        ret_20d = _pct_ret(20)
        ret_60d = _pct_ret(60)

        # Alpha vs CSI 300 over 20 trading days
        alpha_20d = None
        csi = self._get_csi300_history()
        if csi is not None and len(csi) > 20 and ret_20d is not None:
            csi_close = pd.to_numeric(csi["收盘"], errors="coerce").dropna()
            if len(csi_close) > 20:
                csi_ret_20 = ((float(csi_close.iloc[-1]) - float(csi_close.iloc[-21])) / float(csi_close.iloc[-21])) * 100
                alpha_20d = round(ret_20d - csi_ret_20, 2)

        amt_5d_avg = float(amt.tail(5).mean()) if len(amt) >= 5 else float(amt.mean())
        vol_vs_5d = round(float(amt.iloc[-1]) / amt_5d_avg, 2) if amt_5d_avg > 0 else None

        v_atr = _safe_float(atr14.iloc[-1])
        recent_5_bars = []
        for _, r in df.tail(5).iterrows():
            recent_5_bars.append(
                {
                    "date": str(r.get("日期", "")),
                    "close": _safe_float(r.get("收盘")),
                    "change_pct": _safe_float(r.get("涨跌幅")),
                    "amount_yi": round(float(r.get("成交额", 0)) / 1e8, 3),
                    "turnover_pct": _safe_float(r.get("换手率")),
                }
            )

        return {
            "name": str(df["股票名称"].iloc[-1]) if "股票名称" in df.columns else code,
            "latest_trade_date": str(df["日期"].iloc[-1]),
            "close": round(last_price, 4),
            "today_change_pct": _safe_float(df["涨跌幅"].iloc[-1]),
            "return_5d_pct": ret_5d,
            "return_20d_pct": ret_20d,
            "return_60d_pct": ret_60d,
            "alpha_vs_csi300_20d_pct": alpha_20d,
            "trend_state": trend_state,
            "moving_averages": {
                "ma5": round(v_ma5, 4) if v_ma5 else None,
                "ma10": round(v_ma10, 4) if v_ma10 else None,
                "ma20": round(v_ma20, 4) if v_ma20 else None,
                "ma60": round(v_ma60, 4) if v_ma60 else None,
                "bias_ma5_pct": round(((last_price - v_ma5) / v_ma5) * 100, 2) if v_ma5 else None,
                "bias_ma20_pct": round(((last_price - v_ma20) / v_ma20) * 100, 2) if v_ma20 else None,
            },
            "momentum_and_volatility": {
                "macd_dif": round(float(dif.iloc[-1]), 4),
                "macd_dea": round(float(dea.iloc[-1]), 4),
                "macd_hist": round(float(macd_hist.iloc[-1]), 4),
                "macd_signal": macd_signal,
                "rsi14": round(float(rsi14.iloc[-1]), 2) if not np.isnan(rsi14.iloc[-1]) else None,
                "atr14": round(v_atr, 4) if v_atr else None,
                "atr_trailing_stop_2x": round(last_price - 2.0 * v_atr, 4) if v_atr else None,
                "amount_vs_5d_avg_ratio": vol_vs_5d,
            },
            "support_resistance": {
                "low_20d_support": round(float(low.tail(20).min()), 4),
                "high_20d_resistance": round(float(high.tail(20).max()), 4),
                "low_60d_support": round(float(low.tail(60).min()), 4),
                "high_60d_resistance": round(float(high.tail(60).max()), 4),
            },
            "recent_5_daily_bars": recent_5_bars,
        }

    def _fetch_tencent_orderbook_and_quote(self, symbol: str, asset_type: str) -> dict[str, Any]:
        tx_code = to_tencent_prefix_code(symbol)
        try:
            resp = requests.get(
                f"https://qt.gtimg.cn/q={tx_code}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=6,
            )
            text = resp.text.strip()
        except Exception as exc:
            return {"error": f"盘口快照获取失败: {exc}"}

        if "~" not in text:
            return {"error": "盘口快照为空"}

        f = text.split("~")
        if len(f) < 50:
            return {"error": "盘口字段不完整"}

        bids = []
        asks = []
        total_bid_lots = 0
        total_ask_lots = 0
        for level in range(5):
            bp = _safe_float(f[9 + level * 2])
            bv = int(float(f[10 + level * 2] or 0))
            ap = _safe_float(f[19 + level * 2])
            av = int(float(f[20 + level * 2] or 0))
            total_bid_lots += bv
            total_ask_lots += av
            bids.append({"level": level + 1, "price": bp, "lots": bv})
            asks.append({"level": level + 1, "price": ap, "lots": av})

        denom_ob = total_bid_lots + total_ask_lots
        imbalance_pct = (
            round(((total_bid_lots - total_ask_lots) / denom_ob) * 100, 2) if denom_ob > 0 else 0.0
        )

        outer_vol = int(float(f[7] or 0))
        inner_vol = int(float(f[8] or 0))
        active_buy_pct = (
            round((outer_vol / (outer_vol + inner_vol)) * 100, 2)
            if (outer_vol + inner_vol) > 0
            else None
        )

        price = _safe_float(f[3])
        iopv = _safe_float(f[78]) if (asset_type == "ETF" and len(f) > 78) else None
        premium_pct = (
            round(((price - iopv) / iopv) * 100, 3)
            if (price and iopv and iopv > 0)
            else None
        )

        return {
            "name": f[1],
            "price": price,
            "prev_close": _safe_float(f[4]),
            "outer_vol_lots": outer_vol,
            "inner_vol_lots": inner_vol,
            "active_buy_ratio_pct": active_buy_pct,
            "turnover_rate_pct": _safe_float(f[38]),
            "pe_ttm": _safe_float(f[39]),
            "float_mkt_cap_yi": _safe_float(f[44]),
            "total_mkt_cap_yi": _safe_float(f[45]),
            "pb": _safe_float(f[46]),
            "limit_up": _safe_float(f[47]),
            "limit_down": _safe_float(f[48]),
            "volume_ratio": _safe_float(f[49]),
            "iopv": iopv,
            "etf_premium_discount_pct": premium_pct,
            "orderbook": {
                "bids_5": bids,
                "asks_5": asks,
                "total_bid_5_lots": total_bid_lots,
                "total_ask_5_lots": total_ask_lots,
                "order_imbalance_pct": imbalance_pct,
            },
        }

    def _fetch_capital_flow_and_late_session(self, code: str) -> dict[str, Any]:
        out: dict[str, Any] = {"capital_flow": {}, "late_session_30m": {}}

        # 1. Main capital flow (`ef.stock.get_history_bill`)
        try:
            bill = ef.stock.get_history_bill(code)
            if bill is not None and not bill.empty:
                last = bill.iloc[-1]
                tail5 = bill.tail(5)
                main_1d = float(pd.to_numeric(last.get("主力净流入", 0), errors="coerce") or 0)
                main_5d = float(
                    pd.to_numeric(tail5["主力净流入"], errors="coerce").fillna(0).sum()
                )
                super_1d = float(pd.to_numeric(last.get("超大单净流入", 0), errors="coerce") or 0)
                large_1d = float(pd.to_numeric(last.get("大单净流入", 0), errors="coerce") or 0)
                small_1d = float(pd.to_numeric(last.get("小单净流入", 0), errors="coerce") or 0)
                out["capital_flow"] = {
                    "date": str(last.get("日期", "")),
                    "today_main_net_inflow_wan": round(main_1d / 1e4, 2),
                    "today_main_net_ratio_pct": _safe_float(last.get("主力净流入占比")),
                    "today_super_large_net_wan": round(super_1d / 1e4, 2),
                    "today_large_net_wan": round(large_1d / 1e4, 2),
                    "today_retail_small_net_wan": round(small_1d / 1e4, 2),
                    "5d_cumulative_main_net_wan": round(main_5d / 1e4, 2),
                    "flow_verdict": (
                        "主力明显净流入"
                        if main_1d > 5e6
                        else ("主力明显净流出" if main_1d < -5e6 else "主力资金基本均衡")
                    ),
                }
        except Exception as exc:
            out["capital_flow"] = {"error": f"资金流拉取失败: {exc}"}

        # 2. Late-session 14:30-15:00 microstructure (`klt=15` 15-minute bars)
        try:
            m15 = ef.stock.get_quote_history(code, klt=15)
            if m15 is not None and len(m15) >= 16:
                latest_day = str(m15["日期"].iloc[-1])[:10]
                day_bars = m15[m15["日期"].astype(str).str.startswith(latest_day)].reset_index(
                    drop=True
                )
                if len(day_bars) >= 4:
                    tail2 = day_bars.tail(2)  # 14:45 and 15:00 bars (14:30 -> 15:00)
                    p_1430 = float(pd.to_numeric(tail2["开盘"].iloc[0], errors="coerce"))
                    p_1500 = float(pd.to_numeric(tail2["收盘"].iloc[-1], errors="coerce"))
                    day_amt = float(pd.to_numeric(day_bars["成交额"], errors="coerce").sum())
                    tail_amt = float(pd.to_numeric(tail2["成交额"], errors="coerce").sum())
                    tail_chg = round(((p_1500 - p_1430) / p_1430) * 100, 2) if p_1430 > 0 else 0.0
                    tail_vol_share = round((tail_amt / day_amt) * 100, 2) if day_amt > 0 else 0.0
                    action_tag = "尾盘平稳"
                    if tail_chg >= 0.6 and tail_vol_share >= 15:
                        action_tag = "尾盘放量抢筹拉升"
                    elif tail_chg <= -0.6 and tail_vol_share >= 15:
                        action_tag = "尾盘放量跳水出货"
                    out["late_session_30m"] = {
                        "date": latest_day,
                        "change_1430_to_1500_pct": tail_chg,
                        "volume_share_of_day_pct": tail_vol_share,
                        "behavior_tag": action_tag,
                    }
        except Exception:
            pass

        return out

    def _fetch_news_and_announcements(
        self,
        code: str,
        asset_type: str,
        sec_name: str = "",
        include_web_search: bool = False,
    ) -> dict[str, Any]:
        announcements: list[dict[str, str]] = []
        if asset_type == "STOCK":
            try:
                resp = requests.get(
                    "https://np-anotice-stock.eastmoney.com/api/security/ann",
                    params={
                        "sr": -1,
                        "page_size": 6,
                        "page_index": 1,
                        "ann_type": "A",
                        "stock_list": code,
                    },
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=6,
                )
                items = resp.json().get("data", {}).get("list") or []
                for it in items[:6]:
                    announcements.append(
                        {
                            "date": str(it.get("notice_date", ""))[:10],
                            "title": str(it.get("title", "")).strip(),
                        }
                    )
            except Exception:
                pass

        news_items: list[dict[str, str]] = []
        try:
            df_news = ak.stock_news_em(symbol=code)
            if df_news is not None and not df_news.empty:
                for _, row in df_news.head(6).iterrows():
                    summary = str(row.get("新闻内容", "")).strip()
                    news_items.append(
                        {
                            "published_at": str(row.get("发布时间", "")),
                            "source": str(row.get("文章来源", "")),
                            "title": str(row.get("新闻标题", "")),
                            "snippet": summary[:140] + ("..." if len(summary) > 140 else ""),
                        }
                    )
        except Exception:
            pass

        web_search_intel: dict[str, Any] | None = None
        if include_web_search:
            clean_theme = sec_name.replace("ETF", " ").replace("华泰柏瑞", "").replace("嘉实", "").replace("华夏", "").replace("万家", "").replace("建信", "").strip()
            q = (
                f"{clean_theme} 行业催化 政策 景气度 最新消息"
                if asset_type == "ETF"
                else f"{sec_name} {code} 最新公告 研报 业绩 催化"
            )
            web_search_intel = self.web_search.search(q, days=7, max_results=5)

        return {
            "official_announcements": announcements,
            "recent_media_news": news_items,
            "enhanced_web_search": web_search_intel,
            "note": (
                "S级官方公告权重高于媒体新闻；如需针对特定异动、赛道政策或研报原文做深度追查，"
                "请按需调用 `copilot_web_search`（博查/DeepSeek双引擎，带6h缓存保护额度）与 `copilot_fetch_url`。"
            ),
        }

    def _fetch_fundamentals_or_etf_profile(
        self, code: str, asset_type: str, quote_info: dict[str, Any]
    ) -> dict[str, Any]:
        base_dict: dict[str, Any] = {}
        try:
            s = ef.stock.get_base_info(code)
            if s is not None:
                base_dict = dict(s)
        except Exception:
            pass

        if asset_type == "ETF":
            top_holdings: list[dict[str, Any]] = []
            report_date = ""
            try:
                pos_df = ef.fund.get_invest_position(code)
                if pos_df is not None and not pos_df.empty:
                    report_date = str(pos_df["公开日期"].iloc[0]) if "公开日期" in pos_df.columns else ""
                    for _, r in pos_df.head(10).iterrows():
                        top_holdings.append(
                            {
                                "code": str(r.get("股票代码", "")),
                                "name": str(r.get("股票简称", "")),
                                "weight_pct": _safe_float(r.get("持仓占比")),
                                "weight_change": _safe_float(r.get("较上期变化")),
                            }
                        )
            except Exception:
                pass

            fund_scale_yi = _safe_float(base_dict.get("总市值"))
            if fund_scale_yi and fund_scale_yi > 1e6:
                fund_scale_yi = round(fund_scale_yi / 1e8, 2)
            else:
                fund_scale_yi = quote_info.get("total_mkt_cap_yi")

            return {
                "profile_type": "ETF",
                "fund_scale_yi": fund_scale_yi,
                "iopv_estimate": quote_info.get("iopv"),
                "premium_discount_pct": quote_info.get("etf_premium_discount_pct"),
                "top10_holdings_report_date": report_date,
                "top10_constituent_stocks": top_holdings,
            }

        # Individual Stock Fundamentals
        mcap = _safe_float(base_dict.get("总市值"))
        mcap_yi = round(mcap / 1e8, 2) if (mcap and mcap > 1e6) else quote_info.get("total_mkt_cap_yi")
        net_profit = _safe_float(base_dict.get("净利润"))
        net_profit_yi = round(net_profit / 1e8, 3) if net_profit is not None else None

        return {
            "profile_type": "STOCK",
            "industry": str(base_dict.get("所处行业") or "-"),
            "board_code": str(base_dict.get("板块编号") or "-"),
            "total_market_cap_yi": mcap_yi,
            "float_market_cap_yi": quote_info.get("float_mkt_cap_yi"),
            "pe_ttm": quote_info.get("pe_ttm"),
            "pe_dynamic": _safe_float(base_dict.get("市盈率(动)")),
            "pb": _safe_float(base_dict.get("市净率")) or quote_info.get("pb"),
            "roe_pct": _safe_float(base_dict.get("ROE")),
            "gross_margin_pct": _safe_float(base_dict.get("毛利率")),
            "net_margin_pct": _safe_float(base_dict.get("净利率")),
            "latest_net_profit_yi": net_profit_yi,
        }
