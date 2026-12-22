"""Advance one persisted watch plan by at most one transition per observation."""

from datetime import datetime, timedelta
from secrets import token_hex

from ..market.pulse import LIVE
from ..market.session import session_at
from .rules import check, feeds, fields


def initial(plan, now):
    start = max(now, datetime.fromisoformat(plan["valid_from"])).isoformat()
    status = "completed" if plan["states"][plan["initial"]].get("terminal") else "active"
    return {"state": plan["initial"], "status": status, "entered_at": start,
            "step": 0, "seen": {}, "latched_guards": [], "pending": None}


def needed(plan, progress, result=None):
    state = plan["states"][progress["state"]]
    rules = [edge["when"] for edge in plan.get("guards", []) + state.get("transitions", [])]
    if result == "CONFIRMED" and progress.get("source"):
        rules.append(progress["source"]["when"])
    return set().union(*(fields(rule) for rule in rules))


def _deadline(plan, now, seconds):
    end = now.replace(hour=11, minute=30) if now.hour < 12 else now.replace(hour=14, minute=57)
    return min(datetime.fromisoformat(plan["valid_until"]), end.replace(second=0, microsecond=0),
               now + timedelta(seconds=seconds)).isoformat()


def _event(plan, p, now, evidence, reason=None):
    event = {"event_id": token_hex(16), "state": p["state"], "symbol": plan["symbol"],
             "occurred_at": now.isoformat(), "evidence": evidence}
    if reason:
        return dict(event, type="notify.requested", reason=reason, expires_at=_deadline(plan, now, 120))
    state = plan["states"][p["state"]]
    p["pending"] = event["event_id"]
    p["deadline"] = _deadline(plan, datetime.fromisoformat(p["entered_at"]), state["timeout"]["seconds"])
    return dict(event, type="review.requested", question=state["question"], expires_at=p["deadline"])


def _move(plan, p, now, edge, evidence, source=None):
    p.update(state=edge["to"], entered_at=now.isoformat(), step=p["step"] + 1, pending=None)
    p.pop("deadline", None)
    target = plan["states"][p["state"]]
    if "question" in target:
        if source:
            source.setdefault("evidence", evidence)
            evidence = source["evidence"]
        p["source"] = source
        return _event(plan, p, now, evidence)
    p.pop("source", None)
    if target.get("terminal"):
        p["status"] = "completed"
    if "notify" in edge:
        return _event(plan, p, now, evidence, edge["notify"])


def _sample(p, row, now, sources):
    """Ignore delayed feeds independently. A quote failure must not hide another risk."""
    row = dict(row)
    changed = set()
    for name, limit in (("quote", 20), ("minute", 150), ("levels", None)):
        if name not in sources:
            continue
        data = row.get(name, {})
        stamp = data.get("as_of")
        if not stamp or (limit and not data.get("fresh")):
            row[name] = {}
            continue
        at = datetime.fromisoformat(stamp)
        last = p["seen"].get(name)
        if ((last and at < datetime.fromisoformat(last)) or
                (limit and not 0 <= (now - at).total_seconds() <= limit)):
            row[name] = {}
            continue
        if not last or at > datetime.fromisoformat(last):
            changed.add(name)
            p["seen"][name] = stamp
    if "minute" in changed:
        changed.add("consecutive_1m")
    return row, changed


def _new_evidence(evidence, changed):
    # A new observation on an unrelated OR branch cannot revive cached evidence.
    inputs = {name.split(".")[0] for fact in evidence
              for name in (fact["field"], *fact.get("references", {}))}
    return not inputs or bool(changed.intersection(inputs))


def advance(plan, p, row, now, resolution=None):
    """Update progress and any validated review resolution in place."""
    if p["status"] != "active" or now < datetime.fromisoformat(plan["valid_from"]):
        return
    if now >= datetime.fromisoformat(plan["valid_until"]):
        p.update(status="expired", pending=None)
        return
    if session_at(now) not in LIVE:
        return

    state = plan["states"][p["state"]]
    since = datetime.fromisoformat(p["entered_at"])
    result = resolution["submitted_result"] if resolution is not None else None
    names = needed(plan, p, result)
    row, changed = _sample(p, row, now, feeds(names))
    missing = []
    for name in names:
        feed, key = name.split(".")
        if feed == "bar":
            if not row["minute"] or not row.get("bars"):
                missing.append(name)
        elif row[feed].get(key) is None:
            missing.append(name)
    p["missing"] = sorted(missing)
    blocked = {}
    winner = None
    for i, guard in enumerate(plan.get("guards", [])):
        hit, evidence = check(guard["when"], row, now, datetime.fromisoformat(plan["valid_from"]))
        if hit is not False:
            blocked[i] = {"index": i, "matched": hit, "evidence": evidence}
        if hit is False and i in p["latched_guards"]:
            p["latched_guards"].remove(i)
        # Evaluate every release even if an earlier rule won this scan.
        if not winner and hit and i not in p["latched_guards"] and _new_evidence(evidence, changed):
            p["latched_guards"].append(i)
            source = {"when": guard["when"], "since": plan["valid_from"], "state": p["state"], "guard": i}
            winner = guard, evidence, source
            if resolution is not None:
                resolution.update(effective_result=None, reason="guard_preempted", guards=[blocked[i]])
    if winner:
        return _move(plan, p, now, *winner)

    if "timeout" in state:
        seconds = state["timeout"]["seconds"]
        deadline = (datetime.fromisoformat(_deadline(plan, since, seconds)) if "question" in state
                    else since + timedelta(seconds=seconds))
        if now >= deadline:
            return _move(plan, p, now, state["timeout"], [], p.get("source"))
    if "question" in state and not p["pending"]:
        if not blocked:
            return _event(plan, p, now, [])
        return

    if p["pending"]:
        if result is None:
            return
        source = p.get("source")
        evidence = []
        reason = None
        if result == "CONFIRMED":
            hit = True
            if source:
                hit, evidence = check(source["when"], row, now, datetime.fromisoformat(source["since"]))
                # A guard can confirm its own non-notifying path, never an opportunity.
                if "guard" in source and "notify" not in state["on_result"][result]:
                    blocked.pop(source["guard"], None)
            if blocked or hit is None:
                result = "INSUFFICIENT_DATA"
                reason = "guard_blocked" if blocked else "condition_unknown"
                if blocked:
                    resolution["guards"] = list(blocked.values())
            elif not hit:
                result, reason = "WAIT", "condition_not_met"
        resolution.update(effective_result=result, reason=reason, evidence=evidence)
        return _move(plan, p, now, state["on_result"][result], evidence, source)

    for index, edge in enumerate(state.get("transitions", [])):
        condition = edge["when"]
        hit, evidence = check(condition, row, now, since)
        if not hit or not _new_evidence(evidence, changed):
            continue
        if blocked and edge.get("notify") != "risk":
            continue
        source = {"when": condition, "since": p["entered_at"], "state": p["state"], "index": index}
        return _move(plan, p, now, edge, evidence, source)
