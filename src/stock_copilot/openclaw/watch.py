"""Revocable, workspace-bound capabilities for a trusted host, separate from DM OAuth."""

import secrets
import time
from datetime import datetime
from typing import Annotated, Literal

from filelock import FileLock, Timeout
from pydantic import Field, TypeAdapter
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .. import mcp_server as tools
from ..auth import AuthError, bind_workspace
from ..market.pulse import LIVE
from ..market.session import CN_TZ, session_at
from ..watch import store
from . import watch_delivery as delivery, watch_review as review
from .admission import digest
from .weixin import Source

SCOPE = "watch.scan notify.direct review.event"
SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_grants(
    version TEXT PRIMARY KEY, actor TEXT NOT NULL, uid TEXT NOT NULL, family TEXT NOT NULL,
    scope TEXT NOT NULL, expires INTEGER NOT NULL, revoked INTEGER, cursor INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS current_watch ON watch_grants(actor) WHERE revoked IS NULL;
CREATE TABLE IF NOT EXISTS watch_runtime(
    version TEXT PRIMARY KEY, attempted REAL NOT NULL, checked_at TEXT, error TEXT);
"""
EXPIRED = {"text": "盯盘确认已失效或计划有变，请重新核对。"}
VERBS = {"开启盯盘", "关闭盯盘", "确认盯盘", "取消盯盘"}


def stamp(seconds):
    return datetime.fromtimestamp(seconds, CN_TZ).isoformat(timespec="seconds")


def current(db, actor):
    return db.execute("""
        SELECT w.* FROM watch_grants w JOIN grants g USING(actor,family)
        JOIN verified USING(actor,family) JOIN workspace_grants USING(actor,family)
        JOIN applications USING(actor,uid)
        WHERE w.actor=? AND w.scope=? AND w.revoked IS NULL AND status='approved'
        AND w.expires>unixepoch() AND g.deadline>=w.expires
    """, (actor, SCOPE)).fetchone()


def status(service, actor):
    with service.db() as db:
        row = current(db, actor)
        state = "enabled" if row else "disabled"
        if not row:
            row = db.execute("SELECT * FROM watch_grants WHERE actor=? ORDER BY rowid DESC LIMIT 1",
                             (actor,)).fetchone()
            if row and row["revoked"] is None:
                state = "expired" if row["expires"] <= time.time() else "revoked"
        run = row and db.execute("SELECT * FROM watch_runtime WHERE version=?", (row["version"],)).fetchone()
        now = store.now()
        online = state == "enabled" and run and 0 <= now.timestamp() - run["attempted"] <= 45
        return {"state": state, "expires_at": stamp(row["expires"]) if row else None,
                "scheduler": "online" if online else "offline", "session": session_at(now),
                "last_attempt": stamp(run["attempted"]) if run else None,
                "last_background_scan": run["checked_at"] if run else None,
                "scan_error": run["error"] if run else None,
                **delivery.status(db, row["version"] if row else None, state == "enabled", now)}


def revoke(db, actor):
    db.execute("UPDATE watch_grants SET revoked=unixepoch() WHERE actor=? AND revoked IS NULL", (actor,))


def consent(service, db, actor, proof, verb, ref):
    session = service.ledgers[actor].session(db, proof)
    if not session or not service.settings.contacts:
        return EXPIRED
    ws, family = session
    if verb == "取消盯盘":
        db.execute("DELETE FROM consent WHERE actor=? AND flow LIKE 'watch:%'", (actor,))
        return {"text": "已取消申请，自动盯盘状态不变。"}
    active = current(db, actor)
    enabling = not active
    if (verb == "开启盯盘" and active) or (verb == "关闭盯盘" and not active):
        return {"text": "自动盯盘已开启。" if active else "自动盯盘未开启。"}
    deadline = db.execute("SELECT deadline FROM grants WHERE actor=?", (actor,)).fetchone()[0]
    plans = []
    if enabling:
        if any(ws.db_path.with_name(ws.db_path.name + s).is_symlink() for s in ("", "-journal", "-shm", "-wal")):
            return EXPIRED
        with bind_workspace(lambda: ws):
            saved = store.plans()
        for item in saved["plans"]:
            if item["status"] == "active":
                plan = item["plan"]
                review = any("question" in state for state in plan["states"].values())
                plans.append(f'{plan["symbol"]} · {item["plan_id"]} v{item["revision"]} · '
                             f'{"含复核" if review else "直接检查"} · 至 {plan["valid_until"]}')
    action = secrets.token_hex(16) if verb != "确认盯盘" else ref
    target = sorted(plans) if enabling else active["version"]
    flow = "watch:" + digest(str((ws.user_id, family, SCOPE, deadline, target, action)))
    if verb != "确认盯盘" and not ref:
        if enabling:
            text = ("开启整个工作区自动盯盘？当前活动计划：\n" + ("\n".join(plans) or "暂无") +
                    "\n以后新启用的计划也纳入。仅在复核事件时允许模型查相关行情、快讯、策略、记忆和必要的已有持仓，"
                    "保存实质研判。不改策略、不交易。提醒仅发回本私聊。"
                    f"委托至 {stamp(deadline)}，到期或断开连接后需重新确认。随时可要求关闭自动盯盘。"
                    "委托生效后仍需核查扫描、通知和复核能力。")
        else:
            text = "关闭整个工作区自动盯盘？停止后台扫描、复核和通知，保留计划、账本、记忆和历史。"
        db.execute("INSERT OR REPLACE INTO consent(actor,expires,flow) VALUES(?,unixepoch()+300,?)",
                   (actor, flow))
        return {"text": text + "\n请在 5 分钟内单独回复「确认」或「取消」。", "watchAction": action}
    if deadline <= time.time() or verb != "确认盯盘" or not ref or not db.execute(
            "DELETE FROM consent WHERE actor=? AND flow=? AND expires>unixepoch()", (actor, flow)).rowcount:
        return EXPIRED
    revoke(db, actor)
    if not enabling:
        return {"text": "已关闭自动盯盘，保留计划与历史。", "retiredWatch": active["version"]}
    token = secrets.token_hex(32)
    db.execute("INSERT INTO watch_grants VALUES(?,?,?,?,?,?,NULL,?)",
               (digest(token), actor, ws.user_id, family, SCOPE, deadline, saved["latest_cursor"]))
    return {"text": f"已授权自动盯盘至 {stamp(deadline)}。请查询盯盘状态核实最近扫描和通知能力。",
            "watchGrant": token, "until": deadline}


class Job(Source):
    operation: Literal["scan", "events", "revoke"]


_REQUEST = TypeAdapter(Annotated[Job | delivery.Poll | delivery.Claim | delivery.Dispatch | delivery.Receipt |
                                 review.Review | review.Resolve,
                                 Field(discriminator="operation")])


class WatchHost:
    def __init__(self, service):
        self.service = service
        with service.db() as db:
            db.executescript(SCHEMA + delivery.SCHEMA)

    async def endpoint(self, request):
        headers = request.headers
        auth = headers.getlist("authorization")
        transport = headers.getlist("x-stock-transport")
        if ("origin" in headers or len(auth) != 1 or not auth[0].startswith("Bearer ")
                or len(transport) != 1 or len(transport[0]) < 32):
            return JSONResponse({}, 401)
        route = next((r for r in self.service.routes if r.transport_sha256 == digest(transport[0])), None)
        try:
            job = _REQUEST.validate_json(await request.body())
        except ValueError:
            return JSONResponse({}, 400)
        if not route or route.account_sha256 != digest(job.account) or route.sender_sha256 != digest(job.sender):
            return JSONResponse({}, 403)
        try:
            return JSONResponse(await run_in_threadpool(self.execute, route.actor, digest(auth[0][7:]), job))
        except AuthError:
            return JSONResponse({}, 403)
        except Exception:
            return JSONResponse({}, 503)

    def execute(self, actor, version, job):
        service = self.service

        def check(db):
            grant = current(db, actor)
            if not grant or not secrets.compare_digest(version, grant["version"]):
                raise AuthError("自动盯盘委托失效")
            return grant

        with service.db() as db:
            grant = check(db)
            if job.operation == "revoke":
                revoke(db, actor)
                return {"revoked": True}
            ws = service.workspace_for(grant["uid"])
            if not ws:
                raise AuthError("工作区不可用")
        access = service.access_for(ws, actor, None, watch_version=version,
                                    review=job.operation in ("review", "resolve"))
        if not access.valid():
            raise AuthError("委托不可用")
        with bind_workspace(lambda: ws, access=access):
            if job.operation == "scan":
                result = self.scan(ws, version, check)
            elif job.operation == "events":
                result = tools.copilot_get_watch_events(after=grant["cursor"])
            elif job.operation == "poll":
                result = delivery.poll(service, check, job)
            elif job.operation == "review":
                result = review.begin(service, check, version, job)
            elif job.operation == "resolve":
                result = review.resolve(service, check, version, job)
            else:
                with service.db() as db:
                    check(db)
                    operation = {"claim": delivery.claim, "dispatch": delivery.dispatch, "receipt": delivery.receipt}
                    result = operation[job.operation](db, version, job)
                    check(db)
        if not access.valid():
            raise AuthError("委托已撤销")
        return result

    def scan(self, ws, version, check):
        # A second gateway or a retry after a lost response must not double-sample.
        lock = FileLock(self.service.root / f"watch-{ws.user_id}.lock")
        try:
            lock.acquire(timeout=0)
        except Timeout:
            return {"skipped": "busy"}
        try:
            with self.service.db() as db:
                check(db)
                now = store.now()
                if not db.execute("""INSERT INTO watch_runtime(version,attempted,error) VALUES(?,?,'in_progress')
                        ON CONFLICT(version) DO UPDATE SET attempted=excluded.attempted,error='in_progress'
                        WHERE excluded.attempted-attempted>=12""", (version, now.timestamp())).rowcount:
                    return {"skipped": "interval"}
            result = {}
            error = "scan_failed"
            try:
                phase = session_at(now)
                if phase not in LIVE:
                    error = "calendar_unknown" if phase == "CALENDAR_UNKNOWN" else None
                    return {"skipped": phase}
                result = tools.copilot_scan_watchlist()
                if "error" not in result:
                    error = ("conflict" if result["conflicts"] else
                             "market_missing" if result["missing_plans"] else None)
                return result
            finally:
                with self.service.db() as db:
                    check(db)
                    db.execute("""UPDATE watch_runtime SET error=?,checked_at=COALESCE(?,checked_at)
                                  WHERE version=?""", (error, result.get("checked_at"), version))
        finally:
            lock.release()
