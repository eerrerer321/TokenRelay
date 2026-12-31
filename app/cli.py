"""站長用的命令列工具。

上游與模型價格寫在 config.ini，可以直接編輯，或用只限本機開啟的後台網頁（/admin）改。
用法：python -m app.cli <指令> --help
"""

import argparse
import asyncio
import json
from pathlib import Path

import httpx
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url

from app.backup import PROJECT_REQUIRED_TABLES, _sqlite_path_from_url, backup_postgres, backup_sqlite
from app.billing import format_usd, usd_to_micro
from app.chain import ChainWatcher
from app.config import ConfigError, get_settings
from app.db import SCHEMA_VERSION, create_tables, make_engine, make_sessionmaker
from app.telegram_bot import TelegramApi, TelegramError
from app.deposits import assign_transfer
from app.instance_lock import instance_lock
from app.models import ChainTransfer, DatabaseIdentity, User
from app.operations import check_operations
from app.reconciliation import adjust_balance


def usd_arg(text: str) -> int:
    try:
        return usd_to_micro(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


async def cmd_list_models(_args, settings, _sm):
    if not settings.models:
        print("config.ini 裡還沒有任何 [model:名稱] 區段")
    for model in sorted(settings.models.values(), key=lambda m: m.name):
        head = f"{model.name:30} 上游={model.upstream}/{model.upstream_model}  "
        if not model.enabled:
            head += "（未開放）"
        if model.kind == "embedding":
            print(head + f"embeddings  輸入 ${format_usd(model.input_price_micro)}/1M tokens")
        elif model.kind == "speech":
            print(head + f"文字轉語音  ${format_usd(model.input_price_micro)}/1M 字元")
        elif model.kind == "image":
            print(head + f"產生圖片  每張 ${format_usd(model.image_price_micro)}")
        else:
            cached = model.cached_input_price_micro
            print(head + f"輸入 ${format_usd(model.input_price_micro)}/1M  "
                  f"快取輸入 {'不打折' if cached is None else f'${format_usd(cached)}/1M'}  "
                  f"輸出 ${format_usd(model.output_price_micro)}/1M  "
                  f"輸出上限 {model.max_output_tokens}  "
                  f"圖片 {f'每張最多 {model.image_tokens} tokens' if model.image_tokens else '不接受'}")


async def cmd_credit(args, _settings, sm):
    async with sm.begin() as session:
        user = (await session.execute(select(User).where(User.email == args.email.lower()))).scalar_one_or_none()
        if user is None:
            raise SystemExit(f"找不到使用者 {args.email}")
        try:
            balance = await adjust_balance(session, user.id, args.usd, args.note, args.operation_id)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    print(f"操作完成，該次調整後餘額 {format_usd(balance)} 美元")


async def cmd_check_operations(args, settings, sm):
    report = await check_operations(
        sm, Path(args.dir), pending_minutes=args.pending_minutes, backup_hours=args.backup_hours,
        postgres=settings.database_url.startswith("postgresql"),
    )
    print(json.dumps(report))
    if not report["ok"]:
        raise SystemExit(1)


async def cmd_list_unmatched(_args, _settings, sm):
    async with sm() as session:
        rows = (await session.execute(
            select(ChainTransfer).where(ChainTransfer.status == "unmatched").order_by(ChainTransfer.id)
        )).scalars().all()
    if not rows:
        print("沒有待處理的轉帳")
    for t in rows:
        print(f"#{t.id} {t.token} raw={t.amount_raw} from={t.from_address} tx={t.tx_hash} 原因={t.note}")


async def cmd_assign_transfer(args, settings, sm):
    try:
        amount = await assign_transfer(sm, settings, args.id, args.email)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(f"已把轉帳 #{args.id} 入帳給 {args.email}：{amount} 美元")


async def cmd_poll_chain(_args, settings, sm):
    if not settings.chain_enabled:
        raise SystemExit("儲值未啟用：config.ini 的 [chain] rpc_url、receive_address 和至少一個 [token:...] 都要填")
    async with httpx.AsyncClient(timeout=20) as http:
        watcher = ChainWatcher(settings, sm, http)
        result = await watcher.poll_once()
        if result is None and not watcher.is_ready():
            raise SystemExit("無法確認鏈高，未完成掃鏈")
    print(json.dumps(result, ensure_ascii=False) if result else "沒有新的已確認區塊")


async def cmd_telegram_id(args, settings, _sm) -> None:
    """列出傳訊息給 bot 的人，讓站長找到自己的 admin_id。"""
    if not settings.telegram_bot_token:
        raise SystemExit("config.ini 的 [telegram] bot_token 還沒填")
    async with httpx.AsyncClient() as http:
        try:
            updates = await TelegramApi(settings.telegram_bot_token, http).call(
                "getUpdates", timeout=0, allowed_updates=["message"])
        except TelegramError as exc:
            raise SystemExit(f"查詢失敗（網站正在跑的話請先停掉）：{exc}") from None
    senders = {u["message"]["from"]["id"]: u["message"]["from"].get("first_name", "")
               for u in updates if u.get("message", {}).get("from")}
    if not senders:
        raise SystemExit("還沒收到訊息：先用你的 Telegram 傳一則訊息給 bot，再執行一次")
    for user_id, name in senders.items():
        print(f"admin_id = {user_id}    （{name}）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="AI 模型轉發站管理工具")
    sub = parser.add_subparsers(required=True)

    p = sub.add_parser("list-models", help="列出 config.ini 裡的模型與價格")
    p.set_defaults(func=cmd_list_models, needs_db=False)

    p = sub.add_parser("telegram-id", help="找出自己的 Telegram 使用者 ID")
    p.set_defaults(func=cmd_telegram_id, needs_db=False)

    p = sub.add_parser("bind-environment", help="核帳與備份後，將相容舊庫綁定到原鏈")
    p.add_argument("--chain", required=True)
    p.set_defaults(adopt=True)

    p = sub.add_parser("auto-upgrade", help="啟動腳本用：帳本版本較舊時先備份再升級")
    p.add_argument("--dir", default="backups", help="升級前備份放哪個資料夾（預設 backups）")
    p.add_argument("--keep", type=int, default=14, help="備份資料夾只留最新的幾份（預設 14）")
    p.set_defaults(func=cmd_auto_upgrade, needs_db=False)

    p = sub.add_parser("check-operations", help="檢查帳本、待處理交易與備份時效")
    p.add_argument("--dir", default="backups")
    p.add_argument("--pending-minutes", type=int, default=10)
    p.add_argument("--backup-hours", type=int, default=26)
    p.set_defaults(func=cmd_check_operations)

    p = sub.add_parser("credit", help="手動調整使用者餘額（可為負數）")
    p.add_argument("--email", required=True)
    p.add_argument("--usd", required=True, type=usd_arg)
    p.add_argument("--note", default="admin")
    p.add_argument("--operation-id", required=True, help="唯一調帳編號，重試同一筆請沿用")
    p.set_defaults(func=cmd_credit)

    p = sub.add_parser("list-unmatched", help="列出對不上訂單的鏈上轉帳")
    p.set_defaults(func=cmd_list_unmatched)

    p = sub.add_parser("assign-transfer", help="把一筆對不上的轉帳人工入帳給某個使用者")
    p.add_argument("--id", required=True, type=int)
    p.add_argument("--email", required=True)
    p.set_defaults(func=cmd_assign_transfer)

    p = sub.add_parser("poll-chain", help="手動掃一次鏈（除錯用）")
    p.set_defaults(func=cmd_poll_chain)

    p = sub.add_parser("backup", help="備份資料庫（伺服器運作中也可以跑）")
    p.add_argument("--dir", default="backups", help="備份放哪個資料夾（預設 backups）")
    p.add_argument("--keep", type=int, default=14, help="只留最新的幾份（預設 14）")
    p.add_argument("--allow-empty-users", action="store_true", help="允許備份 users 資料表為空的資料庫")
    p.set_defaults(func=cmd_backup, needs_db=False)
    return parser


async def cmd_backup(args, settings, _sm):
    url = make_url(settings.database_url)
    backup_fn = backup_postgres if url.drivername.startswith("postgresql") else backup_sqlite
    try:
        dest = backup_fn(
            settings.database_url,
            Path(args.dir),
            args.keep,
            required_tables=PROJECT_REQUIRED_TABLES,
            require_nonempty_users=not args.allow_empty_users,
        )
    except ValueError as exc:
        raise SystemExit(f"備份失敗：{exc}") from None
    print(f"已備份到 {dest}")


def _identity_state(conn) -> tuple[bool, int | None]:
    """（有沒有任何資料表、已綁定帳本的版本）。沒有 database_identity 時版本為 None。只讀不寫。"""
    tables = set(inspect(conn).get_table_names())
    if DatabaseIdentity.__tablename__ not in tables:
        return bool(tables), None
    return True, conn.execute(select(DatabaseIdentity.schema_version)).scalar_one_or_none()


async def cmd_auto_upgrade(args, settings, _sm) -> None:
    """啟動腳本用：帳本版本比程式舊就先備份再升級；已是最新或全新空庫就什麼都不做。

    只處理「已綁定、版本較舊」的帳本。從未綁定環境的舊帳本要人工核帳，鏈名不符一律停下。
    """
    if settings.database_url.startswith("sqlite") and not _sqlite_path_from_url(settings.database_url).is_file():
        print("尚無帳本，啟動時會建立新帳本")
        return
    engine = make_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            has_tables, version = await conn.run_sync(_identity_state)
        if not has_tables:
            print("帳本是空的，啟動時會建立資料表")
            return
        if version is None:
            raise SystemExit("帳本尚未綁定環境（舊版帳本），不自動升級：請先備份、核帳，再手動執行 "
                             f"python -m app.cli bind-environment --chain {settings.chain_name}")
        if version == SCHEMA_VERSION:
            print(f"帳本版本 {version}，已是最新")
            return
        if version > SCHEMA_VERSION:
            raise SystemExit(f"帳本版本 {version} 比程式支援的 {SCHEMA_VERSION} 新，請更新程式，不要用舊版開站")
        url = make_url(settings.database_url)
        backup_fn = backup_postgres if url.drivername.startswith("postgresql") else backup_sqlite
        try:
            # 空站也備份：檔案很小，升級出錯時一律有得回復
            dest = backup_fn(settings.database_url, Path(args.dir), args.keep,
                             required_tables=PROJECT_REQUIRED_TABLES, require_nonempty_users=False)
        except ValueError as exc:
            raise SystemExit(f"升級前備份失敗，未升級：{exc}") from None
        print(f"帳本版本 {version} → {SCHEMA_VERSION}，升級前已備份到 {dest}")
        try:
            async with instance_lock(engine):
                await create_tables(engine, settings, adopt=True)
        except RuntimeError as exc:
            raise SystemExit(f"升級失敗（帳本未變更，備份在 {dest}）：{exc}") from None
        print(f"帳本已升級到版本 {SCHEMA_VERSION}")
    finally:
        await engine.dispose()


async def _run(args) -> None:
    try:
        settings = get_settings()
    except ConfigError as exc:
        raise SystemExit(str(exc)) from None
    if not getattr(args, "needs_db", True):
        await args.func(args, settings, None)
        return
    if settings.database_url.startswith("sqlite") and not _sqlite_path_from_url(settings.database_url).is_file():
        raise SystemExit("找不到既有帳本，請確認 database_url。新站須先啟動服務。")
    engine = make_engine(settings.database_url)
    try:
        if getattr(args, "adopt", False):
            if args.chain != settings.chain_name:
                raise SystemExit("指定鏈名與設定不符")
            async with instance_lock(engine):
                await create_tables(engine, settings, adopt=True)
            print("帳本環境已確認")
            return
        await create_tables(engine, settings)
        await args.func(args, settings, make_sessionmaker(engine))
    finally:
        await engine.dispose()


def main() -> None:
    asyncio.run(_run(build_parser().parse_args()))


if __name__ == "__main__":
    main()
