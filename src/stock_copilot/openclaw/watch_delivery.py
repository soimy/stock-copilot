"""Durable per-grant inbox. The cursor stops at the oldest unfinished event."""

from datetime import datetime
from typing import Literal

from pydantic import Field, StrictBool, StrictInt

from .. import mcp_server as tools
from ..watch import store
from .weixin import Source

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_channel(
    version TEXT PRIMARY KEY, checked REAL NOT NULL, available INTEGER NOT NULL, review INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS watch_inbox(
    uid TEXT NOT NULL, event_id TEXT NOT NULL, version TEXT NOT NULL, cursor INTEGER NOT NULL,
    kind TEXT NOT NULL, priority INTEGER NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(uid,event_id), UNIQUE(version,cursor));
CREATE INDEX IF NOT EXISTS watch_queue ON watch_inbox(version,state,due);
CREATE TABLE IF NOT EXISTS watch_review_basis(
    version TEXT NOT NULL, event_id TEXT NOT NULL, position_digest TEXT, missing TEXT,
    PRIMARY KEY(version,event_id));
"""


class Poll(Source):
    operation: Literal["poll"]
    notifications: StrictBool
    review: StrictBool = False


class Claim(Source):
    operation: Literal["claim"]
    event_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class Dispatch(Claim):
    operation: Literal["dispatch"]
    attempt: StrictInt = Field(gt=0, le=2**31)


class Receipt(Dispatch):
    operation: Literal["receipt"]
    outcome: Literal["accepted", "not_sent", "unknown"]


def status(db, version, enabled, now):
    channel = db.execute("SELECT * FROM watch_channel WHERE version=?", (version,)).fetchone()
    live = enabled and channel and 0 <= now.timestamp() - channel["checked"] <= 45
    counts = dict(db.execute("""SELECT state,COUNT(*) FROM watch_inbox
        WHERE version=? AND kind='notify.requested' GROUP BY state""", (version,)))
    reviews = dict(db.execute("""SELECT state,COUNT(*) FROM watch_inbox
        WHERE version=? AND kind='review.requested' GROUP BY state""", (version,)))
    return {"notifications": "available" if live and channel["available"] else "unavailable",
            "review": "available" if live and channel["review"] else "unavailable",
            "review_counts": reviews, "delivery": {"channel_accepted": counts.get("accepted", 0),
            "pending": counts.get("queued", 0) + counts.get("reserved", 0),
            "expired": counts.get("expired", 0), "withdrawn": counts.get("inactive", 0),
            "retrying": counts.get("retry", 0), "failed": counts.get("failed", 0),
            "unverified": counts.get("sending", 0) + counts.get("unknown", 0),
            "phone_received": None, "read": None}}


def advance(db, version):
    # Staging later events must never skip a failed delivery or a pending review.
    db.execute("""UPDATE watch_grants SET cursor=COALESCE((
        SELECT MAX(cursor) FROM watch_inbox WHERE version=? AND cursor < COALESCE((
            SELECT MIN(cursor) FROM watch_inbox WHERE version=?
            AND state IN ('queued','retry','reserved','sending','collecting','reviewing','limited','resolving')),9223372036854775807)
        ),cursor) WHERE version=?""", (version, version, version))


def poll(service, check, job):
    with service.db() as db:
        grant = check(db)
        version = grant["version"]
        cursor = db.execute("SELECT COALESCE(MAX(cursor),?) FROM watch_inbox WHERE version=?",
                            (grant["cursor"], version)).fetchone()[0]
    while True:
        page = tools.copilot_get_watch_events(after=cursor)
        with service.db() as db:
            check(db)
            for event in page["events"]:
                kind = event["type"]
                state = "queued" if event["active"] else (
                    "expired" if event["inactive_reason"] == "expired" else "inactive")
                db.execute("""INSERT INTO watch_inbox(uid,event_id,version,cursor,kind,priority,expires,state)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(uid,event_id) DO NOTHING""",
                    (grant["uid"], event["event_id"], version, event["cursor"], kind, int(event.get("reason") == "risk"),
                     datetime.fromisoformat(event["expires_at"]).timestamp(), state))
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    with service.db() as db:
        check(db)
        now = store.now().timestamp()
        db.execute("INSERT OR REPLACE INTO watch_channel VALUES(?,?,?,?)", (version, now, job.notifications, job.review))
        db.execute("""UPDATE watch_inbox SET state='queued' WHERE version=?
                      AND state='reserved' AND due<=?""", (version, now))
        db.execute("""UPDATE watch_inbox SET state=CASE state WHEN 'sending' THEN 'unknown'
                    WHEN 'retry' THEN 'failed' ELSE 'expired' END WHERE version=?
                    AND state IN ('queued','retry','reserved','sending','collecting','reviewing','limited','resolving') AND expires<=?""", (version, now))
        advance(db, version)
        jobs = db.execute("""SELECT event_id,kind FROM watch_inbox WHERE version=?
            AND state IN ('queued','retry') AND due<=? AND
            ((kind='notify.requested' AND ?) OR (kind='review.requested' AND ?))
            ORDER BY priority DESC,cursor LIMIT 100""", (version, now, job.notifications, job.review))
        return {"jobs": [dict(row) for row in jobs]}


def eligible(db, version, event_id, kind="notify.requested"):
    event = store.active_event(event_id)
    if event and event["type"] == kind:
        return event
    db.execute("""UPDATE watch_inbox SET state=CASE WHEN expires<=? THEN 'expired' ELSE 'inactive' END
                  WHERE version=? AND event_id=?""", (store.now().timestamp(), version, event_id))
    advance(db, version)


def claim(db, version, job):
    now = store.now().timestamp()
    row = db.execute("""SELECT * FROM watch_inbox WHERE version=? AND event_id=?
        AND state IN ('queued','retry') AND due<=?""", (version, job.event_id, now)).fetchone()
    if not row:
        return {}
    if not eligible(db, version, job.event_id, row["kind"]):
        return {}
    db.execute("""UPDATE watch_inbox SET state='reserved',due=?,attempts=attempts+1
        WHERE version=? AND event_id=?""", (now + 30, version, job.event_id))
    return {"attempt": row["attempts"] + 1}


def dispatch(db, version, job):
    # A crash after this commit is an unknown delivery, never an automatic retry.
    if not db.execute("""UPDATE watch_inbox SET state='sending' WHERE version=? AND event_id=?
            AND kind='notify.requested' AND state='reserved' AND attempts=? AND due>?""",
            (version, job.event_id, job.attempt, store.now().timestamp())).rowcount:
        return {}
    event = eligible(db, version, job.event_id)
    if not event:
        return {}
    return {"event": event}


def receipt(db, version, job):
    state, due = job.outcome, 0
    if state == "not_sent":
        due = store.now().timestamp() + 15 * 2**min(2, job.attempt - 1)
        state = "retry"
    changed = db.execute("""UPDATE watch_inbox SET state=CASE WHEN ? >= expires THEN 'failed' ELSE ? END,due=?
        WHERE version=? AND event_id=? AND attempts=? AND state='sending'""",
        (due, state, due, version, job.event_id, job.attempt)).rowcount
    advance(db, version)
    return {"recorded": bool(changed)}
