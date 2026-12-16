"""Local key administration and request-scoped data roots.

Only a trusted operator with filesystem access may administer keys. Neither a
client-supplied user ID nor an MCP tool argument chooses a workspace.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from .config import data_root, private_dir


class AuthError(Exception):
    """Safe to display without including any credential."""


@dataclass(frozen=True)
class Workspace:
    root: Path
    user_id: str

    @property
    def db_path(self) -> Path:
        return self.root / "portfolio_ledger.db"

    @property
    def memory(self) -> Path:
        return self.root / "memory"


class KeyStore:
    """One random opaque key per stable workspace. Rotation preserves the ID."""

    def __init__(self) -> None:
        self.root = data_root()
        self.path = self.root / "auth.sqlite3"

    @contextmanager
    def _db(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        if create:
            private_dir(self.root)
        elif not self.path.is_file():
            raise AuthError("尚未初始化密钥库，请由管理员执行 auth create-key")
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                if create:
                    self.path.chmod(0o600)
                    db.execute("""CREATE TABLE IF NOT EXISTS api_keys (
                        user_id TEXT PRIMARY KEY NOT NULL,
                        digest BLOB UNIQUE,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )""")
                yield db
        except sqlite3.IntegrityError:
            raise AuthError("此工作区已绑定，请使用 auth rotate 更换密钥") from None
        except sqlite3.Error:
            raise AuthError("无法访问密钥库") from None

    @staticmethod
    def _digest(key: str) -> bytes:
        return hashlib.sha256(key.encode("utf-8")).digest()

    def issue(self, *, rotate: str | None = None) -> dict[str, str]:
        user_id = rotate if rotate is not None else secrets.token_hex(16)
        key = "sc_" + secrets.token_urlsafe(32)
        with self._db(create=rotate is None) as db:
            if rotate is None:
                db.execute(
                    "INSERT INTO api_keys(user_id, digest) VALUES (?, ?)",
                    (user_id, self._digest(key)),
                )
            elif not db.execute(
                "UPDATE api_keys SET digest=? WHERE user_id=?", (self._digest(key), user_id)
            ).rowcount:
                raise AuthError("工作区不存在")
        return {"user_id": user_id, "api_key": key}

    def revoke(self, user_id: str) -> None:
        with self._db() as db:
            if not db.execute(
                "UPDATE api_keys SET digest=NULL WHERE user_id=?", (user_id,)
            ).rowcount:
                raise AuthError("工作区不存在")

    def list_keys(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT user_id, created_at, digest IS NOT NULL FROM api_keys")
            return [
                dict(user_id=uid, created_at=ts, active=bool(active)) for uid, ts, active in rows
            ]

    def authenticate(self, key: str | None) -> Workspace:
        if not key or len(key) > 256:
            raise AuthError("缺少或无效的 API Key，请执行 auth login")
        with self._db() as db:
            row = db.execute(
                "SELECT user_id FROM api_keys WHERE digest=?", (self._digest(key),)
            ).fetchone()
        if not row:
            raise AuthError("API Key 无效或已撤销")
        uid = row[0]
        if not re.fullmatch(r"[0-9a-f]{32}", uid):
            raise AuthError("无效的工作区标识")
        directory = self.root / "users" / uid
        if directory.is_symlink() or directory.parent.is_symlink():
            raise AuthError("工作区路径异常")
        return Workspace(directory, uid)


# The SDK copies ContextVars into synchronous tool workers. A stdio process
# pins the original credential but revalidates it on every tool invocation.
_bound: ContextVar[Callable[[], Workspace] | None] = ContextVar("stock_workspace", default=None)


@contextmanager
def bind_workspace(resolve: Callable[[], Workspace]) -> Iterator[None]:
    token = _bound.set(resolve)
    try:
        yield
    finally:
        _bound.reset(token)


def workspace() -> Workspace:
    resolve = _bound.get()
    if resolve is None:
        raise AuthError("未建立认证上下文，请先执行 auth login")
    return resolve()


@dataclass(frozen=True)
class Credentials:
    key: str | None = field(default=None, repr=False)
    server: str | None = None


def credential_file() -> Path:
    override = os.getenv("STOCK_COPILOT_AUTH_FILE")
    if override:
        return Path(override).expanduser()
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    scope = hashlib.sha256(str(data_root()).encode()).hexdigest()[:24]
    return config_dir / "stock-copilot" / f"{scope}.json"


def save_credentials(credentials: Credentials) -> None:
    save_private_json(credential_file(), {"key": credentials.key, "server": credentials.server})


def save_private_json(target: Path, payload: dict) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def has_env_credentials() -> bool:
    return "STOCK_COPILOT_API_KEY" in os.environ or bool(os.getenv("STOCK_COPILOT_SERVER"))


def credentials() -> Credentials:
    # Never send a cached local key to a server chosen by an environment override.
    if has_env_credentials():
        return Credentials(
            os.environ.get("STOCK_COPILOT_API_KEY", ""), os.getenv("STOCK_COPILOT_SERVER") or None
        )
    path = credential_file()
    if not path.exists():
        return Credentials()
    try:
        if path.is_symlink() or (os.name == "posix" and path.stat().st_mode & 0o077):
            raise AuthError("CLI 凭证文件权限异常，请重新执行 auth login")
        record = json.loads(path.read_text(encoding="utf-8"))
        key, server = record["key"], record["server"]
        if (
            not isinstance(key, str)
            or not key
            or (server is not None and not isinstance(server, str))
        ):
            raise ValueError
        return Credentials(key, server)
    except (KeyError, TypeError, ValueError, OSError):
        raise AuthError("无法读取 CLI 凭证，请重新执行 auth login") from None
