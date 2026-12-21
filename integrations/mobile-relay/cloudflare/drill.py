"""Operator-only synthetic phone rehearsal. Never contact the broker or the investor."""
import argparse
import asyncio
import getpass
import json
import os
import re
import secrets
import stat
from pathlib import Path

import httpx2
from mcp.client.auth.oauth2 import PKCEParameters
from pydantic import TypeAdapter

from stock_copilot.openclaw.admission import digest
from stock_copilot.openclaw.mobile_ledger import MobileConfig
from stock_copilot.openclaw.relay import Nonce

SITE = "https://stock.nanoo.app"
CLIENT = "stock-copilot-drill-v1"


def installation(file, create):
    if create:
        with os.fdopen(os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
            out.write(secrets.token_urlsafe(32))
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError
        return MobileConfig(origin=SITE, client_id=CLIENT, secret=src.read(44))


async def run(config):
    state, claim = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = PKCEParameters.generate().code_challenge
    response = await config.post("/start", client_id=CLIENT, state=state,
                                 claim_sha256=digest(claim), challenge=challenge)
    ticket = TypeAdapter(Nonce).validate_python(response.raise_for_status().json()["ticket"])
    receipt = dict(ticket=ticket, claim=claim)
    print("请用自己的手机在 5 分钟内打开一次性演练链接。只选模拟同意或模拟拒绝。不要转发。")
    print(f"{SITE}/open?ticket={ticket}")
    try:
        phrase = getpass.getpass("输入手机上的 8 位演练核对数字，拒绝或取消请直接回车：")
        if not phrase:
            status = (await config.post("/cancel", **receipt)).status_code
            if status not in (200, 404):
                raise ValueError
            return "已取消演练。" if status == 200 else "回执已失效，可能已拒绝或过期。"
        if not re.fullmatch(r"[0-9]{8}", phrase):
            raise ValueError
        response = await config.post("/collect", **receipt, phrase=phrase)
        if response.raise_for_status().json() != {"state": state, "code": "drill-" + challenge}:
            raise ValueError
        if (await config.post("/collect", **receipt, phrase=phrase)).status_code != 404:
            raise ValueError
        return "演练通过。回调内容匹配，重复领取已拒绝。未登录同花顺，未读写账本。"
    except (Exception, KeyboardInterrupt):
        await config.post("/cancel", **receipt)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "config", "phone"])
    args = parser.parse_args()
    try:
        config = installation(Path.home() / ".stock-nano-drill.key", args.action == "init")
        if args.action == "phone":
            if not os.isatty(0) or not os.isatty(1):
                raise ValueError
            print(asyncio.run(run(config)))
        else:
            print(json.dumps(dict(mode="drill", origin=SITE, client_id=CLIENT, installations=[digest(config.secret)])))
    except FileExistsError:
        parser.error("演练密钥已存在。用 config 重新输出站点配置。")
    except (ValueError, OSError, KeyError, TypeError, EOFError, KeyboardInterrupt, httpx2.HTTPError):
        parser.error("演练未通过。检查私有密钥、站点绑定、演练模式和网络后重试。")


if __name__ == "__main__":
    main()
