"""Workspace-scoped plan progress and transactional event history."""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from secrets import token_hex
from time import monotonic

from ..auth import authorized_write, workspace
from ..ledger_db import LedgerDatabase
from ..market.pulse import LIVE
from ..market.session import CN_TZ, session_at
from . import engine, market, webhook
from .rules import RESULTS, fields, validate_plan

# Recheck the reviewer's local evidence after collecting quotes and locking the ledger.
review_check = ContextVar("review_check", default=None)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_plans(
    plan_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, seq INTEGER NOT NULL,
    plan TEXT NOT NULL, progress TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watch_scan_stats(
    day TEXT PRIMARY KEY, rounds INTEGER NOT NULL, plan_checks INTEGER NOT NULL,
    missing_checks INTEGER NOT NULL, total_ms REAL NOT NULL, max_duration_ms REAL NOT NULL,
    last_duration_ms REAL NOT NULL, last_scan_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watch_scan_timing(
    day TEXT PRIMARY KEY, first_scan_at TEXT, max_scan_gap_seconds REAL);
-- Older hosts still write watch_scan_stats. Observe their timestamps in the same transaction.
CREATE TRIGGER IF NOT EXISTS watch_scan_start AFTER INSERT ON watch_scan_stats
BEGIN
    INSERT INTO watch_scan_timing VALUES(NEW.day,NEW.last_scan_at,NULL);
END;
CREATE TRIGGER IF NOT EXISTS watch_scan_gap AFTER UPDATE OF last_scan_at ON watch_scan_stats
WHEN NEW.last_scan_at > OLD.last_scan_at
BEGIN
    INSERT INTO watch_scan_timing VALUES(NEW.day, NULL,
        ROUND((julianday(NEW.last_scan_at) - julianday(OLD.last_scan_at)) * 86400, 3)
        - CASE WHEN substr(OLD.last_scan_at,12,5) < '11:30'
                AND substr(NEW.last_scan_at,12,5) >= '13:00' THEN 5400 ELSE 0 END)
    ON CONFLICT(day) DO UPDATE SET max_scan_gap_seconds=excluded.max_scan_gap_seconds
    WHERE excluded.max_scan_gap_seconds > COALESCE(max_scan_gap_seconds,-1);
END;
CREATE TABLE IF NOT EXISTS watch_requests(
    request_id TEXT PRIMARY KEY, payload TEXT NOT NULL, response TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watch_events(
    cursor INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
    plan_id TEXT NOT NULL REFERENCES watch_plans(plan_id), body TEXT NOT NULL,
    closed TEXT, resolution TEXT);
CREATE TABLE IF NOT EXISTS watch_deliveries(
    cursor INTEGER PRIMARY KEY REFERENCES watch_events(cursor), binding BLOB,
    attempts INTEGER NOT NULL DEFAULT 0, due REAL, error TEXT);
CREATE INDEX IF NOT EXISTS watch_due ON watch_deliveries(due) WHERE due IS NOT NULL;
CREATE INDEX IF NOT EXISTS watch_open ON watch_events(plan_id) WHERE closed IS NULL;
"""


class WatchError(ValueError):
    """Expected plan or lifecycle error safe for the authenticated caller."""


def now():
    return datetime.now(CN_TZ)


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise WatchError("需要非空字符串")
    return value


@contextmanager
def _db():
    with LedgerDatabase()._connect() as db:
        db.executescript(_SCHEMA)
        yield db


def _get(db, pid, revision=None):
    row = db.execute("SELECT * FROM watch_plans WHERE plan_id=?", (_text(pid),)).fetchone()
    if not row:
        raise WatchError("盯盘计划不存在")
    if revision is not None and (type(revision) is not int or revision != row["revision"]):
        raise WatchError("计划版本不匹配")
    return row


def _view(pid, revision, plan, p):
    at = now()
    status = p["status"]
    if status in ("active", "paused") and at >= datetime.fromisoformat(plan["valid_until"]):
        status = "expired"
    return {"plan_id": pid, "revision": revision, "plan": plan, "status": status, "delivery_error": None,
            "state": p["state"], "entered_at": p["entered_at"], "last_scan": p.get("last_scan"),
            "last_missing_at": p.get("last_missing_at"), "last_missing_fields": p.get("last_missing_fields", []),
            "max_consecutive_missing": p.get("max_consecutive_missing", 0),
            "scan_count": p.get("scan_count", 0), "missing_scan_count": p.get("missing_scan_count", 0),
            "as_of": p["seen"], "missing": p.get("missing", []), "last_error": p.get("last_error"),
            "pending": p["pending"] if p.get("deadline", "") > at.isoformat() else None}


def _latest(db):
    return db.execute("SELECT COALESCE(MAX(cursor), 0) FROM watch_events").fetchone()[0]


def plans(plan_id=None):
    with _db() as db:
        db.execute("BEGIN")
        rows = [_get(db, plan_id)] if plan_id is not None else db.execute("SELECT * FROM watch_plans")
        items = [_view(r["plan_id"], r["revision"], json.loads(r["plan"]), json.loads(r["progress"]))
                 for r in rows]
        errors = dict(db.execute("""SELECT plan_id,error FROM watch_deliveries JOIN watch_events USING(cursor)
                                  WHERE error IS NOT NULL AND closed IS NULL
                                  AND json_extract(body,'$.expires_at')>? ORDER BY cursor""",
                                 (now().isoformat(),)))
        for item in items:
            item["delivery_error"] = errors.get(item["plan_id"])
        stats = db.execute("""
            SELECT day, rounds, plan_checks, missing_checks, first_scan_at, max_scan_gap_seconds,
                   last_scan_at, last_duration_ms,
                   max_duration_ms, ROUND(total_ms / rounds, 2) AS avg_duration_ms,
                   ROUND(100.0 * missing_checks / plan_checks, 2) AS missing_rate_pct
            FROM watch_scan_stats LEFT JOIN watch_scan_timing USING(day) WHERE day=?
        """, (now().date().isoformat(),)).fetchone()
        return {"plans": items, "latest_cursor": _latest(db), "scan_stats": dict(stats) if stats else None}


def _close(db, pid, reason, at, event_id=None):
    # Expiry is otherwise computed only on read. Later actions must preserve it.
    db.execute("""
        UPDATE watch_events SET closed=CASE WHEN json_extract(body,'$.expires_at')<=?
                                           THEN 'expired' ELSE ? END
        WHERE plan_id=? AND closed IS NULL AND (? IS NULL OR event_id=?)
          AND (? <> 'risk' OR json_extract(body,'$.reason')='opportunity')
    """, (at.isoformat(), reason, pid, event_id, event_id, reason))


def _validated(plan):
    try:
        return validate_plan(plan)
    except ValueError as exc:
        raise WatchError(str(exc)) from None


def preview(plan):
    """Describe a draft without fetching data, touching storage or inferring intent."""
    plan = _validated(plan)
    scans, notifications = {}, {}
    reviews, terminals = [], []
    for name, state in plan["states"].items():
        if state.get("terminal"):
            terminals.append(name)
            continue
        if "question" in state:
            reviews.append(name)
        scans[name] = sorted(engine.needed(plan, {"state": name}))
        for edge in state.get("transitions", []):
            if "notify" not in edge:
                continue
            key = _json([edge["notify"], edge["when"]])
            if key not in notifications:
                notifications[key] = dict(when=edge["when"], notify=edge["notify"], states=[],
                                          fields=sorted(fields(edge["when"])), warnings=[])
            active = notifications[key]["states"]
            if not active or active[-1] != name:
                active.append(name)
    volume = any(word in plan.get("summary", "") for word in ("放量", "缩量", "量比", "成交量"))
    for alert in notifications.values():
        if len(alert["states"]) < len(scans):
            alert["warnings"].append("stage_limited")
        if volume and "minute.volume_5m_vs_prior" not in alert["fields"]:
            alert["warnings"].append("check_volume")
    return {"plan": plan, "expired": now() >= datetime.fromisoformat(plan["valid_until"]),
            "scan_fields": scans, "review_states": reviews, "terminal_states": terminals,
            "stage_notifications": list(notifications.values())}


def put(request_id, plan, plan_id=None, revision=None):
    _text(request_id)
    if (plan_id is None) != (revision is None):
        raise WatchError("替换计划须同时指定计划 ID 和版本")
    plan = _validated(plan)
    payload = _json([plan_id, revision, plan])
    with authorized_write(), _db() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT * FROM watch_requests WHERE request_id=?", (request_id,)).fetchone()
        if previous:
            if previous["payload"] != payload:
                raise WatchError("请求 ID 已用于其他操作")
            return json.loads(previous["response"])
        at = now()
        if at >= datetime.fromisoformat(plan["valid_until"]):
            raise WatchError("不能启用过期计划")
        p = engine.initial(plan, at)
        if plan_id is None:
            plan_id, revision = token_hex(16), 1
            db.execute("INSERT INTO watch_plans VALUES(?,?,0,?,?)",
                       (plan_id, revision, _json(plan), _json(p)))
        else:
            old = _get(db, plan_id, revision)
            if (json.loads(old["progress"])["status"] == "cancelled"
                    or at >= datetime.fromisoformat(json.loads(old["plan"])["valid_until"])):
                raise WatchError("不能替换已取消或过期的计划")
            revision += 1
            _close(db, plan_id, "replaced", at)
            db.execute("UPDATE watch_plans SET revision=?,seq=seq+1,plan=?,progress=? WHERE plan_id=?",
                       (revision, _json(plan), _json(p), plan_id))
        response = _view(plan_id, revision, plan, p)
        db.execute("INSERT INTO watch_requests VALUES(?,?,?)", (request_id, payload, _json(response)))
        return response


def control(plan_id, revision, action):
    if type(revision) is not int or action not in ("pause", "resume", "cancel"):
        raise WatchError("无效的计划操作或版本")
    with authorized_write(), _db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = _get(db, plan_id, revision)
        plan, p = json.loads(row["plan"]), json.loads(row["progress"])
        status = _view(plan_id, revision, plan, p)["status"]
        if action == "resume" and status == "paused":
            # Resuming resets the stage, not the evidence or risk latch of this revision.
            p.update(state=plan["initial"], status="active", step=p["step"] + 1,
                     entered_at=max(now(), datetime.fromisoformat(plan["valid_from"])).isoformat())
            p.pop("source", None)
            p.pop("deadline", None)
        elif action == "pause" and status == "active":
            p.update(status="paused", pending=None)
        elif action == "cancel" and status in ("active", "paused", "completed"):
            p.update(status="cancelled", pending=None)
        else:
            raise WatchError("当前状态不允许此操作")
        _close(db, plan_id, action, now())
        db.execute("UPDATE watch_plans SET seq=seq+1,progress=? WHERE plan_id=?", (_json(p), plan_id))
        return _view(plan_id, revision, plan, p)


def _read_event(row, at):
    event = json.loads(row["body"])
    reason = row["closed"]
    if not reason and at >= datetime.fromisoformat(event["expires_at"]):
        reason = "expired"
    return dict(event, cursor=row["cursor"], active=not reason, inactive_reason=reason)


def events(after=0, limit=100):
    if (type(after) is not int or not 0 <= after < 2**63
            or type(limit) is not int or not 1 <= limit <= 100):
        raise WatchError("游标须为非负整数，每页 1 至 100 个事件")
    with _db() as db:
        rows = db.execute("SELECT * FROM watch_events WHERE cursor>? ORDER BY cursor LIMIT ?",
                          (after, limit + 1)).fetchall()
        at = now()
        page = []
        for row in rows[:limit]:
            event = _read_event(row, at)
            if row["resolution"]:
                response = json.loads(row["resolution"])["response"]
                if "resolution" in response:
                    event["resolution"] = response["resolution"]
            page.append(event)
        return {"events": page, "has_more": len(rows) > limit,
                "next_cursor": page[-1]["cursor"] if page else after}


def _snapshot(row):
    return dict(row, plan=json.loads(row["plan"]), progress=json.loads(row["progress"]))


def _collect(rows, result=None):
    at = now()
    needs = {}
    if session_at(at) in LIVE:
        for r in rows:
            plan, p = r["plan"], r["progress"]
            if (p["status"] == "active" and datetime.fromisoformat(plan["valid_from"]) <= at
                    < datetime.fromisoformat(plan["valid_until"])):
                needs.setdefault(plan["symbol"], set()).update(engine.needed(plan, p, result))
    return market.fetch(needs) if needs else {}


def _apply(db, row, quotes, at, resolution=None):
    pid = row["plan_id"]
    plan, p = row["plan"], row["progress"]
    pending = p["pending"]
    event = engine.advance(plan, p, quotes.get(plan["symbol"], {}), at, resolution)
    if resolution is None and p["status"] != "expired":
        p["scan_count"] = p.get("scan_count", 0) + 1
        if p["missing"]:
            # An older worker may have advanced scan_count without tracking streaks.
            adjacent = p.get("last_missing_scan") == p["scan_count"] - 1
            streak = p["missing_streak"] + 1 if adjacent else 1
            if at.isoformat() >= p.get("last_missing_at", ""):
                p.update(last_missing_at=at.isoformat(), last_missing_fields=p["missing"])
            p.update(last_error="部分行情不可用", missing_streak=streak, last_missing_scan=p["scan_count"],
                     max_consecutive_missing=max(streak, p.get("max_consecutive_missing", 0)),
                     missing_scan_count=p.get("missing_scan_count", 0) + 1)
        else:
            p.update(last_error=None, last_scan=at.isoformat())
    # Every lifecycle change increments seq. A stale snapshot must not touch events.
    updated = db.execute("UPDATE watch_plans SET seq=seq+1,progress=? WHERE plan_id=? AND seq=?",
                         (_json(p), pid, row["seq"]))
    if not updated.rowcount:
        return None
    if p["status"] == "expired":
        _close(db, pid, "expired", at)
        return []
    if pending and pending != p["pending"]:
        _close(db, pid, "resolved" if resolution is not None else "superseded", at, pending)
    if not event:
        return []
    event.update(plan_id=pid, revision=row["revision"])
    if event.get("reason") == "risk":
        _close(db, pid, "risk", at)
    cursor = db.execute("INSERT INTO watch_events(event_id,plan_id,body) VALUES(?,?,?)",
                        (event["event_id"], pid, _json(event))).lastrowid
    webhook.enqueue(db, cursor)
    return [dict(event, cursor=cursor)]


def _record_scan(db, at, scanned, missing, duration):
    db.execute("""
        INSERT INTO watch_scan_stats VALUES(?,1,?,?,?,?,?,?)
        ON CONFLICT(day) DO UPDATE SET
            rounds=rounds+1, plan_checks=plan_checks+excluded.plan_checks,
            missing_checks=missing_checks+excluded.missing_checks, total_ms=total_ms+excluded.total_ms,
            max_duration_ms=MAX(max_duration_ms,excluded.max_duration_ms),
            last_duration_ms=CASE WHEN excluded.last_scan_at >= last_scan_at
                                  THEN excluded.last_duration_ms ELSE last_duration_ms END,
            last_scan_at=MAX(last_scan_at,excluded.last_scan_at)
    """, (at.date().isoformat(), scanned, missing, duration, duration, duration, at.isoformat()))


@contextmanager
def _commit(db):
    with authorized_write() as verify, db:
        db.execute("BEGIN IMMEDIATE")
        workspace()
        yield
        # Waiting for a ledger lock or advancing a large batch can cross the deadline.
        if verify:
            verify()


def scan():
    started = monotonic()
    with _db() as db:
        rows = [_snapshot(r) for r in db.execute(
            "SELECT * FROM watch_plans WHERE json_extract(progress,'$.status')='active'")]
        emitted = []
        scanned = missing = 0
        last_checked_at = None
        for attempt in range(2):
            quotes = _collect(rows)
            recheck = {}
            with _commit(db):
                at = now()
                session = session_at(at)
                for row in rows:
                    plan = row["plan"]
                    expired = at >= datetime.fromisoformat(plan["valid_until"])
                    if not expired and session not in LIVE:
                        continue
                    ready = plan["symbol"] in quotes and at >= datetime.fromisoformat(plan["valid_from"])
                    events = _apply(db, row, quotes, at) if expired or ready else None
                    if events is None:
                        # A skipped future plan may have been replaced during the fetch.
                        recheck[row["plan_id"]] = row["seq"]
                        continue
                    if not expired:
                        last_checked_at = at
                        scanned += 1
                        missing += bool(row["progress"]["missing"])
                    emitted.extend(events)
                conflicts = []
                if recheck:
                    conflicts = [_snapshot(r) for r in db.execute("""
                        SELECT p.* FROM json_each(?) AS old JOIN watch_plans p ON p.plan_id=old.key
                        WHERE p.seq<>old.value AND json_extract(p.progress,'$.status')='active'
                    """, (_json(recheck),))]
                if not conflicts or attempt:
                    duration = round((monotonic() - started) * 1000, 2)
                    if last_checked_at is not None:
                        _record_scan(db, last_checked_at, scanned, missing, duration)
                    break
            rows = conflicts
        # Another writer may have invalidated the first pass while we retried a conflict.
        if attempt:
            emitted = [e for e in emitted if at < datetime.fromisoformat(e["expires_at"])
                       and db.execute("SELECT 1 FROM watch_events WHERE cursor=? AND closed IS NULL",
                                      (e["cursor"],)).fetchone()]
        webhook.schedule()
        return {"events": emitted, "session": session, "scanned": scanned,
                "checked_at": last_checked_at.isoformat() if last_checked_at else None,
                "duration_ms": duration, "missing_plans": missing,
                "conflicts": len(conflicts), "latest_cursor": _latest(db)}


def _review(db, event_id, revision, result, rationale, at):
    row = db.execute("SELECT * FROM watch_events WHERE event_id=?", (event_id,)).fetchone()
    if not row:
        raise WatchError("复核事件不存在")
    event = _read_event(row, at)
    if event["revision"] != revision or event["type"] != "review.requested":
        raise WatchError("复核类型或版本不匹配")
    if row["resolution"]:
        saved = json.loads(row["resolution"])
        if saved["result"] != result or saved["rationale"] != rationale:
            raise WatchError("复核结果冲突")
        return None, saved["response"]
    current = _snapshot(_get(db, row["plan_id"], revision))
    if (not event["active"] or current["progress"]["pending"] != event_id
            or at < datetime.fromisoformat(event["occurred_at"]) or session_at(at) not in LIVE):
        raise WatchError("复核已失效")
    return current, None


def resolve(event_id, revision, result, rationale):
    _text(event_id)
    _text(rationale)
    if type(revision) is not int or _text(result) not in RESULTS:
        raise WatchError("无效复核结果或版本")
    with _db() as db:
        for attempt in range(2):
            with db:
                db.execute("BEGIN")
                row, saved = _review(db, event_id, revision, result, rationale, now())
            if saved:
                return saved
            quotes = _collect([row], result)
            with _commit(db):
                check = review_check.get()
                if check and not check():
                    result, rationale = "INSUFFICIENT_DATA", "复核期间持仓快照或时效发生变化"
                at = now()
                _, saved = _review(db, event_id, revision, result, rationale, at)
                if saved:
                    return saved
                resolution = {"submitted_result": result, "resolved_at": at.isoformat()}
                emitted = _apply(db, row, quotes, at, resolution)
                if emitted is None:
                    continue
                p = row["progress"]
                resolution.update(next_state=p["state"], missing=p["missing"])
                response = {"status": "resolved", "events": emitted, "resolution": resolution}
                record = _json({"result": result, "rationale": rationale, "response": response})
                db.execute("UPDATE watch_events SET resolution=? WHERE event_id=?", (record, event_id))
            webhook.schedule()
            return response
        raise WatchError("盯盘状态已更新，请重试复核")


def active_event(event_id):
    """Revalidate the current plan at handoff, including a final transition's notification."""
    with _db() as db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM watch_events WHERE event_id=?", (event_id,)).fetchone()
        at = now()
        if not row:
            return None
        event = _read_event(row, at)
        state = _snapshot(_get(db, row["plan_id"]))
        progress = state["progress"]
        if (not event["active"] or event["revision"] != state["revision"]
                or not datetime.fromisoformat(event["occurred_at"]) <= at < datetime.fromisoformat(state["plan"]["valid_until"])
                or session_at(at) not in LIVE):
            return None
        if event["type"] == "notify.requested" and progress["status"] in ("active", "completed"):
            return event
        if (event["type"] == "review.requested" and progress["status"] == "active"
                and progress["pending"] == event_id):
            return event
