"""Validate watch plans and evaluate conditions without I/O."""

import math
import operator
import re
from datetime import datetime, timedelta

from ..market.dossier import canonical_symbol
from ..market.session import CN_TZ

RESULTS = frozenset({"CONFIRMED", "WAIT", "INSUFFICIENT_DATA", "INVALIDATED"})
_UNITS = {
    "quote.price": "price", "quote.change_pct": "pct", "quote.etf_premium_discount_pct": "pct",
    "minute.vwap": "price", "minute.volume_5m_vs_prior": "ratio",
    "minute.change_5m_pct": "pct", "minute.change_15m_pct": "pct", "minute.change_30m_pct": "pct",
    "levels.high": "price", "levels.low": "price", "bar.close": "price", "bar.vwap": "price",
}
_COMPARE = {"lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge,
            "eq": operator.eq, "between": lambda value, low, high: low <= value <= high}
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("需要非空字符串")
    return value


def _keys(obj, required, optional=()):
    if not isinstance(obj, dict) or not required <= obj.keys() or obj.keys() - required - set(optional):
        raise ValueError(f"必填字段 {sorted(required)}，可选字段 {sorted(optional)}")


def fields(condition, *, bar=False, depth=0) -> set[str]:
    """Validate an expression and collect all source fields, including thresholds."""
    if depth > 32 or not isinstance(condition, dict) or len(condition) != 1:
        raise ValueError("条件层级过深或未指定唯一运算")
    op, args = next(iter(condition.items()))
    if op == "not":
        return fields(args, bar=bar, depth=depth + 1)
    if not isinstance(args, list) or not args:
        raise ValueError("运算参数必须是非空列表")
    if op in ("all", "any"):
        return {name for arg in args for name in fields(arg, bar=bar, depth=depth + 1)}
    if op == "time_in" and not bar:
        for span in args:
            if (not isinstance(span, list) or len(span) != 2
                    or not all(_CLOCK.fullmatch(_text(t)) for t in span) or span[0] >= span[1]):
                raise ValueError("time_in 需要升序的 HH:MM 区间")
        return set()
    if op == "consecutive_1m" and not bar:
        if len(args) != 2 or type(args[0]) is not int or not 1 <= args[0] <= 120:
            raise ValueError("连续分钟数须为 1 至 120 的整数")
        return fields(args[1], bar=True, depth=depth + 1)
    if op not in _COMPARE or len(args) != (3 if op == "between" else 2):
        raise ValueError("未知运算或比较参数数量不符")
    names = set()
    for i, arg in enumerate(args):
        if i and _number(arg):
            continue
        if not isinstance(arg, str) or arg not in _UNITS or arg.startswith("bar.") != bar:
            raise ValueError("字段不可用或比较值不是有限数")
        if _UNITS[arg] != _UNITS[args[0]]:
            raise ValueError("字段单位不一致")
        names.add(arg)
    if op == "between" and all(_number(v) for v in args[1:]) and args[1] > args[2]:
        raise ValueError("between 下限不能大于上限")
    return names


def feeds(names):
    return {"minute" if name.startswith("bar.") else name.split(".")[0] for name in names}


def _time_only(condition, expected=True):
    """Can a clock predicate alone establish this result without market evidence?"""
    op, args = next(iter(condition.items()))
    if op == "not":
        return _time_only(args, not expected)
    if op in ("all", "any"):
        combine = all if (op == "all") == expected else any
        return combine(_time_only(arg, expected) for arg in args)
    return op == "time_in"


def _timestamp(value):
    dt = datetime.fromisoformat(_text(value))
    if dt.tzinfo is None:
        raise ValueError("计划时间必须带时区")
    try:
        return dt.astimezone(CN_TZ)
    except OverflowError as exc:
        raise ValueError("计划时间超出范围") from exc


def validate_plan(plan: dict) -> dict:
    _keys(plan, {"symbol", "valid_from", "valid_until", "initial", "states"}, {"guards", "summary", "turn_id"})
    for key in ("summary", "turn_id"):
        if key in plan:
            _text(plan[key])
    symbol = canonical_symbol(_text(plan["symbol"]))
    if not symbol.endswith((".SH", ".SZ", ".BJ")):
        raise ValueError("盯盘仅支持沪深北市场")
    start, end = _timestamp(plan["valid_from"]), _timestamp(plan["valid_until"])
    if end <= start:
        raise ValueError("计划有效期无效")
    states, initial = plan["states"], _text(plan["initial"])
    if not isinstance(states, dict) or initial not in states:
        raise ValueError("缺少初始阶段")
    for name, state in states.items():
        _text(name)
        if not isinstance(state, dict):
            raise ValueError("阶段必须是对象")

    def target(edge, required, allowed=()):
        _keys(edge, required | {"to"}, {"notify"} if allowed else ())
        dest = _text(edge["to"])
        if dest not in states:
            raise ValueError("跳转目标不存在")
        if "notify" in edge:
            if edge["notify"] not in allowed or "question" in states[dest]:
                raise ValueError("通知类型不允许或与复核请求冲突")
        return dest

    def transitions(edges, allowed):
        if not isinstance(edges, list):
            raise ValueError("跳转规则必须按顺序排列")
        targets = set()
        for edge in edges:
            targets.add(target(edge, {"when"}, allowed))
            fields(edge["when"])
            if "notify" in edge and _time_only(edge["when"]):
                raise ValueError("纯计时条件不能直接通知")
        return targets

    guards = transitions(plan.get("guards", []), ("risk",))
    max_seconds = (datetime.max.replace(tzinfo=CN_TZ) - end) // timedelta(seconds=1)
    graph = {}
    for name, state in states.items():
        if state.get("terminal") is True:
            _keys(state, {"terminal"})
            graph[name] = set()
            continue
        if "question" in state:
            _keys(state, {"question", "on_result", "timeout"})
            _text(state["question"])
            _keys(state["on_result"], RESULTS)
            targets = {target(edge, set(), ("opportunity",) if result == "CONFIRMED" else ())
                       for result, edge in state["on_result"].items()}
        else:
            _keys(state, set(), {"transitions", "timeout"})
            targets = transitions(state.get("transitions", []), ("opportunity", "risk"))
        if "timeout" in state:
            timeout = state["timeout"]
            targets.add(target(timeout, {"seconds"}))
            seconds = timeout["seconds"]
            if type(seconds) is not int or not 0 < seconds <= max_seconds:
                raise ValueError("超时秒数须为有效正整数")
        if not targets:
            raise ValueError("非结束阶段需要跳转或超时出口")
        graph[name] = targets

    pending = {initial}
    if graph[initial]:
        pending.update(guards)
    while pending:
        targets = graph.pop(pending.pop())
        pending.update(targets & graph.keys())
    if graph:
        raise ValueError(f"存在无法到达的阶段 {sorted(graph)}")
    return {**plan, "symbol": symbol, "valid_from": start.isoformat(), "valid_until": end.isoformat(),
            "guards": plan.get("guards", [])}


def _compare(op, args, row):
    values, references = [], {}
    for arg in args:
        if not isinstance(arg, str):
            values.append(arg)
            continue
        source, key = arg.split(".")
        data = row.get(source) or {}
        stamp = data.get("day" if source == "bar" else "as_of")
        if not stamp or data.get("fresh", source in ("levels", "bar")) is not True:
            return None, []
        value = data.get(key)
        if (not _number(value) or (_UNITS[arg] == "price" and value <= 0)
                or (_UNITS[arg] == "ratio" and value < 0)):
            return None, []
        if values:
            references[arg] = stamp
        else:
            as_of = stamp
        values.append(value)
    if op == "between" and values[1] > values[2]:
        return None, []
    fact = {"field": args[0], "value": values[0], "as_of": as_of,
            "required": values[1:] if op == "between" else values[1]}
    if references:
        fact["references"] = references
    return _COMPARE[op](*values), [fact]


def _consecutive(count, condition, row, now, since):
    minute, bars = row.get("minute") or {}, row.get("bars") or []
    if minute.get("fresh") is not True or len(bars) < count:
        return None, []
    try:
        end = _timestamp(minute.get("as_of"))
    except ValueError:
        return None, []
    if end > now or end - timedelta(minutes=count) < since:
        return None, []
    streak = 0
    for i, bar in enumerate(bars[-count:]):
        stamp = end - timedelta(minutes=count - i - 1)
        if bar.get("day") != stamp.strftime("%Y-%m-%d %H:%M:%S"):
            return None, []
        match, _ = check(condition, {"bar": bar}, now, since)
        if match is None:
            return None, []
        streak = streak + 1 if match else 0
    return streak == count, [{"field": "consecutive_1m", "value": streak, "required": count,
                              "as_of": end.isoformat()}]


def check(condition, row, now, since) -> tuple[bool | None, list[dict]]:
    """Evaluate a validated condition. Unknown data never establishes a match."""
    op, args = next(iter(condition.items()))
    if op == "not":
        value, evidence = check(args, row, now, since)
        return (None if value is None else not value), evidence
    if op in ("all", "any"):
        decisive = op == "any"
        children = [check(child, row, now, since) for child in args]
        # Keep all decisive branches: the first can be cached while another is new.
        if any(value is decisive for value, _ in children):
            return decisive, [fact for value, facts in children if value is decisive for fact in facts]
        if any(value is None for value, _ in children):
            return None, []
        return not decisive, [fact for _, facts in children for fact in facts]
    if op == "time_in":
        clock = now.astimezone(CN_TZ).strftime("%H:%M")
        return any(start <= clock < end for start, end in args), []
    if op == "consecutive_1m":
        return _consecutive(*args, row, now, since)
    return _compare(op, args, row)
