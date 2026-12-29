"""各模型支援的思考程度（reasoning effort），只給「工具設定」頁產生設定用，不影響轉發或計費。

來源：公開的模型資料庫 https://models.dev（OpenCode 內建模型也用這份）。以「上游網址 + 上游模型名稱」比對，
對不上就不猜：網頁不寫思考程度，由工具用自己的預設。
"""

import asyncio
import json
import logging
import re
import time

import httpx
from fastapi import APIRouter, Depends, Request

from app.accounts import current_user
from app.config import Settings
from app.models import User

log = logging.getLogger("model_efforts")
router = APIRouter(prefix="/api", tags=["思考程度"])

SOURCE_URL = "https://models.dev/api.json"
REFRESH_SECONDS = 24 * 3600
FETCH_SECONDS = 30  # 整個下載的期限；httpx 的 timeout 只管每次讀取，對方一直慢慢傳就不會觸發
RETRY_SECONDS = 10 * 60  # 抓失敗後隔多久再試，避免每次開頁面都去等對方逾時
LEVEL_RE = re.compile(r"[a-z]{1,16}")  # 會寫進使用者要執行的指令，只收單純的英文字


def _base(url: str) -> str:
    return url.rstrip("/").removesuffix("/v1").rstrip("/").lower()


def parse_efforts(content: bytes) -> dict[tuple[str, str], list[str]]:
    """整份資料庫 → {(上游網址, 模型名稱): 思考程度}，只留有列出程度的模型。格式不對丟 ValueError。"""
    result: dict[tuple[str, str], list[str]] = {}
    try:
        for provider in json.loads(content).values():
            for model_id, model in provider["models"].items():
                url = (model.get("provider") or {}).get("api") or provider.get("api")
                levels = [v for option in model.get("reasoning_options") or [] if option.get("type") == "effort"
                          for v in option.get("values") or [] if isinstance(v, str) and LEVEL_RE.fullmatch(v)]
                if isinstance(url, str) and levels:
                    result[_base(url), model_id] = levels
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"模型資料庫格式不對（{type(exc).__name__}）") from None
    return result


class ModelEfforts:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.value: dict[tuple[str, str], list[str]] = {}
        self.next_fetch = 0.0
        self.lock = asyncio.Lock()

    async def get(self, settings: Settings) -> dict[str, list[str]]:
        """{本站模型名稱: 思考程度}。快取過期才重抓；抓失敗沿用上一次的值。"""
        async with self.lock:
            if time.monotonic() >= self.next_fetch:
                try:
                    resp = await asyncio.wait_for(
                        self.http.get(SOURCE_URL, headers={"User-Agent": "tokenrelay/0.1"}, timeout=10), FETCH_SECONDS)
                    resp.raise_for_status()
                    # 檔案約 7 MB，放到執行緒解析，不卡住正在轉發的請求
                    self.value = await asyncio.to_thread(parse_efforts, resp.content)
                    self.next_fetch = time.monotonic() + REFRESH_SECONDS
                except Exception as exc:  # 只是輔助資料：對方給什麼怪東西都算抓不到，並隔一段時間再試
                    log.warning("抓不到模型思考程度：%s", type(exc).__name__)
                    self.next_fetch = time.monotonic() + RETRY_SECONDS
            value = self.value
        found = {name: value.get((_base(settings.upstreams[m.upstream].base_url), m.upstream_model))
                 for name, m in settings.open_models().items() if m.kind == "chat"}
        return {name: levels for name, levels in found.items() if levels}


@router.get("/model-efforts")
async def model_efforts(request: Request, _user: User = Depends(current_user)):
    return await request.app.state.model_efforts.get(request.app.state.settings)
