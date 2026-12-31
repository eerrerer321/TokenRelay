"""資料庫備份：內容完整、只留最新幾份、同秒撞名、失敗不殘留、CLI 檢查與 PostgreSQL 安全處理。"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

import app.cli as cli_mod
import app.models  # noqa: F401
from app import accounts, totp
from app.backup import PROJECT_REQUIRED_TABLES, backup_postgres, backup_sqlite
from app.db import Base, make_engine, make_sessionmaker
from app.security import sha256_hex


def make_db(path: Path, rows: list[int]) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (v INTEGER)")
        conn.executemany("INSERT INTO t VALUES (?)", [(r,) for r in rows])
    conn.close()


def project_tables(version: int | None) -> set[str]:
    if version is None:
        return set(PROJECT_REQUIRED_TABLES)
    names = set(Base.metadata.tables)
    if version < 5:
        names -= {"bank_topups"}
    if version < 4:
        names -= {"user_totp", "totp_recovery_codes"}
    if version < 3:
        names -= {"referral_terms", "referral_months"}
    if version < 2:
        names -= {"referral_codes", "referrals", "referral_commissions"}
    return names


def make_project_db(path: Path, *, with_user: bool = True, version: int | None = 3) -> None:
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        Base.metadata.create_all(engine, tables=[Base.metadata.tables[t] for t in project_tables(version)])
    finally:
        engine.dispose()
    with sqlite3.connect(path) as conn:
        if version is not None:
            conn.execute(
                "INSERT INTO database_identity (id, chain, chain_id, recovery_key, schema_version) "
                "VALUES (?, ?, ?, ?, ?)", (1, "test", 97, "fake-key", version),
            )
        if with_user:
            conn.execute(
                "INSERT INTO users (email, password_hash, balance_micro, created_at) "
                "VALUES ('alice@example.com', 'hash', 0, '2026-01-01 00:00:00')"
            )
        conn.commit()
    conn.close()


@pytest.mark.parametrize("version", [None, 1, 2, 3, 4, 5])
def test_sqlite_backup_before_or_after_upgrade(tmp_path, version):
    db = tmp_path / "source.db"
    make_project_db(db, version=version)
    dest = backup_sqlite(f"sqlite:///{db.as_posix()}", tmp_path / "out", keep=1,
                         required_tables=PROJECT_REQUIRED_TABLES)
    with sqlite3.connect(dest) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == project_tables(version)
        if version is not None:
            assert conn.execute("SELECT schema_version FROM database_identity").fetchall() == [(version,)]
    conn.close()


async def test_sqlite_backup_preserves_used_second_factors(tmp_path, monkeypatch):
    db = tmp_path / "source.db"
    make_project_db(db, version=4)
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 的測試密鑰
    used, unused = totp.new_recovery_codes()[:2]
    stamp = "2026-01-01 00:00:00"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO user_totp (user_id, secret, enabled_at, last_step, created_at) VALUES (1, ?, ?, 100, ?)",
            (secret, stamp, stamp),
        )
        conn.executemany(
            "INSERT INTO totp_recovery_codes (user_id, code_hash, used_at) VALUES (1, ?, ?)",
            [(sha256_hex(totp.normalize_code(code)), when) for code, when in [(used, stamp), (unused, None)]],
        )
    conn.close()
    backup = backup_sqlite(f"sqlite:///{db.as_posix()}", tmp_path / "out", keep=1,
                           required_tables=PROJECT_REQUIRED_TABLES)
    restored = tmp_path / "restored.db"
    shutil.copyfile(backup, restored)
    engine = make_engine(f"sqlite+aiosqlite:///{restored.as_posix()}")
    monkeypatch.setattr(totp, "current_step", lambda now=None: 100)
    try:
        async with make_sessionmaker(engine).begin() as session:
            assert await accounts.totp_enabled(session, 1)
            assert not await accounts.consume_second_factor(session, 1, totp.code_at(secret, 100))
            assert not await accounts.consume_second_factor(session, 1, used)
            assert await accounts.consume_second_factor(session, 1, unused)
            assert not await accounts.consume_second_factor(session, 1, unused)
            assert await accounts.consume_second_factor(session, 1, totp.code_at(secret, 101))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("version, damage, message", [
    (1, "DROP TABLE usage_overages", "usage_overages"),
    (2, "DROP TABLE referrals", "referrals"),
    (3, "DROP TABLE referral_months", "referral_months"),
    (3, "UPDATE database_identity SET schema_version=2", "版本混搭"),
    (3, "DELETE FROM database_identity", "database_identity"),
    (3, "DROP TABLE database_identity", "版本混搭"),
    (4, "DROP TABLE user_totp", "user_totp"),
    (5, "DROP TABLE bank_topups", "bank_topups"),
    (6, None, "版本不相容"),
])
def test_sqlite_bad_version_or_table_set_never_rotates(tmp_path, version, damage, message):
    db = tmp_path / "source.db"
    make_project_db(db, version=version)
    if damage:
        with sqlite3.connect(db) as conn:
            conn.execute(damage)
        conn.close()
    out = tmp_path / "out"
    out.mkdir()
    old = out / "relay-20260101-000000.db"
    old.write_bytes(b"old")
    with pytest.raises(ValueError, match=message):
        backup_sqlite(f"sqlite:///{db.as_posix()}", out, keep=1, required_tables=PROJECT_REQUIRED_TABLES)
    assert list(out.iterdir()) == [old]


def test_backup_copies_data_and_keeps_newest(tmp_path):
    db = tmp_path / "relay.db"
    make_db(db, [1, 2])
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    out = tmp_path / "backups"
    first = backup_sqlite(url, out, keep=2, now=datetime(2026, 11, 1, 4, 0, 0))
    make_db(db, [3])
    second = backup_sqlite(url, out, keep=2, now=datetime(2026, 11, 2, 4, 0, 0))
    third = backup_sqlite(url, out, keep=2, now=datetime(2026, 11, 3, 4, 0, 0))

    assert sorted(p.name for p in out.iterdir()) == [second.name, third.name]  # 最舊的那份被刪掉
    assert not first.exists()
    conn = sqlite3.connect(third)
    assert [r[0] for r in conn.execute("SELECT v FROM t ORDER BY v")] == [1, 2, 3]
    conn.close()


@pytest.mark.parametrize("url, message", [
    ("postgresql+asyncpg://u:p@localhost/relay", "pg_dump"),
    ("sqlite+aiosqlite:///./does-not-exist.db", "找不到資料庫檔案"),
])
def test_backup_explains_what_it_cannot_do(tmp_path, url, message):
    with pytest.raises(ValueError, match=message):
        backup_sqlite(url, tmp_path, keep=3)


def test_backup_same_second_collision_and_rotation(tmp_path):
    db = tmp_path / "relay.db"
    make_db(db, [1])
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    out = tmp_path / "backups"
    t0 = datetime(2026, 11, 1, 4, 0, 0)
    t1 = datetime(2026, 11, 1, 4, 0, 1)

    first = backup_sqlite(url, out, keep=2, now=t0)
    second = backup_sqlite(url, out, keep=2, now=t0)
    third = backup_sqlite(url, out, keep=2, now=t1)

    assert first.name == "relay-20261101-040000.db"
    assert second.name == "relay-20261101-040000_01.db"
    assert third.name == "relay-20261101-040001.db"
    assert not first.exists()
    assert sorted(p.name for p in out.iterdir()) == [second.name, third.name]


def test_backup_failed_copy_leaves_no_db_and_keeps_existing(tmp_path, monkeypatch):
    db = tmp_path / "relay.db"
    make_db(db, [1, 2])
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    out = tmp_path / "backups"
    b1 = backup_sqlite(url, out, keep=2, now=datetime(2026, 11, 1, 4, 0, 0))
    b2 = backup_sqlite(url, out, keep=2, now=datetime(2026, 11, 2, 4, 0, 0))

    real_connect = sqlite3.connect

    class _FailingSource:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, *args, **kwargs):
            return self._conn.execute(*args, **kwargs)

        def backup(self, _target):
            raise sqlite3.OperationalError("simulated disk full")

        def close(self):
            self._conn.close()

    def fake_connect(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        if isinstance(database, str) and "mode=ro" in database:
            return _FailingSource(conn)
        return conn

    monkeypatch.setattr("app.backup.sqlite3.connect", fake_connect)
    with pytest.raises(ValueError, match="SQLite 備份失敗"):
        backup_sqlite(url, out, keep=2, now=datetime(2026, 11, 3, 4, 0, 0))

    assert sorted(p.name for p in out.iterdir()) == [b1.name, b2.name]


def test_backup_destination_validation_failure_never_promotes(tmp_path, monkeypatch):
    db = tmp_path / "relay.db"
    make_db(db, [1])
    url = f"sqlite+aiosqlite:///{db.as_posix()}"
    out = tmp_path / "backups"
    b1 = backup_sqlite(url, out, keep=1, now=datetime(2026, 11, 1, 4, 0, 0))

    import app.backup as backup_mod

    real_validate = backup_mod._validate_sqlite_connection

    def fake_validate(conn, **kwargs):
        if kwargs.get("label") == "備份資料庫":
            raise ValueError("模擬目標完整性失敗")
        return real_validate(conn, **kwargs)

    monkeypatch.setattr(backup_mod, "_validate_sqlite_connection", fake_validate)
    with pytest.raises(ValueError, match="模擬目標完整性失敗"):
        backup_sqlite(url, out, keep=1, now=datetime(2026, 11, 2, 4, 0, 0))

    assert [p.name for p in out.iterdir()] == [b1.name]


def test_backup_rejects_corrupt_and_empty_db(tmp_path):
    out = tmp_path / "backups"

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is definitely not a sqlite database file")
    with pytest.raises(ValueError):
        backup_sqlite(f"sqlite+aiosqlite:///{corrupt.as_posix()}", out, keep=3)

    empty_file = tmp_path / "zero.db"
    empty_file.write_bytes(b"")
    with pytest.raises(ValueError, match="空的"):
        backup_sqlite(f"sqlite+aiosqlite:///{empty_file.as_posix()}", out, keep=3)

    no_tables = tmp_path / "notables.db"
    with sqlite3.connect(no_tables) as conn:
        conn.execute("CREATE TABLE temp_drop (x INT)")
        conn.execute("DROP TABLE temp_drop")
    conn.close()
    with pytest.raises(ValueError, match="沒有任何資料表"):
        backup_sqlite(f"sqlite+aiosqlite:///{no_tables.as_posix()}", out, keep=3)

    assert not out.exists() or list(out.iterdir()) == []


def test_backup_readonly_source_succeeds(tmp_path):
    db = tmp_path / "readonly.db"
    make_db(db, [42])
    out = tmp_path / "backups"
    db.chmod(0o444)
    try:
        dest = backup_sqlite(f"sqlite+aiosqlite:///{db.as_posix()}", out, keep=2)
    finally:
        db.chmod(0o644)

    with sqlite3.connect(dest) as conn:
        assert [r[0] for r in conn.execute("SELECT v FROM t")] == [42]
    conn.close()


async def test_cli_backup_missing_db_does_not_create_tables(tmp_path, monkeypatch):
    missing = tmp_path / "missing.db"
    out = tmp_path / "backups"
    called = False

    async def fail_create_tables(_engine):
        nonlocal called
        called = True

    monkeypatch.setattr(cli_mod, "create_tables", fail_create_tables)
    monkeypatch.setattr(cli_mod, "get_settings", lambda: SimpleNamespace(database_url=f"sqlite+aiosqlite:///{missing.as_posix()}"))

    args = cli_mod.build_parser().parse_args(["backup", "--dir", str(out)])
    with pytest.raises(SystemExit) as exc:
        await cli_mod._run(args)
    assert exc.value.code != 0
    assert not called
    assert not missing.exists()
    assert not out.exists() or list(out.iterdir()) == []


async def test_cli_backup_corrupt_and_schema_and_empty_users(tmp_path, monkeypatch):
    out = tmp_path / "backups"
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"corrupt")
    monkeypatch.setattr(cli_mod, "get_settings", lambda: SimpleNamespace(database_url=f"sqlite+aiosqlite:///{corrupt.as_posix()}"))
    with pytest.raises(SystemExit):
        await cli_mod._run(cli_mod.build_parser().parse_args(["backup", "--dir", str(out)]))

    non_project = tmp_path / "non_project.db"
    make_db(non_project, [1])
    monkeypatch.setattr(cli_mod, "get_settings", lambda: SimpleNamespace(database_url=f"sqlite+aiosqlite:///{non_project.as_posix()}"))
    with pytest.raises(SystemExit, match="缺少必要資料表"):
        await cli_mod._run(cli_mod.build_parser().parse_args(["backup", "--dir", str(out)]))

    empty_users_db = tmp_path / "empty_users.db"
    make_project_db(empty_users_db, with_user=False)
    monkeypatch.setattr(cli_mod, "get_settings", lambda: SimpleNamespace(database_url=f"sqlite+aiosqlite:///{empty_users_db.as_posix()}"))
    with pytest.raises(SystemExit, match="users"):
        await cli_mod._run(cli_mod.build_parser().parse_args(["backup", "--dir", str(out)]))

    await cli_mod._run(cli_mod.build_parser().parse_args(["backup", "--dir", str(out), "--allow-empty-users"]))
    assert len(list(out.glob("relay-*.db"))) == 1


async def test_cli_backup_failure_and_success(tmp_path, monkeypatch, capsys):
    db = tmp_path / "relay.db"
    make_project_db(db, with_user=True)
    out = tmp_path / "backups"
    monkeypatch.setattr(cli_mod, "get_settings", lambda: SimpleNamespace(database_url=f"sqlite+aiosqlite:///{db.as_posix()}"))

    async def fail_create_tables(_engine):
        raise AssertionError("backup 不應呼叫 create_tables")

    monkeypatch.setattr(cli_mod, "create_tables", fail_create_tables)

    await cli_mod._run(cli_mod.build_parser().parse_args(["backup", "--dir", str(out), "--keep", "3"]))
    captured = capsys.readouterr()
    assert "已備份到" in captured.out
    files = list(out.glob("relay-*.db"))
    assert len(files) == 1
    with sqlite3.connect(files[0]) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT email FROM users").fetchall() == [("alice@example.com",)]
    conn.close()

    # keep=0 失敗時不可刪除現有備份
    with pytest.raises(SystemExit):
        await cli_mod._run(cli_mod.build_parser().parse_args(["backup", "--dir", str(out), "--keep", "0"]))
    assert list(out.glob("relay-*.db")) == files


def test_postgres_backup_missing_tools_never_leaks_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(ValueError) as exc:
        backup_postgres("postgresql+asyncpg://alice:supersecret@db.internal:5432/relay", tmp_path, keep=3)
    msg = str(exc.value)
    assert "pg_dump" in msg
    assert "supersecret" not in msg


def test_postgres_backup_success_and_rotation_without_cli_credentials(tmp_path, monkeypatch):
    out = tmp_path / "pg_backups"
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("pg_dump", "pg_restore") else None)

    calls: list[tuple[list[str], dict[str, str]]] = []
    toc_lines = "\n".join(f"1; 1259 100 TABLE public {t} alice" for t in PROJECT_REQUIRED_TABLES)

    def fake_run(cmd, *, env, capture_output, text, check):
        calls.append((cmd, env))
        joined = " ".join(cmd)
        assert "supersecret" not in joined
        assert env.get("PGPASSWORD") == "supersecret"
        assert env.get("PGDATABASE") == "relay"
        if cmd[0].endswith("pg_dump"):
            out_file = Path(cmd[cmd.index("--file") + 1])
            out_file.write_bytes(b"PGDMP-FAKE-CONTENT")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0].endswith("pg_restore"):
            return subprocess.CompletedProcess(cmd, 0, stdout=toc_lines, stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    url = "postgresql+asyncpg://alice:supersecret@db.internal:5432/relay"
    p1 = backup_postgres(
        url,
        out,
        keep=1,
        now=datetime(2026, 11, 1, 4, 0, 0),
        required_tables=PROJECT_REQUIRED_TABLES,
    )
    p2 = backup_postgres(
        url,
        out,
        keep=1,
        now=datetime(2026, 11, 2, 4, 0, 0),
        required_tables=PROJECT_REQUIRED_TABLES,
    )
    assert not p1.exists()
    assert [p.name for p in out.iterdir()] == [p2.name]
    assert len(calls) == 4


def test_postgres_backup_failure_scrubs_secret_and_keeps_existing(tmp_path, monkeypatch):
    out = tmp_path / "pg_backups"
    out.mkdir()
    existing = out / "relay-20261101-040000.dump"
    existing.write_bytes(b"good-dump")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("pg_dump", "pg_restore") else None)

    def fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal for password supersecret")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError) as exc:
        backup_postgres("postgresql+asyncpg://alice:supersecret@db.internal:5432/relay", out, keep=1)
    assert "supersecret" not in str(exc.value)
    assert [p.name for p in out.iterdir()] == [existing.name]


@pytest.mark.parametrize("version, damage, message", [
    (1, None, None), (2, None, None), (3, None, None), (4, None, None),
    (1, "manual_adjustments", "manual_adjustments"),
    (2, "referral_codes", "referral_codes"),
    (3, "referral_terms", "referral_terms"),
    (3, "mixed", "版本混搭"),
    (4, "user_totp", "user_totp"),
    (5, "bank_topups", "bank_topups"),
    (6, None, "版本不相容"),
    (3, "restore_error", "database_identity"),
    (3, "no_row", "database_identity"),
    (3, "two_rows", "database_identity"),
    (3, "bad_version", "database_identity"),
])
def test_postgres_checks_identity_in_dump_only(tmp_path, monkeypatch, capsys, version, damage, message):
    tables = project_tables(version)
    tables.discard(damage)
    toc = "\n".join(f"1; 1259 100 TABLE public {t} alice" for t in tables)
    marker = "FAKE-RECOVERY-KEY"
    raw_version = {"mixed": "2", "bad_version": marker}.get(damage, str(version))
    row = f"1\t{raw_version}\ttest\t97\t{marker}\n"
    data = ("-- data\nCOPY public.database_identity (id, schema_version, chain, chain_id, recovery_key) FROM stdin;\n"
            + row * {"no_row": 0, "two_rows": 2}.get(damage, 1) + "\\.\n")
    monkeypatch.setattr(shutil, "which", lambda name: name)
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[0] == "pg_dump":
            Path(cmd[cmd.index("--file") + 1]).write_bytes(b"fake-dump")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        assert cmd[0] == "pg_restore"
        assert cmd[-1] == commands[0][commands[0].index("--file") + 1]
        if "--list" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=toc, stderr="")
        assert cmd[1:-1] == ["--data-only", "--schema", "public", "--table", "database_identity", "--file", "-"]
        assert kwargs["capture_output"]
        return subprocess.CompletedProcess(cmd, int(damage == "restore_error"), stdout=data, stderr=marker)

    monkeypatch.setattr(subprocess, "run", fake_run)
    url = "postgresql+asyncpg://alice:supersecret@db.internal:5432/relay"
    if message:
        old = tmp_path / "relay-20260101-000000.dump"
        old.write_bytes(b"old")
        with pytest.raises(ValueError, match=message) as exc:
            backup_postgres(url, tmp_path, keep=1, required_tables=PROJECT_REQUIRED_TABLES)
        assert marker not in str(exc.value)
        assert list(tmp_path.iterdir()) == [old]
    else:
        dest = backup_postgres(url, tmp_path, keep=1, required_tables=PROJECT_REQUIRED_TABLES)
        assert list(tmp_path.iterdir()) == [dest]
    assert len(commands) == 3
    assert marker not in str(capsys.readouterr()) + str(commands)


async def test_cli_backup_postgres_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        cli_mod,
        "get_settings",
        lambda: SimpleNamespace(database_url="postgresql+asyncpg://alice:supersecret@localhost/relay"),
    )
    args = cli_mod.build_parser().parse_args(["backup", "--dir", str(tmp_path / "b")])
    with pytest.raises(SystemExit) as exc:
        await cli_mod._run(args)
    assert exc.value.code != 0
    assert "supersecret" not in str(exc.value)
    assert "pg_dump" in str(exc.value)
