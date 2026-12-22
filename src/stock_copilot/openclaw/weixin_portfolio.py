"""Per-requester Weixin portfolio reads. Never expose provider identifiers to chat."""

import re
import secrets
import time

from ..auth import bind_workspace
from ..ledger_db import LedgerDatabase, SyncRejected
from ..sync import oauth, tzzb_adapter

READ = {"我的持仓", "今日流水", "同步账本", "盘后复盘", "账本分析"}
VERBS = READ | {"开启账本分析", "关闭账本分析", "确认分析", "确认变更", "取消变更"}
CONSENT = "以后查询或复盘时，只读同步总资产、可用资金、持仓、成本、盈亏和当日流水，助理可把去掉账户标识的数据交给模型分析。发「关闭账本分析」停用。"
DISABLED = "账本分析未开启。请发「开启账本分析」并在原私聊确认。"
RETRY = "同步未完成，保留原快照。请检查投资账本的授权与同步时间，再发「同步账本」。"
EXPIRED = "授权或确认已失效，请重新发起。"


def available(settings, actor):
    if not settings.contacts:
        return False
    if settings.contacts.owner_portfolio:
        return actor == settings.actor
    return bool(settings.mobile and not settings.mobile.verify_only)


def enable(db, actor, family):
    db.execute("INSERT OR REPLACE INTO wx_portfolio VALUES(?,?,?,1,NULL,0)",
               (actor, family, secrets.token_hex(12)))


def prepare(ledger, db, proof, verb, ref, now):
    session = ledger.session(db, proof)
    if not session:
        return {"text": "请先发「投资接入」并完成本人连接。"}
    ws, family = session
    actor = ledger.actor
    grant = db.execute("SELECT * FROM wx_portfolio WHERE actor=? AND family=?", (actor, family)).fetchone()
    if verb == "关闭账本分析":
        db.execute("DELETE FROM wx_portfolio WHERE actor=?", (actor,))
        return {"cancel_pending": True, "text": "已关闭账本分析，未完成的接入已取消，已存账本保留。如需撤销同花顺授权，请在同花顺办理。"}
    if verb == "取消变更":
        db.execute("UPDATE wx_portfolio SET action=NULL WHERE actor=? AND family=?", (actor, family))
        return {"text": "已取消。"}
    if not files_ok(ws):
        if not ledger.config:
            return {"text": "没有可用的完整账本。新账本授权暂未开放。"}
        return {"text": "没有可用的完整账本。首次接入请发「授权账本」。"}
    if verb == "开启账本分析":
        if grant and grant["enabled"]:
            return {"text": "账本分析已开启。发「我的持仓」查看。"}
        action = secrets.token_hex(12)
        db.execute("INSERT OR REPLACE INTO wx_portfolio VALUES(?,?,?,0,?,?)",
                   (actor, family, secrets.token_hex(12), action, now+300))
        return {"text": CONSENT+"\n同意请在 5 分钟内回复「确认」，或回复「取消」。", "analysisAction": action}
    confirm = verb in {"确认分析", "确认变更"}
    if confirm:
        if not grant or not ref or ref != grant["action"] or grant["expires"] <= now:
            return {"text": EXPIRED}
        if verb == "确认分析" and not grant["enabled"]:
            enable(db, actor, family)
            return {"text": "已开启账本分析。发「我的持仓」查看。"}
    if not grant or not grant["enabled"]:
        return {"text": DISABLED}
    if (confirm and verb != "确认变更") or (not confirm and ref):
        return {"text": EXPIRED}
    if grant["action"] and grant["expires"] > now and not confirm:
        return {"text": "请先核对账户变更。若未收到核对消息，请在 5 分钟后发「同步账本」。"}
    if confirm:
        db.execute("UPDATE wx_portfolio SET action=NULL WHERE actor=?", (actor,))
    deadline = min(now+110, grant["expires"]) if confirm else now+110
    return {"portfolio": (session, grant["epoch"], verb, ref, deadline)}


def files_ok(ws):
    files = (ws.db_path, ws.root / "tzzb.json")
    return (not ws.root.is_symlink() and not ws.root.parent.is_symlink()
            and not (ws.root / "tzzb.lock").is_symlink()
            and all(not f.is_symlink() and f.is_file() and f.stat().st_size for f in files))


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


def render(batch, report, verb):
    positions = verb != "今日流水"
    trades = verb != "我的持仓"
    lines = [f"同花顺快照 {batch.snapshot_date} · {len(batch.accounts)} 个账户"]
    if not report["positions_recent"]:
        lines.append("券商数据滞后、时间未知或有未核对记录。仅供历史参考，不能当作当前持仓或完整流水。")
    lines.append("未核验可卖数量。")

    def value(n):
        return "未知" if n is None else format(n, "f")

    def money(n):
        return "未知" if n is None else f"{n:,.2f} 元"

    def balances(assets, funds):
        return f"总资产 {money(assets)} · 可用资金 {money(funds)}"

    if positions and len(batch.accounts) > 1:
        # Batch totals skip missing amounts. Never label a partial sum as the full balance.
        assets = batch.total_asset_cny if all(s.total_asset is not None for s in batch.accounts) else None
        funds = batch.total_cash_cny if all(s.cash_balance is not None for s in batch.accounts) else None
        lines.append("合计 · " + balances(assets, funds))

    for i, snap in enumerate(batch.accounts, 1):
        age = report["broker_age_seconds"][snap.account.account_key]
        stamp = "未知" if age is None else f"{age//60} 分钟前"
        lines.append(f"账户 {i} · 券商更新 {stamp} · 当日盈亏 {value(snap.daily_pnl)}")
        holdings = [p for p in snap.positions if p.shares > 0 and not p.is_cleared]
        if positions:
            lines.append(balances(snap.total_asset, snap.cash_balance))
            lines.append(f"持仓 {len(holdings)} 项")
            for p in holdings:
                if not re.fullmatch(r"[0-9]{5,6}(?:\.(?:SH|SZ|BJ|HK))?", p.symbol):
                    lines.append("证券代码异常，未展示该项。")
                    continue
                lines.append(f"{p.symbol} {value(p.shares)} 股/份 · 成本 {value(p.cost_price)}"
                             f" · 现价 {value(p.current_price)} · 持有盈亏 {value(p.holding_pnl)}")
            total = sum(p.market_value for p in holdings)
            if total > 0:
                largest = max(p.market_value for p in holdings)
                lines.append(f"集中度提醒：最大单项占该账户持仓市值 {largest/total:.1%}。")
            if snap.total_liability and snap.total_liability > 0:
                lines.append("存在负债，请核对杠杆风险。")
        if trades:
            lines.append(f"快照当日流水 {len(snap.today_trades)} 笔")
            for trade in snap.today_trades:
                direction = {"BUY":"买入","SELL":"卖出","OTHER":"其他"}[trade.direction]
                if re.fullmatch(r"[0-9]{5,6}(?:\.(?:SH|SZ|BJ|HK))?", trade.symbol):
                    lines.append(f"{trade.symbol} {direction} {value(trade.shares)} 股/份 · 价格 {value(trade.price)}")
                else:
                    lines.append("流水代码异常，未展示该笔。")
    text = "\n".join(lines)
    return text if len(text) <= 1600 else text[:1560].rsplit("\n", 1)[0]+"\n内容较多，仅展示部分，请在投资账本查看全部。"


def sync(ledger, proof, session, epoch, verb, ref, deadline):
    ws, family = session
    service = ledger.service

    def valid(db):
        return (time.time() < deadline and ledger.session(db, proof) == session and files_ok(ws)
                and db.execute("SELECT 1 FROM wx_portfolio WHERE actor=? AND family=? AND epoch=? AND enabled=1 "
                               "AND (action IS NULL OR expires<=unixepoch())",
                               (ledger.actor, family, epoch)).fetchone())

    try:
        if not files_ok(ws):
            return {"text": EXPIRED}
        with bind_workspace(lambda: ws), oauth.broker_lock().acquire(timeout=2):
            with service.db() as db:
                if not valid(db):
                    return {"text": EXPIRED}
            store = LedgerDatabase(ws.db_path)
            try:
                batch = tzzb_adapter._authorized_fetch()
            except oauth.BrokerError:
                with service.db() as db:
                    if valid(db):
                        store.record_failure(RETRY)
                return {"text": RETRY}
            # Never hold the shared authorization DB lock over a broker call.
            with service.db() as db:
                if not valid(db):
                    return {"text": EXPIRED}
                try:
                    report = store.save_batch(batch, confirm_accounts=ref or None)
                except SyncRejected as error:
                    report = error.report
                    if not report.get("confirmation_token"):
                        return {"text": RETRY}
                    if verb == "账本分析":
                        return {"text": "账户有变化，已保留原快照。请在原私聊发「同步账本」核对。"}
                    action = report["confirmation_token"]
                    db.execute("UPDATE wx_portfolio SET action=?,expires=unixepoch()+300 WHERE actor=?",
                               (action, ledger.actor))
                    return {"text": differences(report)+"\n请核对投资账本，确认变更后回复「确认」重新同步。"
                            "不确定请回复「取消」。", "changeAction": action}
                return {"text": render(batch, report, verb)}
    except Exception:
        return {"text": RETRY}
