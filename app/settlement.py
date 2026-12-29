"""結算保障、上游參考追蹤與每日預算保留。

本模組提供三項機制，且不更動既有資料表欄位：
1. UsageReference（usage_references）：記錄經遮蔽處理的上游 x-request-id，供後台人工複核與對帳使用。
   契約（供管理後台整合）：
   - 資料表 `usage_references` 以 `usage_id`（外鍵指向 `usage_logs.id`）為主鍵，`request_id` 為最長 200 字元的字串。
   - 一律只寫入經 `sanitize_request_id()` 遮蔽過金鑰與控制字元的識別碼；若無有效值則不寫入。
   - 後台可透過 `REVIEW_STATUSES` 識別需人工複核的用量狀態，並以 `get_usage_reference()` /
     `get_usage_references()` 查詢對應的上游 `x-request-id`。
2. DailyBudgetReserve（daily_budget_reserves）：在啟用每日上游花費上限時，記錄每筆請求依規模與上限
   估算的最壞預算保留金額 `max(hold_micro, worst_supplier_cost_micro)`，並於跨午夜進行中時持續計入。
3. 本地持久化結算復原佇列：當 `settle()` 多次重試仍因資料庫持續寫入失敗而無法完成時，將已知的結算意圖
   寫入依「資料庫識別雜湊 + usage_id」分鍵的本地檔案（不含任何金鑰或提示詞內容）；伺服器重啟並取得
   獨占鎖後，由 `settle_abandoned_holds(sm)` 在轉換未知 `abandoned` 預扣之前優先且僅重放一次。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy import BigInteger, ForeignKey, String, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow

log = logging.getLogger("relay.settlement")

# 需人工複核的結算狀態（排除在正常成功營收之外；abandoned 等未知情況維持預扣金額）
REVIEW_STATUSES: frozenset[str] = frozenset({
    "upstream_timeout",
    "no_usage",
    "abandoned",
    "interrupted",
    "upstream_broken",
    "bad_upstream_response",
    "upstream_error_body",
    "error",
    "over_hold",
})

KEY_LIKE = re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")
_QUEUE_VERSION = 1


class UsageReference(Base):
    """上游回應的 x-request-id 關聯表（僅保存遮蔽後的安全識別碼）。"""

    __tablename__ = "usage_references"

    usage_id: Mapped[int] = mapped_column(ForeignKey("usage_logs.id"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(200))


class UsageOverage(Base):
    """超過預扣的售價差額由站方承擔，不計入使用者帳本。"""

    __tablename__ = "usage_overages"

    usage_id: Mapped[int] = mapped_column(ForeignKey("usage_logs.id"), primary_key=True)
    excess_micro: Mapped[int] = mapped_column(BigInteger)


class DailyBudgetReserve(Base):
    """每日上游預算保留金額（max(預扣, 最壞進價估算)），供跨午夜與並行控管計算。"""

    __tablename__ = "daily_budget_reserves"

    usage_id: Mapped[int] = mapped_column(ForeignKey("usage_logs.id"), primary_key=True)
    reserve_micro: Mapped[int] = mapped_column(BigInteger)


def sanitize_request_id(value: str | None, upstream_key: str = "") -> str | None:
    """清理並遮蔽上游 x-request-id，確保不外洩上游金鑰、不包含控制字元且不超過 200 字元。"""
    if not isinstance(value, str):
        return None
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    if not cleaned:
        return None
    if upstream_key:
        cleaned = cleaned.replace(upstream_key, "[已遮蔽]")
    cleaned = KEY_LIKE.sub("sk-***", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:200]


async def save_usage_reference(session: AsyncSession, usage_id: int, request_id: str | None) -> None:
    """冪等寫入或更新一筆上游 x-request-id 關聯紀錄（假設傳入值已清理或在此再次清理）。"""
    safe_id = sanitize_request_id(request_id)
    if safe_id is None:
        return
    existing = (
        await session.execute(select(UsageReference).where(UsageReference.usage_id == usage_id))
    ).scalar_one_or_none()
    if existing is None:
        session.add(UsageReference(usage_id=usage_id, request_id=safe_id))
    elif existing.request_id != safe_id:
        existing.request_id = safe_id


async def get_usage_reference(session: AsyncSession, usage_id: int) -> str | None:
    """查詢單筆用量對應的遮蔽後上游 request_id（供後台人工複核使用）。"""
    return (
        await session.execute(select(UsageReference.request_id).where(UsageReference.usage_id == usage_id))
    ).scalar_one_or_none()


async def get_usage_references(session: AsyncSession, usage_ids: Sequence[int]) -> dict[int, str]:
    """批次查詢多筆用量對應的上游 request_id（供後台列表對帳使用）。"""
    ids = list(usage_ids)
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(UsageReference.usage_id, UsageReference.request_id).where(UsageReference.usage_id.in_(ids))
        )
    ).all()
    return {uid: rid for uid, rid in rows}


@dataclass(frozen=True)
class SettlementIntent:
    """結算失敗時暫存於本地的已知結算意圖（嚴禁包含金鑰、資料庫連線字串或請求內容）。"""

    usage_id: int
    cost: int
    status: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    upstream_status: int | None = None
    upstream_cost: int | None = None
    upstream_cost_estimated: bool | None = None
    upstream_allowance: int | None = None
    request_id: str | None = None
    referral_rate_bp: int | None = None
    referral_monthly_cap_micro: int | None = None
    upstream: str | None = None  # 實際服務的上游跟預扣時不同（改由免費上游回答）才有；舊版的檔案沒有這欄


def database_key(sm: async_sessionmaker) -> str:
    """綁定帳本而非連線字串：換密碼仍能復原；同一路徑重建新庫不會誤退款。"""
    raw = sm.kw["info"]["recovery_key"]
    if not raw:
        raise RuntimeError("尚未綁定帳本復原識別碼")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def recovery_dir(sm: async_sessionmaker) -> Path:
    """決定該資料庫對應的本地復原佇列目錄（依資料庫識別鍵隔離）。"""
    db_key = database_key(sm)
    override = os.environ.get("BILLING_SETTLEMENT_QUEUE_DIR")
    if override:
        return Path(override) / db_key
    bind = sm.kw.get("bind") or getattr(sm, "bind", None)
    if bind is not None and hasattr(bind, "url"):
        url = bind.url
        if url.drivername.startswith("sqlite") and url.database and url.database != ":memory:":
            return Path(url.database).resolve().parent / ".settlement_recovery" / db_key
    return Path(__file__).resolve().parents[1] / ".settlement_recovery" / db_key


def persist_settlement_intent(sm: async_sessionmaker, intent: SettlementIntent) -> Path:
    """以原子寫檔 + fsync 將已知結算意圖寫入本地復原佇列。"""
    db_key = database_key(sm)
    target_dir = recovery_dir(sm)
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target_path = target_dir / f"{intent.usage_id}.json"

    safe_req_id = sanitize_request_id(intent.request_id)
    payload = {
        "version": _QUEUE_VERSION,
        "db_key": db_key,
        **asdict(intent),
        "request_id": safe_req_id,
        "queued_at": utcnow().isoformat(),
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    tmp_path = target_dir / f".{intent.usage_id}.json.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def _opt_int(value) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError("預期為整數或 None")
    return value


def _opt_bool(value) -> bool | None:
    if value is None:
        return None
    if type(value) is not bool:
        raise ValueError("預期為布林值或 None")
    return value


def _parse_intent_payload(raw: bytes, expected_db_key: str) -> SettlementIntent:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("佇列格式錯誤")
    if data.get("version") != _QUEUE_VERSION or data.get("db_key") != expected_db_key:
        raise ValueError("版本或資料庫識別不符")
    usage_id = data.get("usage_id")
    cost = data.get("cost")
    status = data.get("status")
    if type(usage_id) is not int or usage_id <= 0:
        raise ValueError("usage_id 無效")
    if type(cost) is not int or cost < 0:
        raise ValueError("cost 無效")
    if not isinstance(status, str) or status not in REVIEW_STATUSES | {"ok", "upstream_error", "upstream_unreachable"}:
        raise ValueError("status 無效")
    referral_rate_bp = _opt_int(data.get("referral_rate_bp"))
    if referral_rate_bp is not None and not 0 <= referral_rate_bp <= 10_000:
        raise ValueError("referral_rate_bp 無效")
    referral_monthly_cap_micro = _opt_int(data.get("referral_monthly_cap_micro"))
    if referral_monthly_cap_micro is not None and referral_monthly_cap_micro < 0:
        raise ValueError("referral_monthly_cap_micro 無效")
    upstream = data.get("upstream")
    if upstream is not None and not (isinstance(upstream, str) and 0 < len(upstream) <= 100):
        raise ValueError("upstream 無效")
    return SettlementIntent(
        usage_id=usage_id,
        cost=cost,
        status=status,
        prompt_tokens=_opt_int(data.get("prompt_tokens")),
        completion_tokens=_opt_int(data.get("completion_tokens")),
        cached_tokens=_opt_int(data.get("cached_tokens")),
        upstream_status=_opt_int(data.get("upstream_status")),
        upstream_cost=_opt_int(data.get("upstream_cost")),
        upstream_cost_estimated=_opt_bool(data.get("upstream_cost_estimated")),
        upstream_allowance=_opt_int(data.get("upstream_allowance")),
        request_id=sanitize_request_id(data.get("request_id")),
        referral_rate_bp=referral_rate_bp,
        referral_monthly_cap_micro=referral_monthly_cap_micro,
        upstream=upstream,
    )


def _sort_key(path: Path) -> tuple[int, int | str]:
    try:
        return (0, int(path.stem))
    except ValueError:
        return (1, path.name)


def load_settlement_intents(sm: async_sessionmaker) -> list[tuple[Path, SettlementIntent | None]]:
    """讀取該資料庫對應的所有本地復原項目；損毀或不相符的項目會回傳 (path, None)。"""
    target_dir = recovery_dir(sm)
    if not target_dir.exists():
        return []
    expected_db_key = database_key(sm)
    entries: list[tuple[Path, SettlementIntent | None]] = []
    for path in sorted(target_dir.glob("*.json"), key=_sort_key):
        if path.name.startswith("."):
            continue
        try:
            intent = _parse_intent_payload(path.read_bytes(), expected_db_key)
            if path.stem != str(intent.usage_id):
                raise ValueError("復原檔與用量編號不符")
        except Exception:
            log.exception("本地結算復原檔損毀或資料庫識別不符：%s", path.name)
            entries.append((path, None))
        else:
            entries.append((path, intent))
    return entries


def clear_settlement_intent(path: Path) -> None:
    """移除已成功重放或已處理的復原項目。"""
    path.unlink(missing_ok=True)


def quarantine_corrupt_intent(path: Path) -> None:
    """將無法解析的復原檔改名隔離，避免每次重啟反覆失敗。"""
    target = path.with_suffix(".corrupt")
    try:
        os.replace(path, target)
    except OSError:
        log.error("無法隔離損毀的結算檔，保留原檔供查核")
