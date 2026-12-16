"""跨行程單實例鎖定（SQLite 使用作業系統檔案鎖；PostgreSQL 使用專用連線的 advisory lock）。

由父層在啟動建表與復原未結算請求之前以 ``async with instance_lock(engine):`` 持有，
防止兩個伺服器行程同時操作同一個資料庫。
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine

log = logging.getLogger("instance_lock")

_GUARD = threading.Lock()
_ACTIVE_SQLITE_KEYS: set[str] = set()


class InstanceLockError(RuntimeError):
    """已有另一個實例持有同一個資料庫的鎖定。"""


def _resolve_sqlite_lock_target(url: URL) -> tuple[str, Path] | None:
    db = url.database
    if not db or db == ":memory:" or db.startswith("file::memory:") or url.query.get("mode") == "memory":
        return None
    if db.startswith("file:"):
        db = db[5:].split("?", 1)[0]
    resolved = Path(os.path.realpath(Path(db).expanduser()))
    lock_key = os.path.normcase(str(resolved))
    lock_path = Path(f"{resolved}.lock")
    return lock_key, lock_path


def _acquire_sqlite_os_lock(lock_path: Path, db_label: str) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise InstanceLockError(f"已有另一個轉發站實例正在使用資料庫（{db_label}），無法重複啟動") from exc
    return fd


def _release_sqlite_os_lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@asynccontextmanager
async def _sqlite_instance_lock(url: URL) -> AsyncIterator[None]:
    target = _resolve_sqlite_lock_target(url)
    if target is None:
        yield
        return

    lock_key, lock_path = target
    with _GUARD:
        if lock_key in _ACTIVE_SQLITE_KEYS:
            raise InstanceLockError(f"已有另一個轉發站實例正在使用資料庫（{lock_key}），無法重複啟動")
        fd = _acquire_sqlite_os_lock(lock_path, lock_key)
        _ACTIVE_SQLITE_KEYS.add(lock_key)

    try:
        yield
    finally:
        with _GUARD:
            _ACTIVE_SQLITE_KEYS.discard(lock_key)
        _release_sqlite_os_lock(fd)


def _pg_lock_key(url: URL) -> int:
    # PostgreSQL 的 advisory lock 本身就隔離資料庫。同庫走不同主機別名也必須競爭同一把鎖。
    identity = "ai-relay:instance"
    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@asynccontextmanager
async def _postgres_instance_lock(engine: AsyncEngine) -> AsyncIterator[None]:
    key = _pg_lock_key(engine.url)
    conn = await engine.connect()
    acquired = False
    connection_dirty = False
    try:
        try:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            row = await conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key})
            acquired = bool(row.scalar_one())
        except BaseException:
            connection_dirty = True
            raise

        if not acquired:
            raise InstanceLockError("已有另一個轉發站實例正在使用此 PostgreSQL 資料庫，無法重複啟動")
        yield
    finally:
        if acquired:
            try:
                res = await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                if not bool(res.scalar_one()):
                    connection_dirty = True
                    log.warning("PostgreSQL advisory lock 釋放回傳 false，將作廢此連線以強制釋放鎖定")
            except BaseException:
                connection_dirty = True
                log.warning("釋放 PostgreSQL advisory lock 失敗，將作廢此連線以強制釋放鎖定", exc_info=True)

        if connection_dirty:
            try:
                inv = conn.invalidate()
                if inspect.isawaitable(inv):
                    await inv
            except BaseException:
                pass
        try:
            await conn.close()
        except BaseException:
            pass


@asynccontextmanager
async def instance_lock(engine: AsyncEngine) -> AsyncIterator[None]:
    """取得並持有資料庫單實例獨占鎖，離開時安全釋放或作廢連線。"""
    driver = engine.url.drivername
    if driver.startswith("sqlite"):
        async with _sqlite_instance_lock(engine.url):
            yield
    elif driver.startswith("postgresql"):
        async with _postgres_instance_lock(engine):
            yield
    else:
        raise InstanceLockError(f"不支援的資料庫驅動：{driver}")
