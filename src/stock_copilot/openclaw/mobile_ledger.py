"""Initial and renewed ledger authorization from a verified DM. All network calls are outbound."""

import asyncio
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from filelock import FileLock
from mcp.client.auth.oauth2 import PKCEParameters
from pydantic import Field, TypeAdapter

from ..auth import Workspace, save_private_json
from ..config import private_dir
from ..ledger_db import LedgerDatabase, position_freshness
from ..models import SyncBatchResult
from ..sync import oauth, tzzb_adapter
from .admission import digest
from .relay import Nonce, Registration

VERBS = {"初始化进度", "继续初始化", "账本进度", "授权账本", "核对授权", "确认账本", "账户不符", "取消账本"}
UNAVAILABLE = "手机账本授权尚未开放。请勿发送密码、短信验证码或网页地址。"
RETRY = "本次接入未完成，请重新申请接入投资账本。"
CHECKING = "正在核验账户，尚未保存。稍后发「账本进度」查看结果。"


class MobileConfig(Registration):
    secret: Nonce = Field(repr=False)

    async def post(self, path, **payload):
        async with httpx2.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            return await asyncio.wait_for(client.post(self.origin + path, json=payload,
                headers={"Authorization": "Bearer " + self.secret}), timeout=6)


@dataclass(repr=False)
class Pending:
    ws: Workspace
    family: str
    deadline: float
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    claim: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    pkce: PKCEParameters = field(default_factory=PKCEParameters.generate)
    ticket: str = ""
    action: str = ""
    renewal: tuple[str, frozenset[str]] | None = None
    workspace_access: bool = False
    job: asyncio.Task | None = None
    record: dict | None = None
    batch: SyncBatchResult | None = None
    report: dict | None = None
    message: str = ""


def differences(report):
    def labels(keys):
        result = []
        for key in keys:
            kind, _, value = key.partition(":")
            name = {"common":"普通", "rzrq":"两融", "manual":"手工"}.get(kind, "其他")
            tail = "尾号 " + value[-4:] if re.fullmatch(r"[0-9]{8,}", value) else "（标识隐藏）"
            result.append(name + tail)
        return "、".join(result) or "无"

    return ("账户有变化，保留原快照。\n减少：" + labels(report["missing_accounts"])
            + "\n新增：" + labels(report["added_accounts"]))


def summary(flow, guided=False):
    batch = flow.batch
    lines = [f"同花顺 · 快照 {batch.snapshot_date} · 共 {len(batch.accounts)} 个账户"]
    for i, snap in enumerate(batch.accounts, 1):
        kind = {"common": "普通", "rzrq": "两融", "manual": "手工"}[snap.account.account_type]
        key = snap.account.account_key.partition(":")[2]
        suffix = " · 标识尾号 " + key[-4:] if re.fullmatch(r"[0-9]{8,}", key) else ""
        count = sum(not p.is_cleared and p.shares > 0 for p in snap.positions)
        stamp = snap.last_broker_sync_at or ""
        try:
            stamp = datetime.fromisoformat(stamp).isoformat(" ", timespec="seconds") if len(stamp) > 10 else "未知"
        except ValueError:
            stamp = "未知"
        lines.append(f"{kind}账户 {i}{suffix} · {count} 项持仓 · 券商更新 {stamp}")
    if not position_freshness(flow.report)["positions_recent"]:
        lines.append("券商时间滞后或未知，不能当作当前持仓。")
    if guided:
        if flow.renewal:
            previous = flow.renewal[1]
            current = flow.report["last_broker_sync_at"].keys()
            if current != previous:
                lines.append(differences({"missing_accounts": sorted(previous - current),
                                          "added_accounts": sorted(current - previous)}))
            else:
                lines.append("账户与原账本一致。")
            lines.append("本次仅更换同花顺只读授权，保留原快照和记忆。同步时如有账户减少或替换，还需核对。"
                         "\n以上全是你的账户吗？回复「确认」更新授权，不确定请回复「取消」。")
            return {"text": "\n".join(lines), "action": flow.action}
        if flow.workspace_access:
            lines.append("保存后工作区自动启用全部工具，包括账本分析和投资记忆。信息可交给模型处理。")
        lines.append("以上全是你的账户吗？\n回复「确认」保存只读授权和账本。不确定请回复「取消」。")
        return {"text": "\n".join(lines), "action": flow.action}
    lines.append("全部是你的账户吗？确认后才保存只读授权和账本。\n只发一行，不确定请选「账户不符」。")
    lines.extend([f"确认账本 {flow.action}", f"账户不符 {flow.action}"])
    return "\n".join(lines)


def broker_files(ws):
    files = (ws.db_path, ws.root / "tzzb.json")
    return (not ws.root.is_symlink() and not ws.root.parent.is_symlink()
            and not (ws.root / "tzzb.lock").is_symlink()
            and not any(Path(str(ws.db_path) + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal"))
            and all(not f.is_symlink() and f.is_file() and f.stat().st_size for f in files))


def renewal_baseline(ws):
    """Bind a recovery card to the failed grant and the last saved account set."""
    path = ws.root / "tzzb.json"
    try:
        if not broker_files(ws) or oauth.broker_auth(path) != "needs_reauthorization":
            return None
        with closing(sqlite3.connect(ws.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            keys = frozenset(row[0] for row in db.execute("""SELECT account_key FROM daily_account_snapshots
                WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM daily_account_snapshots)"""))
        if keys:
            return digest(path.read_text(encoding="utf-8")), keys
    except (OSError, ValueError, sqlite3.Error):
        return None


def may_enroll(ws):
    # An authorized workspace can already contain watch plans before its first broker login.
    if ws.root.parent.is_symlink():
        return False
    if not os.path.lexists(ws.root):
        return True
    if (not ws.root.is_dir() or ws.root.is_symlink() or os.path.lexists(ws.root / "tzzb.json")
            or (ws.root / "tzzb.lock").is_symlink()
            or any(Path(str(ws.db_path) + suffix).is_symlink() for suffix in ("", "-wal", "-shm", "-journal"))):
        return False
    if not ws.db_path.exists():
        return True
    if not ws.db_path.is_file():
        return False
    try:
        with closing(sqlite3.connect(ws.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            return not db.execute("""SELECT account_key FROM accounts
                UNION ALL SELECT account_key FROM daily_account_snapshots
                UNION ALL SELECT account_key FROM daily_position_snapshots
                UNION ALL SELECT account_key FROM trade_records
                UNION ALL SELECT report_json FROM sync_state
                WHERE json_extract(report_json, '$.status') IS NOT 'failed'
                   OR json_extract(report_json, '$.latest_snapshot_date') IS NOT NULL LIMIT 1""").fetchone()
    except sqlite3.Error:
        return False


def publish(flow, authorized):
    # A first-time user has no directory. Publish the two verified files in a single rename.
    ws = flow.ws
    with TemporaryDirectory(dir=private_dir(ws.root.parent)) as tmp:
        staging = Workspace(Path(tmp) / "first", ws.user_id)
        credentials = staging.root / "tzzb.json"
        save_private_json(credentials, flow.record)
        db = LedgerDatabase(staging.db_path)
        db.save_batch(flow.batch)
        staging.db_path.chmod(0o600)
        report = db.sync_status()
        if (report["status"] != "complete" or report["latest_snapshot_date"] != flow.batch.snapshot_date
                or report["last_broker_sync_at"] != flow.report["last_broker_sync_at"]
                or db.get_summary_counts(flow.batch.snapshot_date)["account_snapshots"] != len(flow.batch.accounts)
                or json.loads(credentials.read_bytes()) != flow.record
                or not may_enroll(ws) or not authorized() or time.monotonic() >= flow.deadline
                or (flow.record["expires_at"] is not None and flow.record["expires_at"] <= time.time())):
            raise ValueError
        if not os.path.lexists(ws.root):
            staging.root.rename(ws.root)
            return
        # Keep existing plans and memos. Never replace another credential or a saved account.
        with FileLock(ws.root / "tzzb.lock", timeout=0):
            target = LedgerDatabase(ws.db_path)
            ws.db_path.chmod(0o600)
            dest = ws.root / "tzzb.json"
            linked = False
            try:
                with target._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                        raise ValueError
                    target._replace_snapshot(conn, flow.batch)
                    target._record(conn, report)
                    if not authorized() or time.monotonic() >= flow.deadline:
                        raise ValueError
                    os.link(credentials, dest)
                    linked = True
            except Exception:
                if linked:
                    dest.unlink()
                raise


class MobileLedger:
    """One instance per verified route. Pending state stays on the service event loop."""

    def __init__(self, service, actor):
        self.actor = actor
        self.service = service
        self.config = service.settings.mobile
        self.pending: Pending | None = None

    def drop(self, state):
        flow = self.pending
        if flow and flow.state == state:
            self.pending = None
            if flow.job and flow.job is not asyncio.current_task():
                flow.job.cancel()

    async def cancel(self):
        flow = self.pending
        if not flow:
            return
        self.drop(flow.state)
        if flow.ticket and not flow.action:
            try:
                await self.config.post("/cancel", ticket=flow.ticket, claim=flow.claim)
            except (httpx2.HTTPError, TimeoutError):
                pass  # Local cancellation is final even if the remote ticket must time out.

    def session(self, db, proof=None):
        row = db.execute(
            "SELECT uid,family,access FROM grants JOIN verified USING(actor,family) "
            "JOIN applications USING(actor) WHERE actor=? AND status='approved' "
            "AND expires>unixepoch() AND deadline>unixepoch()", (self.actor,)).fetchone()
        if row and self.service.settings.contacts and self.service.family_scopes(db, self.actor, row["family"]) != ["workspace"]:
            return None
        if row and (proof is None or (re.fullmatch(r"[a-f0-9]{64}", proof)
                                     and secrets.compare_digest(proof, row["access"]))):
            ws = self.service.workspace_for(row["uid"])
            if ws:
                return ws, row["family"]

    def progress(self, ws, proof):
        flow = self.pending
        if flow and time.monotonic() < flow.deadline:
            with self.service.db() as db:
                if self.session(db, proof) == (ws, flow.family):
                    if flow.action:
                        return "confirm_accounts"
                    if flow.job:
                        return "checking"
                    if flow.ticket:
                        return "waiting_for_broker"

    def current(self, flow):
        if self.pending is not flow or time.monotonic() >= flow.deadline:
            return False
        with self.service.db() as db:
            if self.session(db) != (flow.ws, flow.family):
                return False
            if flow.renewal:
                return renewal_baseline(flow.ws) == flow.renewal
            return self.config.verify_only or may_enroll(flow.ws)

    async def start(self, ws, family, guided, renewal):
        flow = self.pending = Pending(ws, family, time.monotonic() + 300, renewal=renewal)
        asyncio.get_running_loop().call_later(300, self.drop, flow.state)
        try:
            purpose = {"purpose": "verify"} if self.config.verify_only else {}
            response = await self.config.post("/start", client_id=self.config.client_id,
                state=flow.state, challenge=flow.pkce.code_challenge, claim_sha256=digest(flow.claim), **purpose)
            flow.ticket = TypeAdapter(Nonce).validate_python(response.raise_for_status().json()["ticket"])
            if not self.current(flow):
                self.drop(flow.state)
                return RETRY
        except (httpx2.HTTPError, TimeoutError, KeyError, TypeError, ValueError):
            self.drop(flow.state)
            return "暂时无法创建手机授权，请稍后重新申请接入投资账本。"
        if guided and not self.config.verify_only:
            return {"phone": True, "text": (
                "点链接，用刚才同步账本的同花顺账号授权，只选只读权限。\n"
                "完成后点「复制整条指令」，回这里粘贴发送。请在 5 分钟内确认账户。\n"
                "请勿转发链接或发送短信验证码。可回复「取消」。\n"
                f"{self.config.origin}/open?ticket={flow.ticket}")}
        if self.config.verify_only:
            text = ("本次仅验证真实授权，不查询或保存账本。\n"
                    "5 分钟内点链接，在同花顺确认只读权限。复制整条指令回这里发送。\n"
                    "勿转发或发送短信验证码。可发「取消账本」。\n"
                    f"{self.config.origin}/open?ticket={flow.ticket}")
            return {"phone": True, "text": text.replace("「取消账本」", "「取消」")} if guided else text
        return ("点下方链接，只在同花顺官网登录。完成后复制整条指令，回这里发送。\n"
                "请在 5 分钟内确认账户。勿转发链接或发送短信验证码。可发「取消账本」。\n"
                f"{self.config.origin}/open?ticket={flow.ticket}")

    async def verify(self, flow, phrase):
        try:
            response = await self.config.post("/collect", ticket=flow.ticket, claim=flow.claim, phrase=phrase)
            if not self.current(flow):
                self.drop(flow.state)
                return
            if response.status_code == 409:
                flow.message = "还没收到授权。请先在手机上完成授权，再复制整条指令发回这里。"
                return
            if response.status_code == 403:
                flow.message = "核对数字不匹配。请从你刚打开的结果页重新复制整条指令。"
                return
            if response.status_code == 404:
                flow.message = "本次授权已失效，请重新申请接入投资账本。"
                flow.ticket = ""
                return
            data = response.raise_for_status().json()
            if data["state"] != flow.state or not re.fullmatch(r"[!-~]{1,4096}", data["code"]):
                raise ValueError
            if self.config.verify_only:
                explicit = await asyncio.to_thread(oauth.verify_code_scope, self.config.client_id,
                    self.config.callback, data["code"], flow.pkce.code_verifier)
                if not self.current(flow):
                    self.drop(flow.state)
                    return
                flow.ticket = ""
                flow.message = ("授权验证通过，同花顺已确认只读权限。" if explicit else
                                "授权回调和换票成功。同花顺未返回权限字段，无法单独核实只读范围。")
                flow.message += "未查询或保存账本，未保留令牌。"
                return
            record = await asyncio.to_thread(oauth.exchange_code, self.config.client_id,
                self.config.callback, data["code"], flow.pkce.code_verifier)
            if not self.current(flow):
                self.drop(flow.state)
                return
            batch = await asyncio.wait_for(tzzb_adapter._fetch(record["access_token"]), timeout=90)
            if not self.current(flow):
                self.drop(flow.state)
                return
            report = LedgerDatabase._check_batch(batch, {
                "latest_snapshot_date": None, "last_success_at": None, "last_broker_sync_at": {}}, None)
            if report["status"] != "complete":
                raise ValueError
            flow.record, flow.batch, flow.report = record, batch, report
            flow.action = secrets.token_hex(6)
        except Exception:
            # Broker and network errors may contain access tokens or account labels.
            flow.message = ("授权验证未通过。未查询或保存账本。" if self.config.verify_only else
                            "未能核验完整账本，不能视为空仓。请检查同花顺账户绑定、授权及网络。未保存，请重新申请接入投资账本。")
            flow.ticket = ""
        finally:
            flow.job = None

    async def command(self, verb, ref, proof, guided=False):
        with self.service.db() as db:
            session = self.session(db, proof)
            if not session:
                return "请先申请投资接入并完成本人连接。"
            ws, family = session
            flow = self.pending
            if flow and (session != (flow.ws, flow.family) or time.monotonic() >= flow.deadline):
                self.drop(flow.state)
                flow = None
            renewal = None
            if self.config and self.config.verify_only:
                if verb in {"确认账本", "账户不符"}:
                    return "本次仅验证授权，不保存账本。"
            elif not may_enroll(ws):
                if guided and self.service.settings.contacts and self.config:
                    renewal = renewal_baseline(ws)
                if not renewal or (flow and flow.renewal != renewal):
                    if flow:
                        self.drop(flow.state)
                    return ledger_status(ws, self.config)
            elif flow and flow.renewal:
                self.drop(flow.state)
                return RETRY
            if not self.config:
                return "独立投资工作区已连接。" + ledger_status(ws, self.config)
            if verb in {"确认账本", "账户不符"}:
                if not flow or not flow.action or ref != flow.action:
                    return "本次确认无效或已过期。请重新申请接入投资账本。"
                self.drop(flow.state)
                if verb == "账户不符":
                    return "已丢弃本次授权和快照，请核对同花顺登录身份后再申请接入投资账本。"
                try:
                    if flow.record["expires_at"] is not None and flow.record["expires_at"] <= time.time():
                        return RETRY
                    if flow.renewal:
                        # Only replace credentials. The regular sync still checks account changes.
                        with FileLock(ws.root / "tzzb.lock", timeout=0):
                            if (renewal_baseline(ws) != flow.renewal or self.session(db, proof) != session
                                    or time.monotonic() >= flow.deadline):
                                return RETRY
                            save_private_json(ws.root / "tzzb.json", flow.record)
                        return "已更新同花顺只读授权，保留原账本和记忆。尚未同步新快照，请重新查询持仓。"
                    publish(flow, lambda: self.session(db, proof) == session)
                except Exception:
                    return "保存未完成，未替换已有数据。请重新申请接入投资账本。"
                if flow.workspace_access:
                    return f"已核验并保存 {flow.batch.snapshot_date} 首批账本，工作区已就绪。可以直接询问持仓和投资记忆。"
                return f"已核验并保存 {flow.batch.snapshot_date} 首批账本。快照不代表最新持仓。"
        if verb == "取消账本" and not ref:
            await self.cancel()
            return "已取消本次接入，未保存账本。同花顺侧的授权请在官方页面管理。"
        if verb == "授权账本" and not ref and (not flow or (flow.message and not flow.ticket)):
            return await self.start(ws, family, guided, renewal)
        if not flow:
            if verb == "核对授权":
                return RETRY
            return "独立投资工作区已连接。" + ledger_status(ws, self.config)
        if self.config.verify_only and not flow.ticket and verb == "核对授权":
            return "本次验证已结束。发「账本进度」查看结果。"
        if flow.job:
            return "正在读取账本，完成后会通知你。" if guided else self.checking()
        if flow.action:
            with self.service.db() as db:
                flow.workspace_access = self.service.family_scopes(db, self.actor, family) == ["workspace"]
            return summary(flow, guided)
        if verb == "核对授权" and flow.ticket and re.fullmatch(r"[0-9]{8}", ref):
            flow.message = ""
            flow.job = asyncio.create_task(self.verify(flow, ref))
            # A slow check keeps running. Recheck the original DM's access before showing accounts.
            # The guided Weixin sender waits in the background, off the incoming message loop.
            done, _ = await asyncio.wait({flow.job}, timeout=None if guided else 2)
            if not done:
                return self.checking()
            if self.pending is not flow:
                return "本次授权已结束。请重新申请接入投资账本。"
            return await self.command("账本进度", "", proof, guided)
        if guided and flow.ticket:
            return {"phone": True, "text": flow.message or "请使用刚才的链接，授权后复制整条指令发回这里。"}
        return flow.message or "请打开刚才的链接，授权后复制整条指令发回这里。重试请先取消本次接入，再提出申请。"

    def checking(self):
        return "正在验证授权，稍后发「账本进度」查看结果。" if self.config.verify_only else CHECKING


def ledger_status(ws, config, auth=None):
    if config and config.verify_only:
        return "仅验证授权，不查询或保存账本。"
    if not may_enroll(ws):
        if broker_files(ws):
            if auth == "needs_reauthorization":
                return "同花顺只读授权需本人重新办理。原账本和记忆已保留。"
            if auth != "unavailable":
                return "已保存首批账本文件。此状态不代表当前持仓。"
        return "工作区已有数据，已停止首次接入。请联系管理员核实。"
    return "同花顺账本尚未授权。仍可使用行情等无需持仓的功能。" if config else UNAVAILABLE
