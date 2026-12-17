"""User-reported orders and fills, kept separate from broker statements."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .market.dossier import canonical_symbol
from .market.session import CN_TZ


class Memo(BaseModel, extra="forbid"):
    ref: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    account_key: str
    symbol: str
    direction: Literal["BUY", "SELL"]
    state: Literal["PENDING", "FILLED"]
    shares: int = Field(strict=True, gt=0, le=10**12)
    price: Decimal = Field(gt=0, max_digits=16, decimal_places=6)


def outstanding(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_memos'").fetchone():
        return []
    return [dict(r) for r in conn.execute("SELECT * FROM execution_memos WHERE closed IS NULL")]


def matches(conn, item):
    rows = conn.execute(
        "SELECT shares, price FROM trade_records WHERE trade_date=? AND account_key=? AND symbol=? AND direction=?",
        (item["day"], item["account_key"], item["symbol"], item["direction"]),
    )
    return sum(Decimal(q) == item["shares"] and Decimal(p) == Decimal(item["price"]) for q, p in rows)


def reconcile(conn, day):
    open_items = outstanding(conn)
    for item in open_items:
        if item["day"] != day or item["state"] != "FILLED" or item["baseline"] is None:
            continue
        if matches(conn, item) == item["baseline"] + 1:
            conn.execute("UPDATE execution_memos SET closed='matched' WHERE ref=?", (item["ref"],))


def record_memo(db, memo):
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if set(memo) == {"resolve"}:
            ref = memo["resolve"]
            if not any(r["ref"] == ref for r in outstanding(conn)):
                raise ValueError("未找到该工作区的待核对备忘")
            conn.execute("UPDATE execution_memos SET closed='manual' WHERE ref=?", (ref,))
            return {"resolved": ref}
        try:
            item = Memo.model_validate(memo).model_dump(mode="json")
        except ValidationError:
            raise ValueError("请核对备忘编号、账户、代码、方向、状态、数量和价格") from None
        item["day"] = datetime.now(CN_TZ).date().isoformat()
        item["symbol"] = canonical_symbol(item["symbol"])
        if item["account_key"] not in db.sync_status(conn)["last_broker_sync_at"]:
            raise ValueError("该账户不在当前工作区最近一次完整快照中")
        conn.execute("""CREATE TABLE IF NOT EXISTS execution_memos (
            ref TEXT PRIMARY KEY, day TEXT, account_key TEXT, symbol TEXT, direction TEXT,
            state TEXT, shares INTEGER, price TEXT, baseline INTEGER, closed TEXT)""")
        if conn.execute("SELECT 1 FROM execution_memos WHERE ref=?", (item["ref"],)).fetchone():
            raise ValueError("备忘编号已使用，请先核对原记录")
        item["baseline"] = matches(conn, item)
        # Once ambiguous, both memos require manual resolution even after a later resync.
        for other in outstanding(conn):
            if (all(other[k] == item[k] for k in ("day", "account_key", "symbol", "direction", "shares"))
                    and Decimal(other["price"]) == Decimal(item["price"])):
                conn.execute("UPDATE execution_memos SET baseline=NULL WHERE ref=?", (other["ref"],))
                item["baseline"] = None
        conn.execute("""INSERT INTO execution_memos VALUES
            (:ref,:day,:account_key,:symbol,:direction,:state,:shares,:price,:baseline,NULL)""", item)
        return {"recorded": item["ref"], "positions_recent": False}
