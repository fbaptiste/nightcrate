"""Async SQLite connection factory."""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
from collections import Counter
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiosqlite

from nightcrate.core import app_config
from nightcrate.core.app_config import (
    get_active_db_path,
    get_default_db_path,
    load_config,
    workspace_db_path,
)

if TYPE_CHECKING:
    from nightcrate.db.workspace_upgrade import WorkspaceProblem

# Runtime-mutable path — set during startup or hot-swapped by admin API
_db_path: Path | None = None
_workspace_key: str | None = None
_workspace_identity: str | None = None
_workspace_identity_db_path: Path | None = None
_workspace_problem: WorkspaceProblem | None = None
_workspace_leases: Counter[str] = Counter()


@dataclass(frozen=True, slots=True)
class WorkspacePin:
    db_path: Path | None
    key: str
    identity: str | None


_pin: ContextVar[WorkspacePin | None] = ContextVar("nightcrate_workspace_pin", default=None)


class WorkspaceUnavailable(RuntimeError):
    """The configured workspace was refused during guarded activation."""


def set_workspace_problem(problem: WorkspaceProblem | None) -> None:
    global _workspace_identity, _workspace_identity_db_path, _workspace_problem
    _workspace_problem = problem
    if problem is not None:
        _workspace_identity = None
        _workspace_identity_db_path = None


def workspace_problem() -> WorkspaceProblem | None:
    return _workspace_problem


def active_db_path_or_none() -> Path | None:
    """Return the configured active database unless activation is blocked."""
    pin = _pin.get()
    if pin is not None:
        return pin.db_path
    return active_db_path()


def active_db_path() -> Path | None:
    """Return the global active database path, ignoring a request pin."""
    if _workspace_problem is not None:
        return None
    if _db_path is not None:
        return _db_path
    config = load_config()
    return workspace_db_path(Path(config.active_db)) if config.active_db is not None else None


def get_db_path() -> Path:
    """Return the current database path."""
    pin = _pin.get()
    if pin is not None:
        if pin.db_path is None:
            raise WorkspaceUnavailable("The active workspace is unavailable")
        return pin.db_path
    if _workspace_problem is not None:
        raise WorkspaceUnavailable("The active workspace is unavailable")
    if _db_path is not None:
        return _db_path
    path = get_active_db_path()
    if path is not None:
        return path
    return get_default_db_path()


def set_db_path(path: Path) -> None:
    """Set the active database path at runtime."""
    global _db_path, _workspace_identity, _workspace_identity_db_path, _workspace_key
    _db_path = path
    _workspace_key = secrets.token_hex(6)
    _workspace_identity = workspace_identity_for(path)
    _workspace_identity_db_path = path


def adopt_workspace(db_path: Path) -> None:
    """Atomically adopt an available workspace as the global active one."""
    global _db_path, _workspace_identity, _workspace_identity_db_path, _workspace_key
    global _workspace_problem
    _db_path = db_path
    _workspace_key = secrets.token_hex(6)
    _workspace_identity = workspace_identity_for(db_path)
    _workspace_identity_db_path = db_path
    _workspace_problem = None


def workspace_key() -> str:
    """Return the per-activation token used to distinguish image URLs."""
    pin = _pin.get()
    if pin is not None:
        return pin.key
    global _workspace_key
    if _workspace_key is None:
        _workspace_key = secrets.token_hex(6)
    return _workspace_key


def workspace_identity_for(db_path: Path) -> str:
    """Return the stable identity of a workspace database."""
    first = ""
    try:
        uri = f"file:{quote(db_path.resolve().as_posix(), safe='/')}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_yoyo_migration'"
            ).fetchone()
            if table is not None:
                row = conn.execute("SELECT MIN(applied_at_utc) FROM _yoyo_migration").fetchone()
                if row is not None and row[0] is not None:
                    first = str(row[0])
    except OSError, sqlite3.DatabaseError:
        first = ""
    payload = f"{db_path.parent.resolve()}\n{first}".encode()
    return sha256(payload).hexdigest()[:16]


def workspace_identity() -> str | None:
    pin = _pin.get()
    if pin is not None:
        return pin.identity
    return _global_identity()


def _global_identity() -> str | None:
    global _workspace_identity, _workspace_identity_db_path
    db_path = active_db_path()
    if db_path is None:
        return None
    if _workspace_identity_db_path != db_path:
        _workspace_identity = workspace_identity_for(db_path)
        _workspace_identity_db_path = db_path
    return _workspace_identity


def active_identity() -> str | None:
    """Return the global workspace identity, ignoring a request pin."""
    return _global_identity()


@contextmanager
def lease_workspace(identity: str | None) -> Iterator[None]:
    """Keep a workspace alive while request-owned work still uses it."""
    if identity is None:
        yield
        return
    _workspace_leases[identity] += 1
    try:
        yield
    finally:
        _workspace_leases[identity] -= 1
        if _workspace_leases[identity] <= 0:
            del _workspace_leases[identity]


def workspace_in_use(identity: str) -> bool:
    """Whether a request or inherited background task still uses a workspace."""
    return _workspace_leases[identity] > 0


def create_workspace_task[T](
    coroutine: Coroutine[Any, Any, T], *, name: str | None = None
) -> asyncio.Task[T]:
    """Create a task whose workspace lease starts before it can be scheduled."""
    lease = lease_workspace(workspace_identity())
    lease.__enter__()
    try:
        task = asyncio.create_task(coroutine, name=name)
    except BaseException:
        coroutine.close()
        lease.__exit__(None, None, None)
        raise
    task.add_done_callback(lambda _task: lease.__exit__(None, None, None))
    return task


def current_pin() -> WorkspacePin:
    db_path = active_db_path()
    return WorkspacePin(db_path=db_path, key=workspace_key(), identity=_global_identity())


def pin_workspace(pin: WorkspacePin | None = None) -> Token[WorkspacePin | None]:
    return _pin.set(pin if pin is not None else current_pin())


def reset_pin(token: Token[WorkspacePin | None]) -> None:
    _pin.reset(token)


def _ensure_app_dir() -> None:
    app_config.APP_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def get_db() -> AsyncIterator[aiosqlite.Connection]:
    """Yield an aiosqlite connection with row_factory set to return dicts."""
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(db_path) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        yield conn
