"""資料庫備份（SQLite / PostgreSQL）。

SQLite 使用內建的 online backup API，並以唯讀模式開啟來源資料庫、檢查完整性與資料表結構、
先寫入暫存檔並驗證後再原子替換（atomic promotion），失敗時絕不留下損毀的 .db 檔或輪替舊備份。
PostgreSQL 透過 pg_dump（自訂格式）與 pg_restore 驗證目錄和帳本版本，連線帳密只經由環境變數傳遞，
絕不出現在命令列參數或錯誤訊息中。
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from app.db import BOUND_TABLES, PROJECT_REQUIRED_TABLES, SCHEMA_TABLES, SCHEMA_VERSION, check_schema_tables

PREFIX = "relay-"
_VERSIONED_TABLES = SCHEMA_TABLES[SCHEMA_VERSION] - SCHEMA_TABLES[None]

_BACKUP_NAME_RE = re.compile(r"^relay-(\d{8}-\d{6})(?:_(\d+))?(\.(?:db|dump))$")


def _backup_sort_key(path: Path, suffix: str) -> tuple[str, int] | None:
    match = _BACKUP_NAME_RE.match(path.name)
    if not match or match.group(3) != suffix:
        return None
    return match.group(1), int(match.group(2) or 0)


def _promote_atomic(tmp_path: Path, out_dir: Path, stamp: str, suffix: str) -> Path:
    """將已驗證的暫存備份檔原子升格為正式備份檔，處理同秒撞名。"""
    for seq in range(0, 1000):
        name = f"{PREFIX}{stamp}{suffix}" if seq == 0 else f"{PREFIX}{stamp}_{seq:02d}{suffix}"
        candidate = out_dir / name
        try:
            os.link(tmp_path, candidate)
        except FileExistsError:
            continue
        except OSError:
            # 部分檔案系統不支援 hard link：改在未撞名時直接 replace
            if candidate.exists():
                continue
            tmp_path.replace(candidate)
            return candidate
        tmp_path.unlink()
        return candidate
    raise ValueError(f"同秒備份次數過多，無法為 {stamp} 分配備份檔名")


def _rotate_backups(out_dir: Path, keep: int, suffix: str) -> None:
    """只保留最新的 keep 份有效備份（僅在本次備份驗證並升格成功後才呼叫）。"""
    backups = sorted(
        (p for p in out_dir.iterdir() if p.is_file() and _backup_sort_key(p, suffix) is not None),
        key=lambda p: _backup_sort_key(p, suffix),  # type: ignore[arg-type, return-value]
    )
    for old in backups[:-keep]:
        old.unlink()


def _sqlite_path_from_url(database_url: str) -> Path:
    url = make_url(database_url)
    if not url.drivername.startswith("sqlite") or not url.database:
        raise ValueError("只支援 SQLite 檔案資料庫；PostgreSQL 請改用 pg_dump 備份")
    db = url.database
    if db == ":memory:" or db.startswith("file::memory:") or url.query.get("mode") == "memory":
        raise ValueError("無法備份記憶體中的 SQLite 資料庫（:memory:）")
    if db.startswith("file:"):
        db = db[5:].split("?", 1)[0]
    return Path(db)


def _check_backup_tables(
    tables: set[str], required_tables: Sequence[str] | None, version: int | None, label: str,
) -> None:
    if tables & _VERSIONED_TABLES:
        try:
            check_schema_tables(tables, version)
        except ValueError as exc:
            raise ValueError(f"{label}{exc}") from None
    missing = [name for name in required_tables or () if name not in tables]
    if missing:
        raise ValueError(f"{label}缺少必要資料表：{', '.join(missing)}")


def _validate_sqlite_connection(
    conn: sqlite3.Connection,
    *,
    required_tables: Sequence[str] | None,
    require_nonempty_users: bool,
    label: str,
) -> None:
    integrity = conn.execute("PRAGMA integrity_check").fetchall()
    if integrity != [("ok",)]:
        detail = integrity[0][0] if integrity else "未知錯誤"
        raise ValueError(f"{label}完整性檢查失敗：{detail}")

    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    tables = {row[0] for row in rows}
    if not tables:
        raise ValueError(f"{label}沒有任何資料表（疑為空白資料庫），拒絕備份")

    version = None
    if "database_identity" in tables:
        rows = conn.execute("SELECT id, schema_version FROM database_identity LIMIT 2").fetchall()
        if len(rows) != 1 or rows[0][0] != 1:
            raise ValueError(f"{label}的 database_identity 紀錄異常")
        version = rows[0][1]
    _check_backup_tables(tables, required_tables, version, label)

    if require_nonempty_users:
        if "users" not in tables:
            raise ValueError(f"{label}缺少 users 資料表")
        if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
            raise ValueError(
                f"{label}的 users 資料表是空的（疑為空白或未初始化的資料庫）；"
                "若確定要備份空站點請加上 --allow-empty-users"
            )


def backup_sqlite(
    database_url: str,
    out_dir: Path,
    keep: int,
    now: datetime | None = None,
    *,
    required_tables: Sequence[str] | None = None,
    require_nonempty_users: bool = False,
) -> Path:
    """備份 SQLite 到 out_dir/relay-年月日-時分秒.db，只留最新的 keep 份。回傳這次的備份檔。"""
    source_path = _sqlite_path_from_url(database_url)
    if keep < 1:
        raise ValueError("keep 至少要 1")
    if not source_path.is_file():
        raise ValueError(f"找不到資料庫檔案：{source_path}")
    if source_path.stat().st_size == 0:
        raise ValueError(f"資料庫檔案是空的（0 bytes）：{source_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{PREFIX}", suffix=".tmp", dir=out_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)

    source: sqlite3.Connection | None = None
    target: sqlite3.Connection | None = None
    try:
        source_uri = f"{source_path.resolve().as_uri()}?mode=ro"
        source = sqlite3.connect(source_uri, uri=True)
        source.execute("PRAGMA busy_timeout = 5000")
        _validate_sqlite_connection(
            source,
            required_tables=required_tables,
            require_nonempty_users=require_nonempty_users,
            label="來源資料庫",
        )

        target = sqlite3.connect(tmp_path)
        source.backup(target)
        target.commit()
        _validate_sqlite_connection(
            target,
            required_tables=required_tables,
            require_nonempty_users=require_nonempty_users,
            label="備份資料庫",
        )

        target.close()
        target = None
        source.close()
        source = None

        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise ValueError("備份暫存檔異常為空，已取消此次備份")

        dest = _promote_atomic(tmp_path, out_dir, stamp, ".db")
    except (sqlite3.Error, OSError) as exc:
        raise ValueError(f"SQLite 備份失敗：{exc}") from exc
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()
        if tmp_path.exists():
            tmp_path.unlink()

    _rotate_backups(out_dir, keep, ".db")
    return dest


def _scrub_secret(text: str, secret: str | None, database_url: str) -> str:
    cleaned = text.replace(database_url, "***")
    if secret:
        cleaned = cleaned.replace(secret, "***")
    return cleaned


def _postgres_dump_version(pg_restore: str, dump: Path) -> int:
    # 僅擷取這份備份中的身分表，不連線還原。輸出含 recovery_key，不得寫入檔案或錯誤訊息。
    result = subprocess.run(
        [pg_restore, "--data-only", "--schema", "public", "--table", "database_identity",
         "--file", "-", str(dump)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    error = "PostgreSQL 備份檔的 database_identity 版本驗證失敗"
    if result.returncode != 0:
        raise ValueError(error)
    # pg_dump 預設以 COPY 匯出；依欄名定位，且必須只有一列 id=1。
    lines = result.stdout.split("\n")
    headers = [i for i, line in enumerate(lines) if line.startswith("COPY ")]
    if len(headers) != 1:
        raise ValueError(error)
    start = headers[0]
    header = re.fullmatch(r"COPY public\.database_identity \(([^)]+)\) FROM stdin;", lines[start])
    if not header or start + 2 >= len(lines) or lines[start + 2] != r"\.":
        raise ValueError(error)
    columns = [name.strip() for name in header.group(1).split(",")]
    values = lines[start + 1].split("\t")
    if len(values) != len(columns) or len(set(columns)) != len(columns):
        raise ValueError(error)
    row = dict(zip(columns, values))
    version = row.get("schema_version", "")
    if row.get("id") != "1" or not re.fullmatch(r"[1-9][0-9]{0,8}", version):
        raise ValueError(error)
    return int(version)


def backup_postgres(
    database_url: str,
    out_dir: Path,
    keep: int,
    now: datetime | None = None,
    *,
    required_tables: Sequence[str] | None = None,
    require_nonempty_users: bool = False,
) -> Path:
    """使用 pg_dump + pg_restore --list 備份與驗證 PostgreSQL。帳密僅由環境變數傳遞。"""
    url = make_url(database_url)
    if not url.drivername.startswith("postgresql") or not url.database:
        raise ValueError("這不是有效的 PostgreSQL 連線字串")
    if keep < 1:
        raise ValueError("keep 至少要 1")

    pg_dump = shutil.which("pg_dump")
    pg_restore = shutil.which("pg_restore")
    if not pg_dump or not pg_restore:
        raise ValueError(
            "找不到 pg_dump 或 pg_restore；請安裝 PostgreSQL Client Tools 並將 bin 目錄加入 PATH，"
            "才能進行 PostgreSQL 備份與驗證"
        )

    env = os.environ.copy()
    if url.host:
        env["PGHOST"] = url.host
    if url.port:
        env["PGPORT"] = str(url.port)
    if url.username:
        env["PGUSER"] = url.username
    env["PGDATABASE"] = url.database
    if url.password:
        env["PGPASSWORD"] = url.password
    sslmode = url.query.get("sslmode")
    if isinstance(sslmode, str) and sslmode:
        env["PGSSLMODE"] = sslmode

    if require_nonempty_users:
        psql = shutil.which("psql")
        if not psql:
            raise ValueError("找不到 psql，無法確認 PostgreSQL 來源是否為空")
        check = subprocess.run(
            [psql, "-X", "--no-password", "-tAc", "SELECT 1 FROM users LIMIT 1"],
            env=env, capture_output=True, text=True, check=False,
        )
        if check.returncode != 0:
            raise ValueError("無法檢查 PostgreSQL users 資料表，請確認連線與讀取權限")
        if check.stdout.strip() != "1":
            raise ValueError(
                "來源資料庫的 users 資料表是空的（疑為空白或未初始化的資料庫）；"
                "若確定要備份空站點請加上 --allow-empty-users"
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{PREFIX}", suffix=".tmp", dir=out_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        dump = subprocess.run(
            [pg_dump, "--format=custom", "--no-password", "--file", str(tmp_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if dump.returncode != 0:
            detail = _scrub_secret(dump.stderr.strip() or dump.stdout.strip(), url.password, database_url)
            raise ValueError(f"pg_dump 執行失敗（exit={dump.returncode}）：{detail or '未知錯誤'}")

        if not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise ValueError("pg_dump 產生的備份暫存檔為空")

        verify = subprocess.run(
            [pg_restore, "--list", str(tmp_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if verify.returncode != 0 or not verify.stdout.strip():
            detail = _scrub_secret(verify.stderr.strip() or verify.stdout.strip(), url.password, database_url)
            raise ValueError(f"pg_restore 驗證備份檔失敗：{detail or '目錄清單為空'}")

        tables = set(re.findall(r"\bTABLE\s+public\s+(\w+)\b", verify.stdout))
        version = _postgres_dump_version(pg_restore, tmp_path) if "database_identity" in tables else None
        _check_backup_tables(tables, required_tables, version, "PostgreSQL 備份檔")

        dest = _promote_atomic(tmp_path, out_dir, stamp, ".dump")
    except OSError as exc:
        raise ValueError(f"PostgreSQL 備份失敗：{_scrub_secret(str(exc), url.password, database_url)}") from exc
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    _rotate_backups(out_dir, keep, ".dump")
    return dest
