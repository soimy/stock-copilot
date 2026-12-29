"""Local personal workspace, server key administration and request-scoped data roots.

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
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, nullcontext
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
    key_version: bytes = field(default=b"", repr=False)

    @property
    def mode(self) -> str:
        # Server IDs are always 32 hex characters, never this reserved local name.
        return "personal" if self.user_id == "personal" else "server"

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
        return self.resolver(key)()

    def resolver(self, key: str | None) -> Callable[[], Workspace]:
        """Allow revalidation after slow operations without retaining the bearer token."""
        if not key or len(key) > 256:
            raise AuthError("缺少或无效的 API Key，请执行 auth login")
        digest = self._digest(key)
        return lambda: self._lookup(digest)

    def _lookup(self, digest: bytes) -> Workspace:
        with self._db() as db:
            row = db.execute(
                "SELECT user_id FROM api_keys WHERE digest=?", (digest,)
            ).fetchone()
        if not row:
            raise AuthError("API Key 无效或已撤销")
        uid = row[0]
        if not re.fullmatch(r"[0-9a-f]{32}", uid):
            raise AuthError("无效的工作区标识")
        directory = self.root / "users" / uid
        if directory.is_symlink() or directory.parent.is_symlink():
            raise AuthError("工作区路径异常")
        return Workspace(directory, uid, hashlib.sha256(digest).digest())

    def still_authorized(self, ws: Workspace) -> bool:
        """Check an asynchronous delivery against the original key generation."""
        with self._db() as db:
            row = db.execute("SELECT digest FROM api_keys WHERE user_id=?", (ws.user_id,)).fetchone()
        return bool(row and row[0] and hashlib.sha256(row[0]).digest() == ws.key_version)


@dataclass(frozen=True)
class ToolAccess:
    """Restrictions attached to authenticated delegated requests by the transport."""

    tools: frozenset[str] | None  # None grants the complete shared registry.
    valid: Callable[[], bool]
    status: Callable[[], dict]
    cache_dir: Path
    memory_root: Path | None
    write_guard: Callable[[], AbstractContextManager]
    connection_preference: Path
    watch_status: Callable[[], dict] | None = None


tool_access: ContextVar[ToolAccess | None] = ContextVar("tool_access", default=None)


def authorized_write():
    """Serialize the final local write with delegated revocation, never the network request."""
    access = tool_access.get()
    return access.write_guard() if access else nullcontext()


# The SDK copies ContextVars into synchronous tool workers. Never default an
# unbound worker or HTTP request to the host's personal workspace.
_bound: ContextVar[Callable[[], Workspace] | None] = ContextVar("stock_workspace", default=None)


@contextmanager
def bind_workspace(resolve: Callable[[], Workspace], *, access: ToolAccess | None = None) -> Iterator[None]:
    token = _bound.set(resolve)
    policy = tool_access.set(access)
    try:
        yield
    finally:
        tool_access.reset(policy)
        _bound.reset(token)


def workspace() -> Workspace:
    resolve = _bound.get()
    if resolve is None:
        raise AuthError("未绑定工作区，请通过 CLI 或 MCP 访问")
    return resolve()


@dataclass(frozen=True)
class Credentials:
    key: str | None = field(default=None, repr=False)
    server: str | None = None


@contextmanager
def local_workspace(cred: Credentials) -> Iterator[Workspace]:
    """Pin the CLI/stdio selection. HTTP always binds its own authenticated user."""
    if cred.server is not None:
        raise AuthError("远程凭证请直接用于 HTTP MCP，个人 stdio 请使用 --personal mcp")
    store = KeyStore()
    if cred.key is None:
        store.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def resolve() -> Workspace:
        if cred.key is not None:
            return store.authenticate(cred.key)
        directory = store.root / "personal"
        if directory.is_symlink():
            raise AuthError("个人工作区路径异常")
        return Workspace(directory, "personal")

    with bind_workspace(resolve):
        yield workspace()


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
    return "STOCK_COPILOT_API_KEY" in os.environ or "STOCK_COPILOT_SERVER" in os.environ


def credentials(*, personal: bool = False) -> Credentials:
    if personal:
        return Credentials()
    # Never send a cached local key to a server chosen by an environment override.
    if has_env_credentials():
        key = os.getenv("STOCK_COPILOT_API_KEY")
        server = os.getenv("STOCK_COPILOT_SERVER")
        if not key or server == "":
            raise AuthError("环境变量中的 API Key 或服务器地址为空，请补全或移除配置")
        return Credentials(key, server)
    path = credential_file()
    # Only a genuinely missing login selects the personal default. Do not treat
    # a dangling link or an unreadable credentials directory as "logged out".
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return Credentials()
    except OSError:
        raise AuthError("无法检查 CLI 凭证，请核对文件权限") from None
    if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
        raise AuthError("CLI 凭证文件或权限异常，请重新执行 auth login")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        key, server = record["key"], record["server"]
        if (
            not isinstance(key, str)
            or not key
            or (server is not None and (not isinstance(server, str) or not server))
        ):
            raise ValueError
        return Credentials(key, server)
    except (KeyError, TypeError, ValueError, OSError):
        raise AuthError("无法读取 CLI 凭证，请重新执行 auth login") from None
