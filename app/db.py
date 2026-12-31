"""資料庫連線。同一份程式碼可接 PostgreSQL（正式）或 SQLite（開發／測試）。"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    """一律存「不含時區資訊的 UTC 時間」。SQLite 不保存時區，統一格式才不會比較出錯。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


TAIWAN = timezone(timedelta(hours=8))


def taiwan_day_start(now_utc: datetime) -> datetime:
    """台灣時間「今天 00:00」，換回不含時區的 UTC（跟資料庫一致）。"""
    today = now_utc.replace(tzinfo=timezone.utc).astimezone(TAIWAN).replace(hour=0, minute=0, second=0, microsecond=0)
    return today.astimezone(timezone.utc).replace(tzinfo=None)


def taiwan_month_start(now_utc: datetime) -> datetime:
    """台灣時間「這個月 1 日 00:00」，換回不含時區的 UTC。邀請回饋的每月上限從這裡起算。"""
    today = now_utc.replace(tzinfo=timezone.utc).astimezone(TAIWAN).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    return today.astimezone(timezone.utc).replace(tzinfo=None)


def make_engine(url: str) -> AsyncEngine:
    if not url.startswith("sqlite"):
        return create_async_engine(url, pool_pre_ping=True)

    engine = create_async_engine(url, connect_args={"timeout": 30})

    # SQLite 預設的交易到第一次寫入才上鎖，兩個交易同時「先讀後寫」會互卡（database is locked）。
    # 改成 BEGIN IMMEDIATE：交易一開始就拿寫入鎖，所有交易排隊執行。只影響 SQLite。
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, _record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _on_begin(connection):
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def make_sessionmaker(engine: AsyncEngine, *, recovery_key: str | None = None) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False, info={"recovery_key": recovery_key})


SCHEMA_VERSION = 5
# 啟動、離線升級和備份共用同一份版本清單。None 只代表尚未綁定環境的舊帳本。
PROJECT_REQUIRED_TABLES = (
    "users", "web_sessions", "password_resets", "api_keys", "usage_logs", "ledger",
    "deposit_orders", "chain_transfers", "chain_cursors",
)
BOUND_TABLES = ("database_identity", "manual_adjustments", "usage_resolutions", "usage_references",
                "daily_budget_reserves", "deposit_order_targets", "usage_overages")
V2_NEW_TABLES = frozenset({"referral_codes", "referrals", "referral_commissions"})
V3_NEW_TABLES = frozenset({"referral_terms", "referral_months"})
V4_NEW_TABLES = frozenset({"user_totp", "totp_recovery_codes"})  # 兩步驟驗證
V5_NEW_TABLES = frozenset({"bank_topups"})  # 台幣轉帳回報
_V1_TABLES = frozenset(PROJECT_REQUIRED_TABLES + BOUND_TABLES)
SCHEMA_TABLES = {
    None: frozenset(PROJECT_REQUIRED_TABLES),
    1: _V1_TABLES,
    2: _V1_TABLES | V2_NEW_TABLES,
    3: _V1_TABLES | V2_NEW_TABLES | V3_NEW_TABLES,
    4: _V1_TABLES | V2_NEW_TABLES | V3_NEW_TABLES | V4_NEW_TABLES,
    5: _V1_TABLES | V2_NEW_TABLES | V3_NEW_TABLES | V4_NEW_TABLES | V5_NEW_TABLES,
}


def check_schema_tables(existing: set[str], version: int | None) -> None:
    if version not in SCHEMA_TABLES or ("database_identity" in existing and type(version) is not int):
        raise ValueError("版本不相容，請先離線檢查")
    expected = SCHEMA_TABLES[version]
    missing = expected - existing
    if missing:
        raise ValueError(f"缺少必要資料表：{', '.join(sorted(missing))}")
    mixed = (existing & SCHEMA_TABLES[SCHEMA_VERSION]) - expected
    if mixed:
        raise ValueError(f"版本混搭，出現新版資料表：{', '.join(sorted(mixed))}")


def _create_new_tables(conn, existing: set[str]) -> None:
    # 來源版本已確認完整。只建新增表；若有同名檢視表，必須失敗回滾，不能跳過後寫入新版號。
    additions = SCHEMA_TABLES[SCHEMA_VERSION] - existing
    tables = [Base.metadata.tables[name] for name in sorted(additions)]
    Base.metadata.create_all(conn, tables=tables, checkfirst=False)


def _check_schema(conn, chain: str, chain_id: int | None, adopt: bool) -> str:
    from app.models import ChainCursor, ChainTransfer, DatabaseIdentity, DepositOrder

    inspector = inspect(conn)
    existing = set(inspector.get_table_names())
    identity = DatabaseIdentity.__table__
    for table in Base.metadata.sorted_tables:
        if table.name in existing:
            columns = {c["name"] for c in inspector.get_columns(table.name)}
            missing = set(table.columns.keys()) - columns
            if missing:
                raise RuntimeError(f"資料表 {table.name} 缺少欄位 {sorted(missing)}，請先離線遷移")

    if identity.name in existing:
        rows = conn.execute(select(identity).limit(2)).all()
        if len(rows) != 1 or rows[0].id != 1:
            raise RuntimeError("資料庫版本不相容，請先離線檢查")
        row = rows[0]
        if (row.chain, row.chain_id) != (chain, chain_id):
            raise RuntimeError("資料庫綁定的鏈與設定不符，請為不同環境使用獨立資料庫")
        try:
            check_schema_tables(existing, row.schema_version)
        except ValueError as exc:
            raise RuntimeError(f"資料庫{exc}") from None
        if row.schema_version != SCHEMA_VERSION:
            if not adopt:
                raise RuntimeError("資料庫版本需升級，請先備份、核帳並執行 bind-environment")
            _create_new_tables(conn, existing)
            conn.execute(identity.update().where(identity.c.id == 1).values(schema_version=SCHEMA_VERSION))
        return row.recovery_key

    if existing:
        if not adopt:
            raise RuntimeError("舊資料庫尚未綁定環境，請先備份、核帳並執行 bind-environment")
        # 舊版核心表必須完整，避免把不相干或已損毀的檔案當作可升級的帳本。
        try:
            check_schema_tables(existing, None)
        except ValueError as exc:
            raise RuntimeError(f"來源不是完整的舊版帳本：{exc}") from None
        for model in (ChainCursor, ChainTransfer, DepositOrder):
            if conn.execute(select(model.chain).where(model.chain != chain).limit(1)).first():
                raise RuntimeError("帳本中有其他鏈的紀錄，禁止跨環境沿用")
        if conn.execute(select(DepositOrder.id).where(DepositOrder.status == "pending").limit(1)).first():
            raise RuntimeError("舊版有未結清的儲值訂單，請先在原環境結清並重新備份")
    elif adopt:
        raise RuntimeError("找不到可升級的舊帳本")
    _create_new_tables(conn, existing)
    recovery_key = uuid4().hex
    conn.execute(identity.insert().values(id=1, chain=chain, chain_id=chain_id, schema_version=SCHEMA_VERSION,
                                          recovery_key=recovery_key))
    return recovery_key


async def create_tables(engine: AsyncEngine, settings, *, adopt: bool = False) -> str:
    # CLI 與服務必須載入完全相同的表定義。
    from app import bank_topups, deposits, models, reconciliation, settlement  # noqa: F401

    async with engine.begin() as conn:
        return await conn.run_sync(_check_schema, settings.chain_name, settings.resolved_chain_id(), adopt)
