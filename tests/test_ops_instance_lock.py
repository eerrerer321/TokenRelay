"""app.instance_lock 跨行程獨占鎖測試：SQLite 檔案鎖（含 kill 後無殘留鎖）與 PostgreSQL advisory lock。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from app.db import make_engine
from app.instance_lock import InstanceLockError, instance_lock

REPO_ROOT = str(Path(__file__).resolve().parents[1])

_CHILD_HOLD_SCRIPT = """
import asyncio, sys
from app.db import make_engine
from app.instance_lock import instance_lock

async def main():
    engine = make_engine(sys.argv[1])
    try:
        async with instance_lock(engine):
            print("LOCKED", flush=True)
            await asyncio.sleep(30)
    finally:
        await engine.dispose()

asyncio.run(main())
"""


async def test_sqlite_second_cannot_overlap_first_still_holds_and_reacquire(tmp_path):
    db_file = tmp_path / "relay.db"
    sub = tmp_path / "sub"
    sub.mkdir()
    alt_db_file = sub / ".." / "relay.db"

    e1 = make_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    e2 = make_engine(f"sqlite+aiosqlite:///{alt_db_file.as_posix()}")
    e3 = make_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    try:
        async with instance_lock(e1):
            with pytest.raises(InstanceLockError):
                async with instance_lock(e2):
                    pass
            # 第二個失敗後，第一個實例依然持有鎖定
            with pytest.raises(InstanceLockError):
                async with instance_lock(e3):
                    pass

        # 第一個釋放後，第二個可以重新取得
        async with instance_lock(e2):
            with pytest.raises(InstanceLockError):
                async with instance_lock(e1):
                    pass
    finally:
        await e1.dispose()
        await e2.dispose()
        await e3.dispose()


async def test_sqlite_cross_process_lock_and_no_stale_lock_after_kill(tmp_path):
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'live.db').as_posix()}"
    parent_engine = make_engine(db_url)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _CHILD_HOLD_SCRIPT,
        db_url,
        cwd=REPO_ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
        assert line.decode().strip() == "LOCKED"

        # 子行程持有期間，父行程無法取得
        with pytest.raises(InstanceLockError):
            async with instance_lock(parent_engine):
                pass

        # 另一個獨立子行程同樣無法重疊取得
        proc2 = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _CHILD_HOLD_SCRIPT,
            db_url,
            cwd=REPO_ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            rc2 = await asyncio.wait_for(proc2.wait(), timeout=10)
            assert rc2 != 0
        finally:
            if proc2.returncode is None:
                proc2.kill()
                await proc2.wait()

        # 強制 kill 第一個子行程（不執行 finally）→ 不應殘留死鎖
        proc.kill()
        await asyncio.wait_for(proc.wait(), timeout=10)

        async with instance_lock(parent_engine):
            pass
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        await parent_engine.dispose()


async def test_sqlite_different_files_and_memory_do_not_conflict(tmp_path):
    ea = make_engine(f"sqlite+aiosqlite:///{(tmp_path / 'a.db').as_posix()}")
    eb = make_engine(f"sqlite+aiosqlite:///{(tmp_path / 'b.db').as_posix()}")
    em = make_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with instance_lock(ea):
            async with instance_lock(eb):
                async with instance_lock(em):
                    pass
    finally:
        await ea.dispose()
        await eb.dispose()
        await em.dispose()


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _FakePgConn:
    def __init__(self, *, lock_result: bool = True, unlock_result: bool = True, unlock_error: Exception | None = None):
        self.lock_result = lock_result
        self.unlock_result = unlock_result
        self.unlock_error = unlock_error
        self.isolation_levels: list[str] = []
        self.queries: list[tuple[str, dict]] = []
        self.invalidated = False
        self.closed = False

    async def execution_options(self, **kwargs):
        if "isolation_level" in kwargs:
            self.isolation_levels.append(kwargs["isolation_level"])
        return self

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.queries.append((sql, dict(params or {})))
        if "pg_try_advisory_lock" in sql:
            return _ScalarResult(self.lock_result)
        if "pg_advisory_unlock" in sql:
            if self.unlock_error is not None:
                raise self.unlock_error
            return _ScalarResult(self.unlock_result)
        raise AssertionError(f"unexpected SQL: {sql}")

    async def invalidate(self):
        self.invalidated = True

    async def close(self):
        self.closed = True


class _FakePgEngine:
    def __init__(self, conn: _FakePgConn, url: str = "postgresql+asyncpg://u:p@localhost:5432/relay"):
        self.url = make_url(url)
        self._conn = conn

    async def connect(self):
        return self._conn


async def test_postgres_advisory_lock_lifecycle_and_invalidation():
    # 1. 正常取得並釋放
    conn = _FakePgConn(lock_result=True, unlock_result=True)
    engine = _FakePgEngine(conn)
    async with instance_lock(engine):  # type: ignore[arg-type]
        assert conn.isolation_levels == ["AUTOCOMMIT"]
        assert "pg_try_advisory_lock(:key)" in conn.queries[0][0]
        assert isinstance(conn.queries[0][1]["key"], int)
    assert "pg_advisory_unlock(:key)" in conn.queries[1][0]
    assert conn.queries[0][1]["key"] == conn.queries[1][1]["key"]
    assert conn.invalidated is False
    assert conn.closed is True

    # 2. 已被其他實例鎖定 → 拋出 InstanceLockError 且正常關閉連線（不需作廢）
    busy_conn = _FakePgConn(lock_result=False)
    with pytest.raises(InstanceLockError):
        async with instance_lock(_FakePgEngine(busy_conn)):  # type: ignore[arg-type]
            pass
    assert busy_conn.invalidated is False
    assert busy_conn.closed is True

    # 3. unlock 失敗或回傳 False → 必須作廢連線再關閉，避免鎖定殘留在連線池
    bad_unlock_conn = _FakePgConn(lock_result=True, unlock_error=RuntimeError("db disconnected"))
    async with instance_lock(_FakePgEngine(bad_unlock_conn)):  # type: ignore[arg-type]
        pass
    assert bad_unlock_conn.invalidated is True
    assert bad_unlock_conn.closed is True

    false_unlock_conn = _FakePgConn(lock_result=True, unlock_result=False)
    async with instance_lock(_FakePgEngine(false_unlock_conn)):  # type: ignore[arg-type]
        pass
    assert false_unlock_conn.invalidated is True
    assert false_unlock_conn.closed is True

    # 4. 主體拋出例外時仍應正確釋放鎖並保留原例外
    err_conn = _FakePgConn(lock_result=True, unlock_result=True)
    with pytest.raises(ValueError, match="startup failed"):
        async with instance_lock(_FakePgEngine(err_conn)):  # type: ignore[arg-type]
            raise ValueError("startup failed")
    assert any("pg_advisory_unlock" in q[0] for q in err_conn.queries)
    assert err_conn.invalidated is False
    assert err_conn.closed is True


async def test_postgres_real_instance_lock_if_configured():
    db_url = os.environ.get("TEST_DATABASE_URL", "")
    if not db_url.startswith("postgresql"):
        pytest.skip("未設定 PostgreSQL TEST_DATABASE_URL")

    e1 = make_engine(db_url)
    e2 = make_engine(db_url)
    try:
        async with instance_lock(e1):
            with pytest.raises(InstanceLockError):
                async with instance_lock(e2):
                    pass
        async with instance_lock(e2):
            pass
    finally:
        await e1.dispose()
        await e2.dispose()
