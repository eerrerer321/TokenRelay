"""只供本機排程查核的營運訊號；公開的 /ready 不顯示帳務細節。"""

from datetime import timedelta
from pathlib import Path
from time import time

from sqlalchemy import func, select

from app.db import utcnow
from app.models import ChainTransfer, Ledger, UsageLog, User


async def check_operations(sm, backup_dir: Path, *, pending_minutes: int, backup_hours: int,
                           postgres: bool = False) -> dict:
    if min(pending_minutes, backup_hours) <= 0:
        raise ValueError("檢查門檻必須大於 0")
    async with sm() as session:
        oldest = await session.scalar(
            select(func.min(UsageLog.created_at)).where(UsageLog.status == "pending")
        )
        unmatched = await session.scalar(
            select(func.count()).select_from(ChainTransfer).where(ChainTransfer.status == "unmatched")
        )
        totals = (select(Ledger.user_id, func.sum(Ledger.amount_micro).label("amount"))
                  .group_by(Ledger.user_id).subquery())
        inconsistent = await session.scalar(
            select(func.count()).select_from(User).outerjoin(totals, totals.c.user_id == User.id)
            .where(User.balance_micro != func.coalesce(totals.c.amount, 0))
        )
    # 只檢查最後成功產出的檔案時間，不能取代實際還原演練。
    pattern = "relay-*.dump" if postgres else "relay-*.db"
    newest = max((p.stat().st_mtime for p in backup_dir.glob(pattern)
                  if p.is_file() and p.stat().st_size > 0), default=None)
    stale = oldest is not None and oldest < utcnow() - timedelta(minutes=pending_minutes)
    late = newest is None or time() - newest > backup_hours * 3600
    return {
        "ok": not (inconsistent or stale or late or unmatched),
        "inconsistent_balances": inconsistent,
        "unmatched_transfers": unmatched,
        "pending_overdue": stale,
        "oldest_pending_seconds": max(0, int((utcnow() - oldest).total_seconds())) if oldest else None,
        "latest_backup_seconds_ago": max(0, int(time() - newest)) if newest else None,
        "backup_overdue": late,
    }
