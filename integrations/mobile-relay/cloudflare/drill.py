"""Provision the drill only. The entire rehearsal runs in the original WeChat DM."""
import argparse
import json
import os
import secrets
import stat
from pathlib import Path

from stock_copilot.openclaw.admission import digest
from stock_copilot.openclaw.mobile_ledger import MobileConfig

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "config", "weixin"])
    parser.add_argument("--investor-file", type=Path)
    args = parser.parse_args()
    try:
        config = installation(Path.home() / ".stock-nano-drill.key", args.action == "init")
        if args.action == "weixin":
            if not args.investor_file or not args.investor_file.is_absolute() or not args.investor_file.is_file():
                parser.error("请指定当前插件 investorFile 的绝对路径。")
            target = str(args.investor_file) + ".drill.json"
            with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as output:
                json.dump({"drillKey": config.secret}, output)
        else:
            print(json.dumps(dict(mode="drill", origin=SITE, client_id=CLIENT, installations=[digest(config.secret)])))
    except FileExistsError:
        parser.error("文件已存在，未覆盖。")
    except (ValueError, OSError):
        parser.error("请检查演练密钥和文件权限。")


if __name__ == "__main__":
    main()
