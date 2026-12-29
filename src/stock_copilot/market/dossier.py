"""Four-dimensional market intelligence collector for A-share stocks and ETFs.

Dimensions covered (100% free public feeds, zero API key required):
1. Technical & Price Trend (multi-source daily and 15m K-lines):
   MA5/10/20/60 alignment, bias%, MACD(12,26,9), RSI(14), ATR(14) stop-loss band,
   20D/60D support & resistance, 5D/20D/60D returns & alpha vs CSI 300.
2. Orderbook & Capital Flow (Tencent L1 5-level snapshot + daily capital flows + 15m tail):
   5-level bid/ask orderbook, order imbalance (委比), active buy/sell ratio (外盘/内盘),
   late-session 14:30-15:00 price/volume action, 1D & 5D main/super-large/large net inflows.
3. News & Official Announcements (EastMoney official exchange notices + `akshare` news):
   Official filings (S-tier) separated from financial media news (A-tier).
4. Fundamentals (Individual Stocks) / Fund Profile & Top Holdings (ETFs):
   Stocks: Industry, Market Cap, PE-TTM, PE-Dynamic, PB, ROE, Gross/Net Margin, Net Profit.
   ETFs: Fund Scale, IOPV & Premium/Discount%, Turnover%, Top 10 constituent stocks & weights.
"""

from __future__ import annotations

import math
import re
import time
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import akshare as ak
import numpy as np
import pandas as pd
import requests
from filelock import FileLock

from ..auth import save_private_json, workspace
from ..config import iso_date, private_dir
from .risk import (
    BENCHMARK, DailyUnavailable, SymbolMismatch, aligned_close, closed_days, daily_history, eastmoney_klines,
    eastmoney_secid, instrument_risk, is_etf, is_index,
)
from .session import CN_TZ, session_at, trading_days
from .sources import (
    is_cooling, read_cache, record_success, record_transport_failure, save_cache,
    DEFAULT_COOLDOWN_SECONDS, failure_reason, tushare_enabled, tushare_query, tushare_token,
)
from .web_search import FinancialWebSearchService

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", message=".*inplace.*")

_LIVE_SESSIONS = {"OPEN_AUCTION", "PRE_CONTINUOUS", "MORNING", "AFTERNOON", "LATE_SESSION", "CLOSE_AUCTION"}
_FINALIZED_SESSIONS = {"CLOSED", "NON_TRADING_DAY"}
_FLOW_METHODS = {"sina": "r0_net_plus_r1_net", "eastmoney": "eastmoney_main_net",
                 "tushare": "net_elg_plus_net_lg"}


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
    return "ETF" if is_etf(canonical_symbol(symbol_or_code)) else "STOCK"


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(str(val).replace(",", "").strip())
        if np.isnan(f) or np.isinf(f):
            return None
        return round(f, 4)
    except (ValueError, TypeError):
        return None


def clean_numbers(value):
    if isinstance(value, dict):
        return {k: clean_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_numbers(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _flow_verdict(main_cny: float | None) -> str | None:
    if main_cny is None:
        return None
    if main_cny > 5e6:
        return "主力明显净流入"
    if main_cny < -5e6:
        return "主力明显净流出"
    return "主力资金基本均衡"


def daily_flow(bill: pd.DataFrame, *, source: str = "eastmoney") -> dict:
    dates = [iso_date(str(day)) for day in bill["日期"]]
    calendar = trading_days()
    if (not dates or len(dates) != len(set(dates))
            or any(day.replace("-", "") not in calendar for day in dates)):
        raise ValueError("资金流日期异常")
    bill = bill.sort_values("日期")
    last = bill.iloc[-1]
    date = str(last["日期"])
    main = _safe_float(last.get("主力净流入"))
    recent = [_safe_float(n) for n in bill["主力净流入"].tail(5)] if "主力净流入" in bill else []

    def wan(key):
        amount = _safe_float(last.get(key))
        return round(amount / 10000, 2) if amount is not None else None

    return {
        "source": source,
        "date": date, "as_of_date": date, "is_intraday_realtime": False,
        "today_main_net_inflow_wan": wan("主力净流入"),
        "today_main_net_ratio_pct": _safe_float(last.get("主力净流入占比")),
        "today_super_large_net_wan": wan("超大单净流入"),
        "today_large_net_wan": wan("大单净流入"),
        "today_retail_small_net_wan": wan("小单净流入"),
        "5d_cumulative_main_net_wan": (
            round(sum(recent) / 10000, 2) if len(recent) == 5 and None not in recent else None
        ),
        "flow_verdict": _flow_verdict(main),
    }


def _eastmoney_daily_flow(symbol: str) -> dict:
    secid = eastmoney_secid(symbol)
    resp = requests.get(
        "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
        params={"secid": secid, "klt": 101, "lmt": 5, "fields1": "f1,f2,f3,f7",
                "fields2": "f51,f52,f53,f54,f55,f56,f57"}, timeout=4,
    )
    resp.raise_for_status()
    data = resp.json()["data"]
    if f"{data['market']}.{data['code']}" != secid:
        raise ValueError("资金流标的不匹配")
    rows = [row.split(",") for row in data["klines"]]
    columns = "日期 主力净流入 小单净流入 中单净流入 大单净流入 超大单净流入 主力净流入占比".split()
    return daily_flow(pd.DataFrame(rows, columns=columns))


def _sina_daily_flow(symbol: str) -> dict:
    resp = requests.get(
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_lscjfb",
        params={"page": 1, "num": 5, "sort": "opendate", "asc": 0, "daima": to_tencent_prefix_code(symbol)},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=4,
    )
    resp.raise_for_status()
    records = []
    for row in resp.json():
        elg, lg = _safe_float(row.get("r0_net")), _safe_float(row.get("r1_net"))
        main = elg + lg if None not in (elg, lg) else None
        totals = [_safe_float(row.get(k)) for k in ("r0", "r1", "r2", "r3")]
        total = sum(totals) if None not in totals and min(totals) >= 0 else 0
        records.append({
            "日期": row["opendate"], "主力净流入": main, "超大单净流入": elg, "大单净流入": lg,
            "小单净流入": row.get("r3_net"),
            "主力净流入占比": round(main / total * 100, 2) if main is not None and 0 < total and abs(main) <= total else None,
        })
    return daily_flow(pd.DataFrame(records), source="sina")


def _tushare_daily_flow(symbol: str) -> dict:
    rows = tushare_query(
        "moneyflow",
        {"ts_code": symbol, "start_date": (datetime.now(CN_TZ) - timedelta(days=20)).strftime("%Y%m%d")},
        fields="ts_code,trade_date,buy_elg_amount,sell_elg_amount,buy_lg_amount,sell_lg_amount,buy_sm_amount,sell_sm_amount",
    )
    records = []
    for row in rows:
        if row.get("ts_code") != symbol:
            raise ValueError("资金流标的不匹配")
        amounts = {}
        for key, label in (("elg", "超大单净流入"), ("lg", "大单净流入"), ("sm", "小单净流入")):
            buy, sell = (_safe_float(row.get(f"{side}_{key}_amount")) for side in ("buy", "sell"))
            amounts[label] = (buy - sell) * 10000 if None not in (buy, sell) else None
        elg, lg = amounts["超大单净流入"], amounts["大单净流入"]
        records.append({"日期": datetime.strptime(row["trade_date"], "%Y%m%d").date().isoformat(),
                        "主力净流入": elg + lg if None not in (elg, lg) else None, **amounts})
    return daily_flow(pd.DataFrame(records), source="tushare")


def _eastmoney_base(symbol):
    if is_cooling("eastmoney_push2"):
        return {}
    fields = {"f162": "市盈率(动)", "f167": "市净率", "f127": "所处行业", "f116": "总市值",
              "f198": "板块编号", "f173": "ROE", "f187": "净利率", "f186": "毛利率"}
    secid = eastmoney_secid(symbol)
    try:
        response = requests.get(
            "https://push2.eastmoney.com/api/qt/stock/get",
            params={"secid": secid, "invt": 2, "fltt": 2, "fields": ",".join(["f57", "f107", *fields])},
            timeout=4,
        )
        response.raise_for_status()
        data = response.json()["data"]
        if f"{data['f107']}.{data['f57']}" != secid:
            return {}
        row = {label: data[k] for k, label in fields.items() if data.get(k) not in (None, "", "-", "--")}
        if row:
            record_success("eastmoney_push2")
        return row
    except (OSError, ValueError, TypeError, KeyError) as exc:
        record_transport_failure("eastmoney_push2", exc)
        return {}


def _etf_holdings(code):
    resp = requests.get(
        "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNInverstPosition",
        params={"FCODE": code, "appType": "ttjj", "plat": "Iphone", "product": "EFund",
                "deviceid": "stock-copilot", "serverVersion": "6.2.8", "version": "6.2.8"},
        headers={"User-Agent": "EMProjJijin/6.2.8 (iPhone; iOS 13.6; Scale/2.00)"}, timeout=4,
    )
    resp.raise_for_status()
    data = resp.json()
    holdings = [{"code": str(row["GPDM"]), "name": str(row["GPJC"]),
                 "weight_pct": _safe_float(row.get("JZBL")), "weight_change": _safe_float(row.get("PCTNVCHG"))}
                for row in data["Datas"]["fundStocks"][:10]]
    return iso_date(data["Expansion"]), holdings


def _eastmoney_f10_fundamentals(symbol: str) -> dict[str, Any]:
    code, market = symbol.split(".")
    f10_code = f"{market}{code}"
    hdrs = {"User-Agent": "Mozilla/5.0"}
    out: dict[str, Any] = {}
    fin = requests.get(
        "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew",
        params={"type": 0, "code": f10_code}, headers=hdrs, timeout=4,
    )
    fin.raise_for_status()
    fin_rows = fin.json().get("data") or []
    if fin_rows:
        latest = max(fin_rows, key=lambda r: (str(r.get("REPORT_DATE") or ""), str(r.get("UPDATE_DATE") or "")))
        if latest.get("SECURITY_CODE") == code and latest.get("SECUCODE", symbol) == symbol:
            if latest.get("REPORT_DATE"):
                out["报告期"] = iso_date(latest["REPORT_DATE"][:10])
            roe = latest.get("ROEJQ") if latest.get("ROEJQ") is not None else latest.get("ROETB")
            if roe is not None:
                out["ROE"] = roe
            if latest.get("XSMLL") is not None:
                out["毛利率"] = latest["XSMLL"]
            if latest.get("XSJLL") is not None:
                out["净利率"] = latest["XSJLL"]
            if latest.get("PARENTNETPROFIT") is not None:
                out["净利润"] = latest["PARENTNETPROFIT"]
    try:
        surv = requests.get(
            "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax",
            params={"code": f10_code}, headers=hdrs, timeout=4,
        )
        surv.raise_for_status()
        jbzl = (surv.json().get("jbzl") or [{}])[0]
        industry = jbzl.get("EM2016") or jbzl.get("SSHY")
        if industry and jbzl.get("SECURITY_CODE") == code and jbzl.get("SECUCODE", symbol) == symbol:
            out["所处行业"] = str(industry)
    except Exception:
        pass
    return out


def _tushare_fundamentals(symbol: str) -> dict[str, Any]:
    out: dict[str, Any] = {}

    def query(api, fields, **params):
        try:
            rows = tushare_query(api, {"ts_code": symbol, **params}, fields="ts_code," + fields)
            return [row for row in rows if row.get("ts_code") == symbol]
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            return []

    basic = query("stock_basic", "industry")
    if basic and basic[0].get("industry"):
        out["所处行业"] = basic[0]["industry"]
    fina = query("fina_indicator", "end_date,ann_date,update_flag,roe_waa,roe,grossprofit_margin,netprofit_margin",
                 start_date=(datetime.now(CN_TZ) - timedelta(days=730)).strftime("%Y%m%d"))
    if not fina:
        return out

    def revision(row):
        return (row.get("end_date") or "", row.get("ann_date") or "", str(row.get("update_flag") or ""))

    latest = max(fina, key=revision)
    period = latest["end_date"]
    out.update({"报告期": datetime.strptime(period, "%Y%m%d").date().isoformat(),
                "ROE": latest.get("roe_waa") if latest.get("roe_waa") is not None else latest.get("roe"),
                "毛利率": latest.get("grossprofit_margin"),
                "净利率": latest.get("netprofit_margin")})
    # Only consolidated profit attributable to the parent is comparable with F10 PARENTNETPROFIT.
    income = query("income", "end_date,ann_date,update_flag,report_type,n_income_attr_p",
                   period=period, report_type="1")
    same_period = [r for r in income if r.get("end_date") == period and str(r.get("report_type")) == "1"]
    if same_period:
        out["净利润"] = max(same_period, key=revision).get("n_income_attr_p")
    return out


def _stock_fundamentals(symbol):
    mainland = symbol.endswith((".SH", ".SZ", ".BJ"))
    sources = []
    if mainland and not is_index(symbol) and tushare_enabled():
        sources.append(("tushare", _tushare_fundamentals))
    sources.append(("eastmoney_push2", _eastmoney_base))
    if mainland and not is_index(symbol):
        sources.append(("eastmoney_f10", _eastmoney_f10_fundamentals))

    values, source = {}, None
    for name, fetch in sources:
        if name == "eastmoney_push2" and values:
            continue
        try:
            data = fetch(symbol)
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError):
            continue
        if name == "eastmoney_f10" and source == "eastmoney_push2" and data.get("报告期"):
            # Undated snapshot ratios may belong to a different quarter.
            for ratio in ("ROE", "毛利率", "净利率"):
                values.pop(ratio, None)
            source = name
        for key, value in data.items():
            if key in values or value is None or str(value).strip() in ("", "-", "--", "nan", "<NA>"):
                continue
            if key not in ("所处行业", "板块编号", "报告期"):
                if _safe_float(value) is None:
                    continue
                if values.get("报告期") and data.get("报告期") != values["报告期"]:
                    continue
            values[key] = value
            source = source or name
        required = {"所处行业", "ROE", "净利率", "净利润"}
        if "银行" not in str(values.get("所处行业", "")):
            required.add("毛利率")
        if required <= values.keys():
            break
    return values, source


def _fill_historical_fields(path, fields, started):
    degraded = {}
    fields["degraded_fields"] = degraded
    now = datetime.now(CN_TZ).isoformat(timespec="seconds")
    try:
        with FileLock(str(path) + ".lock", timeout=1):
            saved = read_cache(path)
            for field in ("industry", "board_code", "roe_pct", "gross_margin_pct", "net_margin_pct",
                          "latest_net_profit_yi"):
                previous = saved.get(field)
                if not isinstance(previous, dict):
                    previous = {}
                # Older builds mixed adjusted and parent profit in the same cache field.
                if field == "latest_net_profit_yi" and not previous.get("started_ns"):
                    previous = {}
                if field == "gross_margin_pct" and "银行" in str(fields["industry"]):
                    fields[field] = None
                    continue
                if fields[field] is None:
                    fields[field] = previous.get("value")
                    degraded[field] = previous.get("fetched_at")
                elif previous.get("started_ns", 0) <= started:
                    saved[field] = {"value": fields[field], "fetched_at": now, "started_ns": started}
            save_private_json(path, saved)
    except (OSError, TypeError, ValueError):
        pass


def minute_bars(symbol):
    response = requests.get(
        "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
        params={"symbol": to_tencent_prefix_code(symbol), "scale": 1, "ma": "no", "datalen": 500},
        timeout=1.5,
    )
    response.raise_for_status()
    return response.json()


def validated_minutes(rows, day):
    bars = []
    for row in rows:
        stamp = row["day"]
        if stamp[:10] != day or not ("09:30" < stamp[11:16] <= "11:30" or "13:00" < stamp[11:16] <= "15:00"):
            continue
        parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        if parsed.strftime("%Y-%m-%d %H:%M:00") != stamp or (bars and stamp <= bars[-1]["day"]):
            raise ValueError("分钟线非整分、重复或乱序")
        bar = {field: float(row[field]) for field in ("open", "high", "low", "close", "volume", "amount")}
        if not all(math.isfinite(v) and v >= 0 for v in bar.values()) or not (
            0 < bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]
        ):
            raise ValueError("分钟线数据异常")
        bars.append({"day": stamp, **bar})
    if not bars:
        return bars, False
    last = bars[-1]
    stamp = datetime.fromisoformat(last["day"])
    minutes = stamp.hour * 60 + stamp.minute
    expected = minutes - 570 if minutes <= 690 else minutes - 660
    # Some providers combine the entire closing auction into the 15:00 bar.
    complete = len(bars) == expected or (
        minutes == 900 and len(bars) == 238 and bars[-2]["day"][11:16] == "14:57"
    )
    return bars, complete


def late_session(symbol: str, now: datetime) -> dict:
    phase = session_at(now)
    day = now.date().isoformat()
    if phase in ("LATE_SESSION", "CLOSE_AUCTION"):
        return {"date": day, "status": "in_progress"}
    if phase != "CLOSED":
        return {"date": day, "status": "not_in_late_session"}
    incomplete = {"date": day, "status": "incomplete"}
    try:
        if is_cooling("eastmoney_push2his"):
            raise RuntimeError("push2his cooling")
        source = "eastmoney_15m"
        frame = eastmoney_klines(canonical_symbol(symbol), day, interval=15, adjustment=0)
        bars = frame.set_index(frame["日期"].astype(str).str.slice(0, 16))
        expected = [f"{day} {minute // 60:02}:{minute % 60:02}"
                    for start in (570, 780) for minute in range(start + 15, start + 121, 15)]
        bars = bars.loc[expected]
        amounts = [_safe_float(v) for v in bars["成交额"]]
        start = _safe_float(bars["开盘"].iloc[-2])
        end = _safe_float(bars["收盘"].iloc[-1])
        if (len(bars) != 16 or not start or not end or min(start, end) <= 0
                or None in amounts or min(amounts) < 0 or sum(amounts) <= 0):
            raise ValueError("15 分钟线不完整")
        tail_amount = sum(amounts[-2:])
        record_success("eastmoney_push2his")
    except SymbolMismatch as exc:
        return {**incomplete, "error": str(exc)}
    except Exception as exc:
        record_transport_failure("eastmoney_push2his", exc)
        source = "sina_1m"
        if not canonical_symbol(symbol).endswith((".SH", ".SZ", ".BJ")):
            return incomplete
        try:
            minutes, complete = validated_minutes(minute_bars(symbol), day)
            if not complete or minutes[-1]["day"][11:16] != "15:00":
                return incomplete
            tail = [bar for bar in minutes if bar["day"][11:16] > "14:30"]
            start, end = tail[0]["open"], tail[-1]["close"]
            amounts = [bar["amount"] for bar in minutes]
            tail_amount = sum(bar["amount"] for bar in tail)
        except Exception:
            return incomplete
    if sum(amounts) <= 0 or tail_amount <= 0:
        return incomplete
    change = round((end / start - 1) * 100, 2)
    share = round(tail_amount / sum(amounts) * 100, 2)
    tag = "尾盘平稳"
    if abs(change) >= 0.6 and share >= 15:
        tag = "尾盘放量抢筹拉升" if change > 0 else "尾盘放量跳水出货"
    return {
        "date": day, "status": "complete", "source": source, "change_1430_to_1500_pct": change,
        "amount_share_of_day_pct": share, "volume_share_of_day_pct": share, "behavior_tag": tag,
    }


def _fresh_quote(quote, now, ttl):
    try:
        stamp = datetime.fromisoformat(quote["as_of"])
        return 0 <= (now - stamp).total_seconds() <= ttl and session_at(stamp) == session_at(now)
    except (TypeError, ValueError, KeyError):
        return False


def _flow_reusable(flow, now):
    if not isinstance(flow, dict) or "is_fallback" not in flow:
        return False
    if not flow["is_fallback"]:
        return True
    try:
        age = (now - datetime.fromisoformat(flow["fetched_at"])).total_seconds()
        return 0 <= age < DEFAULT_COOLDOWN_SECONDS
    except (TypeError, ValueError, KeyError):
        return False


def _flow_current(flow, day):
    return (isinstance(flow, dict) and "error" not in flow and flow.get("as_of_date") == day
            and _safe_float(flow.get("today_main_net_inflow_wan")) is not None)


class MarketDossierService:
    """Fetches and caches 4D market intelligence packets for stocks and ETFs."""

    def __init__(self, cache_ttl_seconds: int = 1800, *, public_cache_dir: Path | None = None):
        if public_cache_dir is None:
            self.cache_dir = private_dir(workspace().root) / "market_cache"
            self.cache_dir.mkdir(exist_ok=True)
            self.web_search = FinancialWebSearchService()
        else:
            self.cache_dir = private_dir(public_cache_dir)
            self.web_search = None
        self.cache_ttl_seconds = cache_ttl_seconds
        self._csi300_cache: tuple[str, pd.DataFrame] | None = None

    def _cache_path(self, symbol: str, include_web_search: bool = False, *, now=None) -> Path:
        now = now or datetime.now(CN_TZ)
        date_tag = f"{now:%Y%m%d}_{session_at(now)}"
        suffix = "_ws" if include_web_search else ""
        return self.cache_dir / f"{symbol}_{date_tag}{suffix}_v4.json"

    def _cold_cache_current(self, symbol, asset_type, packet):
        # A packet assembled near a component's expiry must not extend its lifetime.
        components = [(f"cold_fund_{symbol}.json", 86400), (f"cold_news_{asset_type}_{symbol}.json", 1800)]
        if asset_type == "STOCK":
            components.append((f"cold_news_ann_{symbol}.json", 1800))
        try:
            packed = packet.stat().st_mtime
            now = time.time()
            for name, ttl in components:
                modified = (self.cache_dir / name).stat().st_mtime
                if modified > packed or now - modified > ttl:
                    return False
            return True
        except OSError:
            return False

    def build_dossier(
        self,
        symbol_or_code: str,
        force_refresh: bool = False,
        include_web_search: bool = False,
    ) -> dict[str, Any]:
        """Collect complete 4D intelligence packet for a single stock or ETF."""
        if include_web_search and self.web_search is None:
            raise ValueError("公开行情不使用个人搜索服务")
        started = time.time_ns()
        now = datetime.now(CN_TZ)
        symbol = canonical_symbol(symbol_or_code)
        code = normalize_code6(symbol)
        asset_type = classify_asset_type(symbol)
        phase = session_at(now)
        cache_file = self._cache_path(symbol, include_web_search, now=now)
        live = phase in _LIVE_SESSIONS
        ttl = min(self.cache_ttl_seconds, 15) if live else self.cache_ttl_seconds
        if not force_refresh:
            saved = read_cache(cache_file, ttl)
            stamp = saved.pop("_started_ns", None)
            if saved and isinstance(stamp, int) and 0 <= started - stamp <= ttl * 10**9:
                cached_flow = saved.get("2_orderbook_and_capital_flow", {}).get("main_capital_flow", {})
                if ((not cached_flow.get("is_fallback") or _flow_reusable(cached_flow, now))
                        and (not live or _fresh_quote(saved.get("quote", {}), now, ttl))
                        and self._cold_cache_current(symbol, asset_type, cache_file)):
                    return clean_numbers(saved)

        try:
            quote_orderbook = self._fetch_tencent_orderbook_and_quote(symbol, asset_type)
        except (ValueError, OverflowError, requests.RequestException):
            quote_orderbook = {"error": "盘口格式异常"}
        technicals = self._fetch_technicals(symbol, use_cache=not force_refresh, now=now)
        sec_name = quote_orderbook.get("name") or technicals.get("name") or code
        capital_flow = self._fetch_capital_flow_and_late_session(symbol, force_refresh=force_refresh, now=now)
        news_catalysts = self._fetch_news_and_announcements(
            symbol, asset_type, sec_name=sec_name, include_web_search=include_web_search, force_refresh=force_refresh
        )
        fundamentals = self._fetch_fundamentals_or_etf_profile(
            symbol, asset_type, quote_orderbook, force_refresh=force_refresh
        )

        dossier: dict[str, Any] = {
            "symbol": symbol,
            "code": code,
            "name": quote_orderbook.get("name") or technicals.get("name") or code,
            "asset_type": asset_type,
            "generated_at": datetime.now(tz=CN_TZ).isoformat(timespec="seconds"),
            "session": phase,
            "1_price_and_technicals": technicals,
            "quote": {k: quote_orderbook.get(k) for k in ("price", "prev_close", "as_of", "error")},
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

        dossier = clean_numbers(dossier)
        finished = datetime.now(CN_TZ)
        if session_at(finished) != phase or finished.date() != now.date():
            dossier["session_changed"] = True
            dossier["quote"]["fresh"] = False
            return dossier
        if live and not _fresh_quote(dossier["quote"], finished, ttl):
            dossier["quote"]["fresh"] = False
            return dossier
        if phase in _FINALIZED_SESSIONS:
            dates = closed_days(now)
            quote_time = dossier["quote"].get("as_of") or ""
            if not dates or quote_time[:10] != dates[-1] or quote_time[11:16] < "15:00":
                dossier["quote"]["fresh"] = False
                return dossier
            if (technicals.get("latest_trade_date") != dates[-1]
                    or not _flow_current(capital_flow.get("capital_flow"), dates[-1])
                    or capital_flow["late_session_30m"]["status"] == "incomplete"):
                return dossier
        if (symbol.endswith(".HK") or technicals.get("error") or technicals.get("incomplete")
                or news_catalysts.get("unavailable") or quote_orderbook.get("error") or phase == "CALENDAR_UNKNOWN"
                or set(fundamentals.get("degraded_fields", {})) - {"board_code"}
                or (asset_type == "ETF" and not fundamentals.get("top10_constituent_stocks"))):
            return dossier
        save_cache(cache_file, dossier, started)
        return dossier

    def _get_csi300_history(self, as_of: str, *, use_cache: bool = True, now=None) -> pd.DataFrame | None:
        cached = self._csi300_cache
        if use_cache and as_of and cached is not None and cached[0] == as_of:
            return cached[1]
        try:
            beg = ((now or datetime.now(CN_TZ)) - timedelta(days=160)).strftime("%Y%m%d")
            df = daily_history(BENCHMARK, beg, use_cache=use_cache, cache_dir=self.cache_dir, now=now)
            if df is not None and not df.empty:
                if df["日期"].iloc[-1] == as_of and not df.attrs.get("incomplete"):
                    self._csi300_cache = (as_of, df)
                return df
        except SymbolMismatch:
            raise
        except Exception:
            return None
        return None

    def _fetch_technicals(self, symbol: str, *, use_cache: bool = True, now=None) -> dict[str, Any]:
        code = normalize_code6(symbol)
        days = closed_days(now)[-81:]
        beg = ((now or datetime.now(CN_TZ)) - timedelta(days=160)).strftime("%Y%m%d")
        try:
            df = daily_history(symbol, beg, use_cache=use_cache, cache_dir=self.cache_dir, now=now)
        except SymbolMismatch as exc:
            return {"error": str(exc)}
        except DailyUnavailable as exc:
            return {"error": str(exc), "source_errors": exc.errors}
        except Exception as exc:
            return {"error": "日线拉取失败或数据格式异常", "reason": failure_reason(exc)}

        if df is None or df.empty:
            return {"error": "未获取到历史日线数据"}

        raw_daily = df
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
        try:
            csi = self._get_csi300_history(days[-1] if days else "", use_cache=use_cache, now=now)
        except SymbolMismatch as exc:
            return {"error": str(exc)}
        dates = df["日期"].astype(str).tail(21).tolist()
        if (ret_20d is not None and csi is not None and "日期" in csi
                and dates == csi["日期"].astype(str).tail(21).tolist()):
            ref = aligned_close(csi, dates)
            if ref.notna().all() and aligned_close(raw_daily, dates).notna().all():
                alpha_20d = round(ret_20d - float(ref.iloc[-1] / ref.iloc[0] - 1) * 100, 2)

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
            "source": raw_daily.attrs.get("source"),
            "adjustment_basis": raw_daily.attrs.get("adjustment_basis"),
            "source_errors": raw_daily.attrs.get("source_errors", {}),
            **({"incomplete": True} if raw_daily.attrs.get("incomplete") or csi is None
               or csi.attrs.get("incomplete") or csi.empty or not days
               or df["日期"].iloc[-1] != days[-1] or csi["日期"].iloc[-1] != days[-1] else {}),
            "close": round(last_price, 4),
            "today_change_pct": _safe_float(df["涨跌幅"].iloc[-1]),
            "return_5d_pct": ret_5d,
            "return_20d_pct": ret_20d,
            "return_60d_pct": ret_60d,
            "alpha_vs_csi300_20d_pct": alpha_20d,
            "risk": instrument_risk(symbol, raw_daily, csi, days),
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
        return self.batch_quotes([symbol]).get(symbol, {"error": "盘口快照缺失"})

    @staticmethod
    def batch_quotes(symbols: list[str]) -> dict:
        codes = {to_tencent_prefix_code(s): s for s in symbols if s.endswith((".SH", ".SZ", ".BJ"))}
        if not codes:
            return {}
        resp = requests.get("https://qt.gtimg.cn/q=" + ",".join(codes), timeout=1.8)
        resp.raise_for_status()
        result = {}
        for tx, text in re.findall(r'v_([a-z]+[0-9]+)="([^"]*)"', resp.content.decode("gb18030", errors="replace")):
            fields = text.split("~")
            if tx not in codes or len(fields) < 50 or fields[2] != tx[2:]:
                continue
            symbol = codes[tx]
            try:
                result[symbol] = MarketDossierService._parse_quote(fields, classify_asset_type(symbol))
            except (ValueError, OverflowError):
                continue
        return result

    @staticmethod
    def _parse_quote(f: list[str], asset_type: str) -> dict:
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
            round(((total_bid_lots - total_ask_lots) / denom_ob) * 100, 2) if denom_ob > 0 else None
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
            "as_of": datetime.strptime(f[30], "%Y%m%d%H%M%S").replace(tzinfo=CN_TZ).isoformat(),
            "change_pct": _safe_float(f[32]),
            "volume_lots": _safe_float(f[6]),
            "high": _safe_float(f[33]),
            "low": _safe_float(f[34]),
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

    def _fetch_capital_flow_and_late_session(
        self, symbol: str, *, force_refresh: bool = False, now=None
    ) -> dict[str, Any]:
        started = time.time_ns()
        now = now or datetime.now(CN_TZ)
        sym = canonical_symbol(symbol)
        day = now.date().isoformat()
        phase = session_at(now)
        dates = closed_days(now)
        cutoff = dates[-1] if dates else None
        warm_path = self.cache_dir / f"warm_flow_{sym}.json"
        saved = read_cache(warm_path) if phase == "CLOSED" else {}
        previous = saved.get("capital_flow")
        late = saved.get("late_session_30m")
        prior = previous.get("source") if isinstance(previous, dict) else None
        old_start = saved.get("_started_ns")
        # Preserve a pre-upgrade closing observation before a fallback can replace it.
        if (isinstance(prior, str) and prior in _FLOW_METHODS and "methodology" not in previous and isinstance(old_start, int)
                and 0 < old_start <= started and _flow_current(previous, previous.get("as_of_date"))
                and previous.get("as_of_date")):
            archived = {**previous, "unit": "wan_cny", "methodology": _FLOW_METHODS[prior],
                        "fetched_at": datetime.fromtimestamp(old_start / 1e9, CN_TZ).isoformat(timespec="seconds")}
            save_cache(self.cache_dir / f"flow_{prior}_{sym}.json", archived, old_start)
        if (not force_refresh and saved.get("_started_ns") and _flow_current(previous, day)
                and _flow_reusable(previous, now) and isinstance(late, dict)
                and late.get("status") == "complete" and late.get("date") == day):
            return {"capital_flow": previous, "late_session_30m": late}

        feeds, errors = [], {}
        primary = "eastmoney"
        if sym.endswith((".SH", ".SZ", ".BJ")):
            if not is_etf(sym) and not is_index(sym) and tushare_token():
                primary = "tushare"
                if is_cooling("tushare"):
                    errors[primary] = "cooldown"
                else:
                    feeds.append((primary, _tushare_daily_flow))
            if is_cooling("eastmoney_push2his"):
                errors["eastmoney"] = "cooldown"
            else:
                feeds.append(("eastmoney", _eastmoney_daily_flow))
            feeds.append(("sina", _sina_daily_flow))
        flow = {"error": "日度资金流缺失", "is_intraday_realtime": False}
        for name, fetch in feeds:
            try:
                candidate = fetch(sym)
                stamp = candidate["as_of_date"]
                if stamp > day or not _flow_current(candidate, stamp):
                    errors[name] = "invalid_data"
                    continue
                if name == "eastmoney":
                    record_success("eastmoney_push2his")
                if stamp > flow.get("as_of_date", ""):
                    flow = {**candidate, "source": name, "unit": "wan_cny", "methodology": _FLOW_METHODS[name],
                            "is_fallback": name != primary, "cross_source_comparable": False,
                            "fetched_at": now.isoformat(timespec="seconds")}
                if not cutoff or stamp >= cutoff:
                    break
                errors[name] = "stale"
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
                errors[name] = failure_reason(exc)
                if name == "eastmoney":
                    record_transport_failure("eastmoney_push2his", exc)

        flow["source_errors"] = errors
        if "source" in flow:
            flow["source_changed"] = bool(prior and prior != flow["source"])
            if flow["is_fallback"] or flow["source_changed"]:
                flow["note"] = "仅供参考，资金流统计口径随来源变化，不宜跨源比较方向或累计。"
            if phase == "CLOSED" and _flow_current(flow, day):
                save_cache(self.cache_dir / f"flow_{flow['source']}_{sym}.json", flow, started)

        late = late_session(sym, now)
        result = {"capital_flow": flow, "late_session_30m": late}
        if (phase == "CLOSED" and _flow_current(flow, day)
                and late.get("status") == "complete" and late.get("date") == day):
            save_cache(warm_path, result, started)
        return result

    def _fetch_news_and_announcements(
        self,
        symbol: str,
        asset_type: str,
        sec_name: str = "",
        include_web_search: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        started = time.time_ns()
        code = normalize_code6(symbol)
        unavailable = []
        news_cache = self.cache_dir / f"cold_news_{asset_type}_{canonical_symbol(symbol)}.json"
        ann_cache = news_cache.with_name(f"cold_news_ann_{canonical_symbol(symbol)}.json")
        announcements = None if force_refresh else read_cache(ann_cache, 1800).get("items")
        news_items = None if force_refresh else read_cache(news_cache, 1800).get("items")
        if asset_type != "STOCK":
            announcements = []
        elif not isinstance(announcements, list):
            try:
                resp = requests.get(
                    "https://np-anotice-stock.eastmoney.com/api/security/ann",
                    params={"sr": -1, "page_size": 6, "page_index": 1, "ann_type": "A", "stock_list": code},
                    headers={"User-Agent": "Mozilla/5.0"}, timeout=4,
                )
                resp.raise_for_status()
                items = resp.json()["data"]["list"]
                announcements = [{"date": str(it["notice_date"])[:10], "title": str(it["title"]).strip()}
                                 for it in items[:6]]
                save_cache(ann_cache, {"items": announcements}, started)
            except Exception:
                announcements = []
                unavailable.append("official_announcements")
        if not isinstance(news_items, list):
            try:
                df_news = ak.stock_news_em(symbol=code)
                news_items = [
                    {"published_at": str(row.get("发布时间", "")), "source": str(row.get("文章来源", "")),
                     "title": str(row["新闻标题"]).strip(), "snippet": str(row.get("新闻内容", "")).strip()[:140]}
                    for _, row in df_news.head(6).iterrows()
                ]
                save_cache(news_cache, {"items": news_items}, started)
            except Exception:
                news_items = []
                unavailable.append("recent_media_news")

        web_search_intel: dict[str, Any] | None = None
        if include_web_search:
            clean_theme = sec_name.replace("ETF", " ").replace("华泰柏瑞", "").replace("嘉实", "").replace("华夏", "").replace("万家", "").replace("建信", "").strip()
            q = (
                f"{clean_theme} 行业催化 政策 景气度 最新消息"
                if asset_type == "ETF"
                else f"{sec_name} {code} 最新公告 研报 业绩 催化"
            )
            web_search_intel = self.web_search.search(q, days=7, max_results=5)
            if asset_type == "STOCK" and web_search_intel.get("provider") == "bocha":
                hits = [r for r in web_search_intel["results"]
                        if any(term and term in (r["title"] + r["summary"]) for term in (sec_name, code))]
                web_search_intel.update(results=hits, count=len(hits))

        return {
            **({"unavailable": unavailable} if unavailable else {}),
            "official_announcements": announcements,
            "recent_media_news": news_items,
            "enhanced_web_search": web_search_intel,
            "note": (
                "S级官方公告权重高于媒体新闻；如需针对特定异动、赛道政策或研报原文做深度追查，"
                "请按需调用 `copilot_web_search`（博查/DeepSeek双引擎，带6h缓存保护额度）与 `copilot_fetch_url`。"
            ),
        }

    def _fetch_fundamentals_or_etf_profile(
        self, symbol: str, asset_type: str, quote_info: dict[str, Any], *, force_refresh: bool = False
    ) -> dict[str, Any]:
        started = time.time_ns()
        sym = canonical_symbol(symbol)
        cold_path = self.cache_dir / f"cold_fund_{sym}.json"
        cold = read_cache(cold_path, 21600 if force_refresh else 86400)
        if not cold.get("_started_ns"):
            cold = {}
        if asset_type == "ETF":
            holdings = cold.get("top10_constituent_stocks")
            report_date = cold.get("top10_holdings_report_date", "")
            if not holdings:
                try:
                    report_date, holdings = _etf_holdings(normalize_code6(sym))
                    if holdings and all(r["code"] and r["name"] and r["weight_pct"] is not None for r in holdings):
                        save_cache(cold_path, {"top10_holdings_report_date": report_date,
                                               "top10_constituent_stocks": holdings}, started)
                except (OSError, TypeError, ValueError, KeyError, AttributeError, IndexError):
                    holdings = []
            scale = quote_info.get("total_mkt_cap_yi")
            if scale is None:
                raw = _safe_float(_eastmoney_base(sym).get("总市值"))
                if raw and raw > 1e6:
                    scale = round(raw / 1e8, 2)
            return {"profile_type": "ETF", "fund_scale_yi": scale, "iopv_estimate": quote_info.get("iopv"),
                    "premium_discount_pct": quote_info.get("etf_premium_discount_pct"),
                    "top10_holdings_report_date": report_date, "top10_constituent_stocks": holdings}

        fields = cold.get("fields") if cold.get("complete") else None
        raw = {}
        if not isinstance(fields, dict):
            raw, source = _stock_fundamentals(sym)
            profit = _safe_float(raw.get("净利润"))
            fields = {
                "source": source, "industry": raw.get("所处行业"), "board_code": raw.get("板块编号"),
                "roe_pct": _safe_float(raw.get("ROE")), "gross_margin_pct": _safe_float(raw.get("毛利率")),
                "net_margin_pct": _safe_float(raw.get("净利率")),
                "latest_net_profit_yi": round(profit / 1e8, 3) if profit is not None else None,
            }
            core = ("industry", "roe_pct", "net_margin_pct", "latest_net_profit_yi")
            if "银行" not in str(fields["industry"]):
                core += ("gross_margin_pct",)
            complete = all(fields[k] is not None for k in core)
            _fill_historical_fields(self.cache_dir / f"base_{sym}.json", fields, started)
            if complete:
                save_cache(cold_path, {"complete": True, "fields": fields}, started)

        mcap = quote_info.get("total_mkt_cap_yi")
        raw_cap = _safe_float(raw.get("总市值"))
        if mcap is None and raw_cap and raw_cap > 1e6:
            mcap = round(raw_cap / 1e8, 2)
        pb = quote_info.get("pb")
        return {
            "profile_type": "STOCK", **fields,
            "total_market_cap_yi": mcap, "float_market_cap_yi": quote_info.get("float_mkt_cap_yi"),
            "pe_ttm": quote_info.get("pe_ttm"), "pe_dynamic": _safe_float(raw.get("市盈率(动)")),
            "pb": pb if pb is not None else _safe_float(raw.get("市净率")),
        }
