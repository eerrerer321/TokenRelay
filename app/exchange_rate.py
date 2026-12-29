"""美元對新台幣的參考匯率（只給儲值頁顯示，不影響任何計費或入帳）。

來源：財政部關務署「每旬報關匯率」開放資料（https://data.gov.tw/dataset/6708），每月上、中、下旬各公布一次，
不是即時匯率；下一旬的匯率會提早公布，所以顯示時要連適用期間一起寫。
"""

import asyncio
import json
import logging
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import httpx
from fastapi import APIRouter, Depends, Request

from app.accounts import current_user
from app.models import User

log = logging.getLogger("exchange_rate")
router = APIRouter(prefix="/api", tags=["匯率"])

SOURCE_URL = "https://portal.sw.nat.gov.tw/APGQ/GC331!downLoad?formBean.downLoadFile=CURRENT_JSON"
REFRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 10 * 60  # 抓失敗後隔多久再試，避免每次開頁面都去等對方逾時


def _iso_date(value: str) -> str:
    return datetime.strptime(value, "%Y%m%d").date().isoformat()


def parse_usd_rate(content: bytes) -> dict:
    """格式不對就丟 ValueError：寧可不顯示，也不顯示錯的匯率。"""
    try:
        data = json.loads(content)
        usd = next(item for item in data["items"] if item["code"] == "USD")
        buy, sell = Decimal(usd["buyValue"]), Decimal(usd["sellValue"])
        start, end = _iso_date(data["start"]), _iso_date(data["end"])
    except (StopIteration, KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError(f"匯率資料格式不對（{type(exc).__name__}）") from None
    if not (buy.is_finite() and sell.is_finite() and 0 < buy <= sell):
        raise ValueError("匯率數值不合理")
    if date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("匯率適用期間不合理")
    return {"usd_twd": str((buy + sell) / 2), "buy": str(buy), "sell": str(sell), "start": start, "end": end}


class ExchangeRate:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.value: dict | None = None
        self.next_fetch = 0.0
        self.lock = asyncio.Lock()

    async def get(self) -> dict | None:
        """快取過期才重抓；抓失敗就沿用上一次的值（有附適用期間，看得出是哪一旬），從沒抓到過回 None。"""
        async with self.lock:
            if time.monotonic() >= self.next_fetch:
                try:
                    resp = await self.http.get(SOURCE_URL, headers={"User-Agent": "tokenrelay/0.1"}, timeout=10)
                    resp.raise_for_status()
                    self.value = parse_usd_rate(resp.content)
                    self.next_fetch = time.monotonic() + REFRESH_SECONDS
                except Exception as exc:  # 只是參考資料：對方給什麼怪東西都算抓不到，並隔一段時間再試
                    log.warning("抓不到海關匯率：%s", type(exc).__name__)
                    self.next_fetch = time.monotonic() + RETRY_SECONDS
            return self.value


@router.get("/exchange-rate")
async def exchange_rate(request: Request, _user: User = Depends(current_user)):
    """儲值頁的美元參考匯率；抓不到時 rate 是 null，網頁就不顯示。"""
    return {"rate": await request.app.state.exchange_rate.get()}
