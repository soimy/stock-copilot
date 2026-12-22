"""Optional signed webhooks. Only the workspace operator configures the destination."""

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from ..auth import AuthError, KeyStore, bind_workspace, workspace
from .transport import post, validate_url

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="watch-delivery")
_QUEUE_LOCK = Lock()
_QUEUED = set()


def _target():
    ws = workspace()
    path = ws.root / "watch-webhook.json"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.getuid() or info.st_size > 8192):
            raise ValueError("回调配置权限或大小异常")
        config = json.load(f)
    if not isinstance(config, dict) or set(config) != {"url", "secret"}:
        raise ValueError("回调配置字段异常")
    url, secret = config["url"], config["secret"]
    if not isinstance(url, str) or not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError("无效回调配置")
    validate_url(url)
    key = base64.b64decode(secret[6:], validate=True)
    if len(key) < 32:
        raise ValueError("回调签名密钥过短")
    binding = hmac.digest(key, ws.key_version + url.encode(), "sha256")
    return binding, url, key


def enqueue(db, cursor):
    """Bind before committing the event. An absent configuration cannot opt in old events."""
    try:
        binding, _, _ = _target()
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError):
        db.execute("INSERT INTO watch_deliveries(cursor,error) VALUES(?,?)",
                   (cursor, "回调配置无效或文件权限不安全"))
        return
    db.execute("INSERT INTO watch_deliveries(cursor,binding,due) VALUES(?,?,0)", (cursor, binding))


def _authorized(ws):
    return (not ws.root.is_symlink() and not ws.root.parent.is_symlink()
            and (ws.mode == "personal" or KeyStore().still_authorized(ws)))


def _attempt(db, row):
    from .store import now

    def current():
        ws = workspace()
        if not _authorized(ws) or _target()[0] != row["binding"]:
            return False
        return bool(db.execute("""SELECT 1 FROM watch_events JOIN watch_deliveries USING(cursor)
                                WHERE cursor=? AND attempts=? AND closed IS NULL
                                AND json_extract(body,'$.expires_at')>?""",
                               (row["cursor"], row["attempts"] + 1, now().isoformat())).fetchone())

    try:
        if not current():
            return 0
        binding, url, key = _target()
        if binding != row["binding"]:
            return 0
        event = dict(json.loads(row["body"]), cursor=row["cursor"])
        body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
        stamp = str(int(now().timestamp()))
        prefix = f"{event['event_id']}.{stamp}.".encode()
        signature = base64.b64encode(hmac.digest(key, prefix + body, "sha256")).decode()
        headers = {"Content-Type": "application/json", "webhook-id": event["event_id"],
                   "webhook-timestamp": stamp, "webhook-signature": "v1," + signature}
        return post(url, body, headers, current=current)
    except (ValueError, RecursionError, FileNotFoundError):
        return 0
    except OSError:
        return -1


def drain():
    from .store import _db, now

    if not _authorized(workspace()):
        return
    with _db() as db:
        # New events are due immediately. Backoff retries belong to a later scan.
        with db:
            cutoff = now()
            db.execute("""UPDATE watch_deliveries SET due=NULL
                        WHERE due IS NOT NULL AND EXISTS (
                            SELECT 1 FROM watch_events e WHERE e.cursor=watch_deliveries.cursor
                            AND (e.closed IS NOT NULL OR json_extract(e.body,'$.expires_at')<=?))""",
                       (cutoff.isoformat(),))
        while True:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not _authorized(workspace()):
                    return
                at = now()
                row = db.execute("""SELECT cursor,body,attempts,binding
                    FROM watch_deliveries JOIN watch_events USING(cursor)
                    WHERE due<=? AND closed IS NULL AND json_extract(body,'$.expires_at')>?
                    ORDER BY json_extract(body,'$.reason') IS 'risk' DESC,cursor LIMIT 1""",
                                 (cutoff.timestamp(), at.isoformat())).fetchone()
                if not row:
                    return
                # A lease recovers abandoned attempts after a process exits.
                db.execute("UPDATE watch_deliveries SET attempts=attempts+1,due=? WHERE cursor=?",
                           (at.timestamp() + 30, row["cursor"]))
            status = _attempt(db, row)
            error = due = None
            if not status:
                error = "授权、回调目标或事件已失效"
            elif not 200 <= status < 300:
                error = "回调失败，等待重试"
                due = now().timestamp() + min(60, 5 * 2**min(4, row["attempts"]))
            with db:
                db.execute("UPDATE watch_deliveries SET due=?,error=? WHERE cursor=? AND attempts=?",
                           (due, error, row["cursor"], row["attempts"] + 1))


def schedule():
    ws = workspace()
    if not (ws.root / "watch-webhook.json").is_file():
        return

    def run():
        with _QUEUE_LOCK:
            _QUEUED.remove(ws)
        try:
            with bind_workspace(lambda: ws):
                drain()
        except (sqlite3.Error, AuthError, OSError):
            # Keep undelivered rows for the next authenticated scan.
            return

    # Coalesce only queued work. A scan during an active delivery can add a new risk.
    with _QUEUE_LOCK:
        if ws not in _QUEUED:
            _POOL.submit(run)
            _QUEUED.add(ws)
