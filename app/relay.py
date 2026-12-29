"""OpenAI 相容的轉發端點：/v1/models、/v1/chat/completions。

一次請求的生命週期：驗 key → 查模型 → 檢查參數 → 預扣 → 轉發 → 結算。
每一條路徑（成功、上游錯誤、使用者斷線、程式例外）都必須「剛好結算一次」：
沒結算到 → 使用者的錢卡在預扣；結算兩次 → 帳本錯亂。
"""

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from functools import partial
from typing import NoReturn

import anyio
import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select

from app.billing import (
    MICRO,
    HoldRejected,
    apply_discount,
    awaiting_review,
    calc_cost,
    estimate_hold,
    format_usd,
    place_hold,
    settle,
    upstream_spend_today,
)
from app.config import ModelConfig, Settings, UpstreamConfig
from app.models import ApiKey, Referral, ReferralCode
from app.referrals import DISCOUNT_VALID
from app.security import sha256_hex
from app.settlement import SettlementIntent, persist_settlement_intent, sanitize_request_id
from app.upstream_keys import KEY_REJECTED

log = logging.getLogger("relay")
router = APIRouter(prefix="/v1", tags=["轉發（OpenAI 相容）"])

# 白名單：只放行已知「不會讓上游額外收費、或費用已被 max_tokens 限住」的欄位。
# 沒列在這裡的一律拒絕，例如 OpenRouter 的 models（備援到更貴的模型）、plugins、
# OpenAI 的 service_tier（更貴的服務等級）、web_search_options、audio、prediction。
ALLOWED_FIELDS = frozenset({
    "model", "messages", "stream", "stream_options", "max_tokens", "max_completion_tokens", "n",
    "temperature", "top_p", "stop", "presence_penalty", "frequency_penalty", "logit_bias",
    "logprobs", "top_logprobs", "seed", "response_format", "tools", "tool_choice",
    "parallel_tool_calls", "user", "reasoning_effort",
})
# reasoning_content：DeepSeek 思考模式在工具呼叫的多輪對話裡，要把上一輪的思考內容帶回去。
# 它算輸入 token，已經包含在預扣用的請求 byte 數裡
MESSAGE_FIELDS = frozenset({"role", "content", "name", "tool_calls", "tool_call_id", "refusal", "reasoning_content"})
CONTENT_PART_FIELDS = {  # 也擋掉 cache_control 這類會改變計費方式的附加欄位
    "text": frozenset({"type", "text"}),
    "refusal": frozenset({"type", "refusal"}),
    "image_url": frozenset({"type", "image_url"}),
}
IMAGE_URL_FIELDS = frozenset({"url", "detail"})
TOOL_FIELDS = frozenset({"type", "function"})
FUNCTION_FIELDS = frozenset({"name", "description", "parameters", "strict"})
STREAM_OPTION_FIELDS = frozenset({"include_usage", "include_obfuscation"})
MAX_TOKEN_FIELDS = ("max_tokens", "max_completion_tokens")

# 這些錯誤代表請求「一定還沒送到上游」，上游不可能收費 → 全額退款
NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
# 這些上游錯誤是「請求本身有問題」，把（遮蔽過的）原因告訴使用者；其他錯誤一律改成通用訊息
CLIENT_ERROR_STATUS = {400, 404, 413, 422}
# 上游的錯誤原文可能寫出供應商名稱、網址或站方的帳號編號：只寫進站方紀錄，使用者看到的是這段固定文字
UPSTREAM_REJECTED_MESSAGE = "上游拒絕這個請求，請檢查內容長度、參數和訊息格式；仍有問題請聯絡站長"
# 免費上游回這些，多半只是「這個請求」不合（例如內容超過免費模型的 context），不必讓所有人都停用免費上游
FREE_REQUEST_ERRORS = {400, 413, 422}
# 上游前面的閘道（例如 Cloudflare 的 524）等太久先回逾時，後面的模型可能照樣跑完、照樣收費。
# 當下無法知道上游有沒有扣錢 → 保留預扣，站長對照上游帳單後在原用量結案
GATEWAY_TIMEOUT_STATUS = {504, 524}
KEY_LIKE = re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}")


class OpenAIError(Exception):
    """用 OpenAI 的錯誤格式回應，各種客戶端工具才能正確顯示錯誤訊息。"""

    def __init__(self, status: int, message: str, code: str, type_: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.message, self.code, self.type = status, message, code, type_


async def openai_error_handler(request: Request, exc: OpenAIError) -> JSONResponse:
    if request.url.path.startswith("/v1/messages"):  # Claude Code 這類 Anthropic 格式的工具看得懂的錯誤格式
        return JSONResponse({"type": "error", "error": {"type": exc.type, "message": exc.message}},
                            status_code=exc.status)
    return JSONResponse(
        {"error": {"message": exc.message, "type": exc.type, "code": exc.code}}, status_code=exc.status
    )


@dataclass
class KeyAuth:
    user_id: int
    api_key_id: int
    # 使用者送來的標頭：上游要對話 ID（session_header）時，從這裡讀使用者的工具帶的值
    request_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    referred: bool = False  # 用過站長碼，或推薦人的邀請碼沒被停用 → 享邀請折扣


def upstream_session_id(auth: KeyAuth, client_value: str) -> str:
    """給上游的對話 ID：同一段對話固定同一個值，上游才能把它導到同一台機器、命中快取。

    使用者的工具有帶就沿用，但先混入使用者 ID 再雜湊：不同使用者送一樣的值也不會變成同一個 ID，
    也不會把使用者自己填的內容原樣送到上游。沒帶就用 API key 算一個固定值。
    """
    source = f"user:{auth.user_id}:{client_value}" if client_value else f"key:{auth.api_key_id}"
    return "ses_" + sha256_hex(source)[:32]


async def api_key_auth(request: Request) -> KeyAuth:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        token = request.headers.get("x-api-key", "")  # Anthropic 格式的工具（Claude Code）用這個標頭帶 key
    if not token.startswith("sk-"):
        raise OpenAIError(401, "缺少 API key（Authorization: Bearer sk-...）", "invalid_api_key", "authentication_error")
    async with request.app.state.sessionmaker() as session:
        row = (
            await session.execute(
                select(ApiKey.id, ApiKey.user_id, DISCOUNT_VALID.label("referred"))
                .outerjoin(Referral, Referral.invitee_id == ApiKey.user_id)
                .outerjoin(ReferralCode, ReferralCode.user_id == Referral.inviter_id)
                .where(ApiKey.key_hash == sha256_hex(token), ApiKey.is_active.is_(True))
            )
        ).first()
    if row is None:
        raise OpenAIError(401, "API key 無效或已停用", "invalid_api_key", "authentication_error")
    return KeyAuth(user_id=row.user_id, api_key_id=row.id, request_headers=request.headers,
                   referred=bool(row.referred))


@router.get("/models")
async def list_models(request: Request, _auth: KeyAuth = Depends(api_key_auth)):
    names = sorted(request.app.state.settings.open_models())
    # created 是 OpenAI 格式的必填欄位；模型寫在設定檔裡，沒有「建立時間」，填 0
    return {"object": "list", "data": [{"id": name, "object": "model", "created": 0, "owned_by": "relay"}
                                       for name in names]}


# ---------------------------------------------------------------- 請求檢查


async def read_body_limited(request: Request, limit: int) -> bytes:
    """邊讀邊算大小，超過上限立刻中止（不能先整包讀進記憶體再檢查）。"""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise OpenAIError(413, f"請求內容超過上限 {limit} bytes", "request_too_large")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise OpenAIError(413, f"請求內容超過上限 {limit} bytes", "request_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def parse_json_object(raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError：故意塞超深的巢狀陣列
        raise OpenAIError(400, "請求內容不是合法的 JSON", "invalid_json") from None
    if not isinstance(body, dict):
        raise OpenAIError(400, "請求內容必須是 JSON 物件", "invalid_json")
    try:
        # JSON 的 "\ud800" 這種孤立代理字元讀得進來，卻無法轉成 UTF-8：查資料庫、回錯誤訊息時才會爆成 500
        json.dumps(body, ensure_ascii=False).encode("utf-8")
    except (UnicodeEncodeError, RecursionError):
        raise OpenAIError(400, "請求內容含有無效的 Unicode 字元", "invalid_json") from None
    return body


KIND_NAMES = {"chat": "對話", "embedding": "embeddings", "image": "產生圖片", "speech": "文字轉語音"}


def load_route(settings: Settings, name, kind: str = "chat") -> tuple[ModelConfig, UpstreamConfig]:
    if not isinstance(name, str) or not name:
        raise OpenAIError(400, "缺少 model 參數", "missing_model")
    model = settings.open_models().get(name)
    if model is None:  # 下架的模型跟不存在一樣回應
        raise OpenAIError(404, f"模型 {name[:100]} 不存在或未開放", "model_not_found")
    if model.kind != kind:  # 例如拿對話模型打 embeddings：價格的算法不一樣，不能混用
        raise OpenAIError(400, f"模型 {name[:100]} 是{KIND_NAMES[model.kind]}模型，不能用在這個 API",
                          "model_not_supported")
    return model, settings.upstreams[model.upstream]


def reject_unknown_fields(obj: dict, allowed: frozenset, where: str) -> None:
    extra = set(obj) - allowed
    if extra:
        names = ", ".join(sorted(str(k)[:40] for k in extra))[:200]
        raise OpenAIError(400, f"{where}不支援的欄位：{names}（為了避免額外計費，只開放常見參數）",
                          "unsupported_parameter")


@dataclass(frozen=True)
class ImageInput:
    """請求裡的圖片。inline_chars：直接夾帶在請求裡的圖片編碼佔幾個字元。

    圖片按張算 token（模型的 image_tokens），所以這些字元不能再當成文字估一次。
    """

    count: int = 0
    inline_chars: int = 0

    def __add__(self, other: "ImageInput") -> "ImageInput":
        return ImageInput(self.count + other.count, self.inline_chars + other.inline_chars)


DATA_IMAGE_RE = re.compile(r"data:image/[a-z0-9.+-]{1,40};base64,", re.IGNORECASE)


def image_from_url(url) -> ImageInput:
    """一張用網址給的圖片。只有 data:image/…;base64, 後面的編碼不算文字；一般網址照字數算。"""
    match = DATA_IMAGE_RE.match(url) if isinstance(url, str) else None
    return ImageInput(1, len(url) - match.end() if match else 0)


def text_bytes(content: bytes, images: ImageInput, settings: Settings) -> int:
    """送給上游的內容扣掉夾帶的圖片後有多大（估文字 token 用），並檢查文字部分的大小上限。"""
    size = len(content) - images.inline_chars
    if size > settings.max_body_bytes:
        raise OpenAIError(413, f"請求內容（不含圖片）超過上限 {settings.max_body_bytes} bytes", "request_too_large")
    return size


def check_messages(messages: list) -> ImageInput:
    """檢查訊息格式並回傳裡面的圖片。"""
    images = ImageInput()
    for message in messages:
        if not isinstance(message, dict):
            raise OpenAIError(400, "messages 格式錯誤", "invalid_messages")
        reject_unknown_fields(message, MESSAGE_FIELDS, "messages 裡")
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            kind = part.get("type") if isinstance(part, dict) else None
            allowed = CONTENT_PART_FIELDS.get(kind) if isinstance(kind, str) else None  # type 是陣列時不能拿來查表
            if allowed is None:
                raise OpenAIError(400, f"不支援的內容類型：{str(kind)[:40]}", "unsupported_content")
            reject_unknown_fields(part, allowed, "內容區塊裡")
            if kind == "image_url":
                image = part.get("image_url")
                if not isinstance(image, dict):
                    raise OpenAIError(400, "image_url 格式錯誤", "invalid_messages")
                reject_unknown_fields(image, IMAGE_URL_FIELDS, "image_url 裡")
                images += image_from_url(image.get("url"))
    return images


def check_tools(tools) -> None:
    if tools is None:
        return
    if not isinstance(tools, list):
        raise OpenAIError(400, "tools 必須是陣列", "invalid_parameter")
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
            raise OpenAIError(400, "tools 只支援 type=function（由上游代執行的工具會另外計費）",
                              "unsupported_parameter")
        reject_unknown_fields(tool, TOOL_FIELDS, "tools 裡")
        reject_unknown_fields(tool["function"], FUNCTION_FIELDS, "tools.function 裡")


def prepare_upstream_body(body: dict, model: ModelConfig) -> tuple[dict, int, bool, ImageInput]:
    """檢查並改寫請求。回傳（要送給上游的 body、輸出 token 上限、是否串流、圖片）。"""
    reject_unknown_fields(body, ALLOWED_FIELDS, "")
    body = dict(body)

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise OpenAIError(400, "messages 必須是非空陣列", "invalid_messages")
    images = check_messages(messages)
    if images.count and model.image_tokens <= 0:
        raise OpenAIError(400, "這個模型沒有開放圖片輸入", "images_not_supported")
    if body.get("tools") and not model.tools:
        raise OpenAIError(400, "這個模型是純聊天，不支援工具呼叫（tools），請改用其他模型", "tools_not_supported")
    check_tools(body.get("tools"))

    n = body.get("n")
    if n is not None and not (type(n) is int and n == 1):
        raise OpenAIError(400, "只支援 n=1（一次要多份回答，費用會乘以 n）", "unsupported_parameter")

    # 輸出上限：兩種欄位都先拿掉，只用「這個模型的上游認得的那一個欄位」送出，值壓在模型上限內。
    # 如果照使用者給的欄位原樣轉送，上游不認得那個欄位時會改用自己的預設值，實際輸出就可能超過預扣。
    requested = []
    for field in MAX_TOKEN_FIELDS:
        value = body.pop(field, None)
        if value is None:
            continue
        if type(value) is not int or value <= 0:
            raise OpenAIError(400, f"{field} 必須是正整數", "invalid_parameter")
        requested.append(value)
    output_cap = min(requested + [model.max_output_tokens])
    body[model.max_tokens_field] = output_cap

    stream = body.get("stream")
    if stream is not None and type(stream) is not bool:
        raise OpenAIError(400, "stream 必須是 true 或 false", "invalid_parameter")
    stream = stream is True
    if "stream_options" in body:
        options = body["stream_options"]
        if not isinstance(options, dict):
            raise OpenAIError(400, "stream_options 格式錯誤", "invalid_parameter")
        reject_unknown_fields(options, STREAM_OPTION_FIELDS, "stream_options 裡")
    if stream:
        # 強制要求上游在串流最後附上用量，否則站方無法按實際 token 計費
        body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}

    body["model"] = model.upstream_model
    return body, output_cap, stream, images


def encode_upstream_body(body: dict) -> bytes:
    """在預扣之前就先編碼好：Python 讀得進來、卻無法轉送的值（例如 NaN）在這裡就擋掉，
    不會發生「錢已經扣了，請求卻根本送不出去」。

    所有格式送上游都經過這裡：順便拿掉使用者的識別碼（OpenAI 格式的 user），
    上游只看得到站方，看不到 key 後面是哪位使用者。跟計費無關。
    """
    body = {k: v for k, v in body.items() if k != "user"}
    try:
        return json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, RecursionError):  # RecursionError：超深的巢狀（parse_json_object 通常已先擋下）
        raise OpenAIError(400, "請求包含無法轉送的內容（NaN、Infinity 或過深的巢狀）", "invalid_json") from None


def _valid_count(value) -> bool:
    return type(value) is int and value >= 0


def parse_cached_tokens(usage: dict, prompt: int) -> int:
    """prompt_tokens 裡有多少是快取命中。各家欄位不同：
    OpenAI 格式（OpenAI、OpenRouter、Gemini 等）放在 prompt_tokens_details.cached_tokens；
    DeepSeek 放在 prompt_cache_hit_tokens。看不懂或數字不合理 → 當作 0，照一般輸入價收。"""
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = usage.get("prompt_cache_hit_tokens")
    return cached if _valid_count(cached) and cached <= prompt else 0


Usage = tuple[int, int, int]  # (輸入 tokens, 輸出 tokens, 輸入裡快取命中的 tokens)


def parse_usage(usage) -> tuple[int, int, int] | None:
    """回傳 (輸入 tokens, 輸出 tokens, 輸入裡快取命中的 tokens)。"""
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if _valid_count(prompt) and _valid_count(completion):
        return prompt, completion, parse_cached_tokens(usage, prompt)
    return None


def usage_from_sse_line(line: str) -> tuple[int, int, int] | None:
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
    except ValueError:
        return None
    return parse_usage(obj.get("usage")) if isinstance(obj, dict) else None


def upstream_error_message(content: bytes) -> str:
    try:
        data = json.loads(content)
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
        if isinstance(error, str):
            return error
        if isinstance(data.get("message"), str):
            return data["message"]
    return content.decode("utf-8", "replace")


# ---------------------------------------------------------------- 轉發與結算


class SettlingStreamingResponse(StreamingResponse):
    """不論正常結束、使用者中途斷線或出錯，最後一定會呼叫 on_close（用來結算）。

    使用者斷線時 Starlette 會取消串流；寫在 generator 裡的 finally 不一定有機會執行
    （例如 generator 還沒開始跑就斷線了），所以結算掛在回應物件最外層，並用 shield 擋住取消。
    """

    def __init__(self, content, *, on_close, **kwargs):
        super().__init__(content, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                aclose = getattr(self.body_iterator, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except Exception:  # generator 已經因錯誤結束，關閉失敗不影響結算
                        pass
                await self._on_close()


# 有些上游會在用量裡附上「這次花了站方多少錢」：OpenRouter 的 cost／cost_details、
# opencode 的 cost／opencode（含用掉多少方案額度）。這是站方的進價，不能轉給使用者
UPSTREAM_COST_FIELDS = ("cost", "cost_details", "opencode")


def strip_upstream_cost(data: dict) -> dict:
    """拿掉用量裡的上游成本，回傳拿掉的欄位（收益試算要用；空的 = 沒改到）。

    用量可能在最外層（chat、responses、messages），或包在 response（Responses 串流的 response.completed）、
    message（Anthropic 串流的 message_start）裡。
    """
    removed = {}
    for holder in (data, data.get("response"), data.get("message")):
        usage = holder.get("usage") if isinstance(holder, dict) else None
        if isinstance(usage, dict):
            for key in UPSTREAM_COST_FIELDS:
                if key in usage:
                    removed[key] = usage.pop(key)
    return removed


def strip_upstream_cost_from_sse(line: str) -> tuple[str, dict]:
    """串流的一行（data: {...}）：有上游成本就拿掉後重新編碼，沒有就原樣回傳。也回傳拿掉的欄位。"""
    if not line.startswith("data:") or not any(f'"{key}"' in line for key in UPSTREAM_COST_FIELDS):
        return line, {}
    try:
        data = json.loads(line[5:])
    except ValueError:
        return line, {}
    removed = strip_upstream_cost(data) if isinstance(data, dict) else {}
    if not removed:
        return line, {}
    return "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")), removed


MAX_REPORTED_USD = Decimal(1_000_000)  # 上游回報的單筆花費超過這個數字一定是錯的，當作沒回報


def reported_usd_to_micro(value) -> int | None:
    """上游回報的美元數字（例如 0.00412）→ micro，無條件進位。不是正常數字就回 None（當作沒回報）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or amount > MAX_REPORTED_USD:
        return None
    return int((amount * MICRO).to_integral_value(rounding=ROUND_CEILING))


def estimate_daily_budget_reserve(
    settings: Settings,
    model: ModelConfig,
    hold: int,
    *,
    body_bytes: int = 0,
    images: int = 0,
    output_cap: int = 0,
    has_tools: bool = False,
    chars: int = 0,
) -> int | None:
    """啟用每日上游花費上限時，回傳 max(客戶端預扣, 最壞進價估算)；未啟用時回傳 None。

    進價假設：
    - 啟用 daily_upstream_limit_usd 時，不得信任售價充當進價，必須明確設定該模型對應的進價欄位；
    - 文字類模型若設定 cost_cached_input_price_micro，最壞輸入單價取 max(一般進價, 快取進價)；
    - 圖片模型（image）必須明確設定 cost_image_price_micro（每張進價），未知則回 503 拒絕服務。
    """
    if settings.daily_upstream_limit_micro is None:
        return None
    if model.kind == "image":
        cost_image = model.cost_image_price_micro
        if cost_image is None or cost_image < 0:
            raise OpenAIError(
                503,
                "站方啟用了每日花費上限，但此圖片模型未設定每張進價（cost_image_price_micro），暫停服務",
                "upstream_cost_not_configured",
                "server_error",
            )
        return max(hold, cost_image)

    if model.cost_input_price_micro is None or model.cost_input_price_micro < 0:
        raise OpenAIError(
            503,
            "站方啟用了每日花費上限，但此模型未設定進價（cost_input_price_micro），暫停服務",
            "upstream_cost_not_configured",
            "server_error",
        )
    worst_in = model.cost_input_price_micro
    if model.cost_cached_input_price_micro is not None:
        if model.cost_cached_input_price_micro < 0:
            raise OpenAIError(
                503,
                "站方啟用了每日花費上限，但此模型快取進價設定無效，暫停服務",
                "upstream_cost_not_configured",
                "server_error",
            )
        worst_in = max(worst_in, model.cost_cached_input_price_micro)

    if model.kind == "speech":
        supplier_worst = calc_cost(chars, 0, worst_in, 0)
    elif model.kind == "embedding":
        supplier_worst = estimate_hold(body_bytes, 0, 0, 0, worst_in, 0)
    else:
        if model.cost_output_price_micro is None or model.cost_output_price_micro < 0:
            raise OpenAIError(
                503,
                "站方啟用了每日花費上限，但此模型未設定輸出進價（cost_output_price_micro），暫停服務",
                "upstream_cost_not_configured",
                "server_error",
            )
        supplier_worst = estimate_hold(
            body_bytes, images, model.image_tokens, output_cap, worst_in, model.cost_output_price_micro,
            has_tools=has_tools,
        )
    return max(hold, supplier_worst)


def is_error_payload(data: dict) -> bool:
    """判斷上游回傳（HTTP 200 JSON 或 SSE 事件）是否為錯誤物件（排除正常的 error: null）。"""
    err = data.get("error")
    if err is not None and err is not False:
        return True
    if data.get("type") in ("error", "response.failed") or data.get("status") == "failed":
        return True
    resp_obj = data.get("response")
    if isinstance(resp_obj, dict):
        if resp_obj.get("status") == "failed":
            return True
        resp_err = resp_obj.get("error")
        if resp_err is not None and resp_err is not False:
            return True
    return False


@dataclass
class StreamProgress:
    usage: Usage | None = None
    completed: bool = False
    has_error: bool = False


class ChatStreamUsage:
    """從串流的每一行找用量。不同 API 的串流格式不同，各自有一個這樣的類別（見 app/apis.py）。"""

    def __init__(self):
        self.usage: Usage | None = None

    def feed(self, line: str) -> None:
        usage = usage_from_sse_line(line)
        if usage is not None:
            self.usage = usage


@dataclass(frozen=True)
class ApiFormat:
    """一種上游 API 的轉發方式：打哪個網址、怎麼從回應和串流讀出用量。"""

    path: str  # 接在上游 base_url 後面，例如 /chat/completions
    usage_from_json: Callable[[dict], Usage | None]
    stream_usage: Callable[[], object]  # 回傳有 feed(line) 方法和 usage 屬性的物件
    anthropic: bool = False  # True：打上游的 anthropic_base_url，用 x-api-key 驗證


CHAT_API = ApiFormat("/chat/completions", lambda data: parse_usage(data.get("usage")), ChatStreamUsage)
ANTHROPIC_VERSION = "2023-06-01"


class RelayJob:
    """一次已經預扣過的轉發。finish() 只會生效一次，並釋放同時請求數的名額。"""

    SETTLE_ATTEMPTS = 3

    def __init__(self, state, auth: KeyAuth, model: ModelConfig, upstream: UpstreamConfig, content: bytes,
                 hold: int, usage_id: int, api: ApiFormat = CHAT_API, cost: Callable[[Usage], int] | None = None,
                 *, budget_reserve: int | None = None, discount_bp: int = 0, free_allowed: bool = True):
        self.sm = state.sessionmaker
        self.http: httpx.AsyncClient = state.http
        self.limiter = state.limiter
        self.settings = state.settings
        self.auth, self.model, self.content = auth, model, content
        self.hold, self.usage_id = hold, usage_id
        self.reserve = budget_reserve if budget_reserve is not None else hold
        self.api = api
        self._cost = cost
        self.discount_bp = discount_bp
        self.key_pool = state.upstream_keys
        self.upstream_key = ""  # 這次實際用的那把；送出前才從共用池挑（見 _open_with_pool）
        self.free = False  # 這次是不是由免費上游回答
        self.free_allowed = free_allowed
        self.failed_free = (0, 0)  # 免費上游回了錯誤、卻仍回報的（花費, 方案額度），micro-USD
        self._use_upstream(upstream)
        self.settled = False
        self.db_settled = False
        self.intent_persisted = False
        self.settle_skipped = False
        self.manual_review_required = False
        self.upstream_request_id: str | None = None
        self.upstream_reported: dict = {}  # 上游在用量裡附的成本欄位（已從回應拿掉，只給收益試算用）

    def _use_upstream(self, upstream: UpstreamConfig) -> None:
        self.upstream = upstream
        # 網址格式、附加標頭在讀設定檔時就驗證過（UpstreamConfig），這裡建立請求不會因為它們失敗。
        # 附加標頭先放，站方自己的驗證標頭後放（設定檔也禁止寫這些名稱）
        self.headers = {**upstream.headers, "Content-Type": "application/json"}
        if upstream.session_header:
            client_value = self.auth.request_headers.get(upstream.session_header, "")
            self.headers[upstream.session_header] = upstream_session_id(self.auth, client_value)
        if self.api.anthropic:
            self.url = upstream.anthropic_base_url.rstrip("/") + self.api.path
            # 不轉送使用者的 anthropic-beta 標頭：beta 功能可能改變計費（例如更長的 context 價格不同）
            self.headers["anthropic-version"] = ANTHROPIC_VERSION
        else:
            self.url = upstream.base_url.rstrip("/") + self.api.path

    def cost(self, usage: Usage) -> int:
        """這筆要收多少（已套用邀請折扣）。"""
        return apply_discount(self._list_cost(usage), self.discount_bp)

    def _list_cost(self, usage: Usage) -> int:
        if self._cost is not None:  # 例如圖片按張數計費
            return self._cost(usage)
        return calc_cost(usage[0], usage[1], self.model.input_price_micro, self.model.output_price_micro or 0,
                         cached_tokens=usage[2], cached_input_price_micro=self.model.cached_input_price_micro)

    def upstream_spend(self, usage: Usage | None, *, rejected: bool = False) -> tuple[int | None, bool | None, int | None]:
        """這個請求總共花了站方多少：回答的上游，加上先失敗的免費上游回報的花費。rejected = 回答的上游明確沒收費。"""
        spend, estimated, allowance = self._answer_spend(usage)
        extra_spend, extra_allowance = self.failed_free
        if extra_spend and spend is None and rejected:
            spend, estimated = 0, False
        return (spend + extra_spend if spend is not None else None, estimated,
                (allowance or 0) + extra_allowance if extra_allowance else allowance)

    def _answer_spend(self, usage: Usage | None) -> tuple[int | None, bool | None, int | None]:
        """（上游收站方多少、是不是估的、用掉多少 opencode Go 方案額度）。用於收益試算，不影響收費。

        上游有回報 cost 就用回報值（opencode Go 額度內是 0，額度另外記）；沒有就用進價 × token 數或每張進價估算；
        進價沒填 → 不知道（None）。
        """
        cost = reported_usd_to_micro(self.upstream_reported.get("cost"))
        opencode = self.upstream_reported.get("opencode")
        allowance = reported_usd_to_micro(opencode.get("allowance")) if isinstance(opencode, dict) else None
        if cost is not None:
            return cost, False, allowance
        if self.free:
            return 0, False, allowance
        model = self.model
        if usage is None:
            return None, None, allowance
        if model.kind == "image":
            cost_image = model.cost_image_price_micro
            if cost_image is None:
                return None, None, allowance
            return usage[1] * cost_image, True, allowance
        if (self._cost is not None or model.cost_input_price_micro is None
                or (model.kind == "chat" and model.cost_output_price_micro is None)):
            return None, None, allowance
        estimate = calc_cost(usage[0], usage[1], model.cost_input_price_micro, model.cost_output_price_micro or 0,
                             cached_tokens=usage[2], cached_input_price_micro=model.cost_cached_input_price_micro)
        return estimate, True, allowance

    def sanitize(self, text: str) -> str:
        """上游的錯誤訊息可能夾帶站方的 key 或類似 key 的字串，寫進站方紀錄前先遮掉。"""
        if self.upstream_key:  # 空字串的 key（不需要 key 的本機上游）用 replace 會在每個字元之間插入遮蔽字樣
            text = text.replace(self.upstream_key, "[已遮蔽]")
        return KEY_LIKE.sub("sk-***", text)[:300]

    async def _check_overrun_alert(self, cost: int, spend: int | None) -> None:
        if cost > self.hold:
            log.warning("用量 #%s 實際計費 %s 超過預扣 %s，已依預扣上限結算並標記 over_hold",
                        self.usage_id, cost, self.hold)
        if spend is not None and spend > self.reserve:
            log.warning("用量 #%s 真實上游花費 %s 超出預算保留 %s", self.usage_id, spend, self.reserve)
        daily_limit = getattr(self.settings, "daily_upstream_limit_micro", None)
        if daily_limit is not None and ((spend is not None and spend > self.reserve) or cost > self.hold):
            try:
                async with self.sm() as s:
                    total_today = await upstream_spend_today(s)
            except Exception:
                log.exception("告警檢查失敗：無法讀取今日上游花費（usage_id=%s）", self.usage_id)
                return
            if total_today >= daily_limit:
                log.error(
                    "告警：今日上游花費已達或超出每日上限，後續請求將暫停（usage_id=%s, spent_today=%s, limit=%s, spend=%s, reserve=%s）",
                    self.usage_id, total_today, daily_limit, spend, self.reserve,
                )

    async def finish(self, cost: int, status: str, usage: Usage | None = None,
                     upstream_status: int | None = None) -> None:
        if self.settled:
            return
        self.settled = True
        prompt_tokens = usage[0] if usage else None
        completion_tokens = usage[1] if usage else None
        cached_tokens = usage[2] if usage else None
        try:
            try:
                spend, estimated, allowance = self.upstream_spend(
                    usage, rejected=status in ("upstream_error", "upstream_unreachable"))
            except Exception:  # 只是收益試算用的數字，算錯也不能讓這筆停在 pending
                log.exception("用量 #%s 的上游花費算不出來", self.usage_id)
                spend = estimated = allowance = None
            with anyio.CancelScope(shield=True):
                settle_kwargs: dict = {
                    "cost": cost,
                    "status": status,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cached_tokens": cached_tokens,
                    "upstream_status": upstream_status,
                    "upstream_cost": spend,
                    "upstream_cost_estimated": estimated,
                    "upstream_allowance": allowance,
                }
                served_by = self.upstream.name if self.free else None
                if served_by:
                    settle_kwargs["upstream"] = served_by
                if self.upstream_request_id is not None:
                    settle_kwargs["request_id"] = self.upstream_request_id
                for attempt in range(1, self.SETTLE_ATTEMPTS + 1):
                    try:
                        settled = await settle(self.sm, self.usage_id, **settle_kwargs)
                        if settled:
                            self.db_settled = True
                            await self._check_overrun_alert(cost, spend)
                        else:
                            self.db_settled = False
                            self.settle_skipped = True
                            log.warning("用量 #%s 結算略過（已非 pending 或不存在），intended_status=%s, cost=%s",
                                        self.usage_id, status, cost)
                        break
                    except Exception:
                        # settle 靠 status='pending' 條件保證冪等，重試不會重複結算
                        if attempt == self.SETTLE_ATTEMPTS:
                            intent = SettlementIntent(
                                usage_id=self.usage_id,
                                cost=cost,
                                status=status,
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                                cached_tokens=cached_tokens,
                                upstream_status=upstream_status,
                                upstream_cost=spend,
                                upstream_cost_estimated=estimated,
                                upstream_allowance=allowance,
                                request_id=self.upstream_request_id,
                                upstream=served_by,
                            )
                            try:
                                persist_settlement_intent(self.sm, intent)
                            except Exception:
                                self.intent_persisted = False
                                self.manual_review_required = True
                                log.critical(
                                    "用量 #%s 結算失敗且無法寫入本地復原佇列，預扣維持保留並標記待人工複核（status=%s, cost=%s）",
                                    self.usage_id, status, cost,
                                )
                            else:
                                self.intent_persisted = True
                                log.error(
                                    "用量 #%s 結算寫入失敗 %s 次，已寫入本地復原佇列待重啟補結算（status=%s, cost=%s）",
                                    self.usage_id, self.SETTLE_ATTEMPTS, status, cost,
                                )
                        else:
                            await anyio.sleep(0.5 * attempt)
        finally:
            self.limiter.release(self.auth.user_id)

    async def _send_failed(self, exc: Exception) -> NoReturn:
        # 請求一定沒送出 → 上游不可能收費，嘗試全額退；若結算未成功寫入，不可向客戶承諾這次不收費
        if isinstance(exc, NOT_SENT_ERRORS):
            await self.finish(0, "upstream_unreachable")
            if self.db_settled:
                raise OpenAIError(502, "連不到上游，這次不收費", "upstream_unreachable", "api_error") from exc
            if self.intent_persisted:
                raise OpenAIError(502, "連不到上游，預扣退款尚待補結算，請稍後查詢餘額",
                                  "upstream_unreachable", "api_error") from exc
            raise OpenAIError(502, "連不到上游，結算寫入失敗已轉人工複核，預扣暫保留",
                              "upstream_unreachable", "api_error") from exc
        await self.finish(self.hold, "upstream_broken")
        raise OpenAIError(502, "上游連線中途中斷", "upstream_broken", "api_error") from exc

    async def upstream_error(self, status: int, content: bytes) -> NoReturn:
        if status in GATEWAY_TIMEOUT_STATUS:
            await self.finish(self.hold, "upstream_timeout", upstream_status=status)
            log.warning("上游逾時 HTTP %s（model=%s，用量 #%s），保留預扣，請對照上游帳單確認",
                        status, self.model.name, self.usage_id)
            raise OpenAIError(504, "上游處理逾時：上游可能已經產生費用，這次保留預扣；站長確認上游沒收費會退回",
                              "upstream_timeout", "api_error")
        await self.finish(0, "upstream_error", upstream_status=status)
        if status in CLIENT_ERROR_STATUS:
            # %r：原文裡的換行會跳脫，不能偽造出另一行紀錄
            log.warning("上游回應 HTTP %s（model=%s，用量 #%s）：%r", status, self.model.name, self.usage_id,
                        self.sanitize(upstream_error_message(content)))
        else:
            log.warning("上游回應 HTTP %s（model=%s）", status, self.model.name)
        if not self.db_settled:
            suffix = "（預扣退款尚待補結算）" if self.intent_persisted else "（結算寫入失敗，已轉人工複核，預扣暫保留）"
            if status in CLIENT_ERROR_STATUS:
                raise OpenAIError(status, f"{UPSTREAM_REJECTED_MESSAGE}{suffix}", "upstream_rejected")
            if status == 429:
                raise OpenAIError(429, f"上游忙碌或額度受限，請稍後再試{suffix}",
                                  "upstream_rate_limited", "rate_limit_error")
            if status in (401, 403):
                raise OpenAIError(502, f"上游驗證失敗，請通知站長{suffix}", "upstream_auth_error", "api_error")
            raise OpenAIError(502, f"上游錯誤（HTTP {status}）{suffix}", "upstream_error", "api_error")
        if status in CLIENT_ERROR_STATUS:
            raise OpenAIError(status, UPSTREAM_REJECTED_MESSAGE, "upstream_rejected")
        if status == 429:
            raise OpenAIError(429, "上游忙碌或額度受限，請稍後再試", "upstream_rate_limited", "rate_limit_error")
        if status in (401, 403):
            raise OpenAIError(502, "上游驗證失敗，請通知站長", "upstream_auth_error", "api_error")
        raise OpenAIError(502, f"上游錯誤（HTTP {status}），這次不收費", "upstream_error", "api_error")

    async def _open(self) -> httpx.Response:
        """送出請求並拿到上游的狀態碼與標頭，內文還沒讀。有設定免費上游就先試，不行才走付費上游。"""
        resp = await self._open_free()
        if resp is None:
            try:
                resp = await self._open_with_pool(self.content)
            except httpx.HTTPError as exc:
                await self._send_failed(exc)
        self.upstream_request_id = sanitize_request_id(resp.headers.get("x-request-id"), self.upstream_key)
        return resp

    async def _open_free(self) -> httpx.Response | None:
        """先試免費上游；不能用就回 None，改走付費上游。

        免費上游不收站方錢，所以跟付費上游不同：任何失敗都可以改送，不會重複付費。
        只在還沒收到內容時切換；已經開始串流才出錯，不能再從頭送一次給使用者。
        """
        free = self.settings.upstreams.get(self.model.free_upstream)
        if free is None or not self.free_allowed or self.key_pool.paused(free.name):
            return None
        if (self.api.anthropic and not free.anthropic_base_url) or (self.api.path == "/responses" and not free.responses):
            return None  # 免費上游沒有這種格式的入口
        paid = self.upstream
        self._use_upstream(free)
        try:
            resp = await self._open_with_pool(self._free_content())
            if resp.status_code < 400:
                if not await self._is_json_error(resp):
                    self.free = True
                    return resp
                self.key_pool.pause(free.name)
            elif resp.status_code not in FREE_REQUEST_ERRORS:
                self.key_pool.pause(free.name, resp.headers.get("retry-after"))
            await resp.aclose()
        except httpx.HTTPError as exc:
            log.warning("免費上游 %s 連線失敗（%s）", free.name, type(exc).__name__)
            self.key_pool.pause(free.name)
        finally:
            if not self.free:
                self._use_upstream(paid)
        return None

    def _free_content(self) -> bytes:
        body = json.loads(self.content)
        body["model"] = self.model.free_upstream_model
        limit = self.model.free_max_output_tokens
        for name in (*MAX_TOKEN_FIELDS, "max_output_tokens"):
            if limit and name in body:
                body[name] = min(body[name], limit)
        return encode_upstream_body(body)

    async def _is_json_error(self, resp: httpx.Response) -> bool:
        """HTTP 200 但內容是錯誤。讀過的內容會留在 resp 裡，後面照常再讀一次。

        錯誤裡仍附了花費就先記下來：接著會改走付費上游，不記的話站方支出會少算。
        """
        if "application/json" not in resp.headers.get("content-type", "").lower():
            return False
        try:
            data = json.loads(await resp.aread())
        except ValueError:
            return True
        if not isinstance(data, dict):
            return True
        if not is_error_payload(data):
            return False
        reported = strip_upstream_cost(data)
        opencode = reported.get("opencode")
        self.failed_free = (
            reported_usd_to_micro(reported.get("cost")) or 0,
            (reported_usd_to_micro(opencode.get("allowance")) or 0) if isinstance(opencode, dict) else 0,
        )
        return True

    async def _open_with_pool(self, content: bytes) -> httpx.Response:
        """上游有多把 key 時，這把被拒絕（驗證失敗、額度或流量受限）就換下一把重送；全部被拒絕才回傳最後的錯誤。

        其他錯誤（逾時、5xx）不換 key 重送：上游可能已經開始處理，重送會重複收費。
        """
        tried: set[str] = set()
        denied: list[str] = []
        key = self.key_pool.pick(self.upstream, self.auth.user_id)
        while True:
            self.upstream_key = key
            resp = await self._send(key, content)
            if resp.status_code not in KEY_REJECTED:
                self.key_pool.accepted(self.upstream, self.auth.user_id, key, denied)
                return resp
            tried.add(key)
            if resp.status_code == 429:
                self.key_pool.rate_limited(self.upstream, key, resp.headers.get("retry-after"))
            else:
                denied.append(key)
            key = self.key_pool.pick(self.upstream, self.auth.user_id, frozenset(tried))
            if key is None:
                return resp
            await resp.aclose()

    async def _send(self, key: str, content: bytes) -> httpx.Response:
        if not key:  # 不需要 key 的上游：空的 Bearer 標頭格式不合法，送不出去
            key_header = {}
        elif self.api.anthropic and self.upstream.anthropic_auth == "x-api-key":
            key_header = {"x-api-key": key}
        else:
            key_header = {"Authorization": f"Bearer {key}"}
        request = self.http.build_request("POST", self.url, content=content, headers={**self.headers, **key_header})
        return await self.http.send(request, stream=True)

    async def _fail_from_error_response(self, resp: httpx.Response) -> NoReturn:
        try:
            content = await resp.aread()
        except httpx.HTTPError:
            content = b""  # 讀錯誤內文失敗不影響「上游已明確拒絕」這個事實，照樣退款
        finally:
            await resp.aclose()
        await self.upstream_error(resp.status_code, content)

    async def run_once(self) -> Response:
        try:
            resp = await self._open()
            if resp.status_code >= 400:
                await self._fail_from_error_response(resp)
            try:
                content = await resp.aread()
            except httpx.HTTPError as exc:
                await self.finish(self.hold, "upstream_broken")
                raise OpenAIError(502, "上游連線中途中斷", "upstream_broken", "api_error") from exc
            finally:
                await resp.aclose()
            # 有些上游在 HTTP 200 的回應裡回報錯誤；先遮掉站方 key 再解析
            if self.upstream_key:
                content = content.replace(self.upstream_key.encode(), "[已遮蔽]".encode())
            try:
                data = json.loads(content)
            except ValueError:
                data = None
            if not isinstance(data, dict):
                await self.finish(self.hold, "bad_upstream_response", upstream_status=resp.status_code)
                raise OpenAIError(502, "上游回應格式錯誤", "bad_upstream_response", "api_error")
            if is_error_payload(data):
                self.upstream_reported = strip_upstream_cost(data)
                await self.finish(self.hold, "upstream_error_body", self.api.usage_from_json(data),
                                  upstream_status=resp.status_code)
                raise OpenAIError(502, "上游回傳錯誤，預扣待核對（詳細內容[已遮蔽]）", "upstream_error_body", "api_error")
            usage = self.api.usage_from_json(data)
            self.upstream_reported = strip_upstream_cost(data)
            if usage is None:
                await self.finish(self.hold, "no_usage")
            else:
                await self.finish(self.cost(usage), "ok", usage)
            return JSONResponse(data)
        finally:
            if not self.settled:  # 例外或取消：保留預扣待核
                await self.finish(self.hold, "error")

    async def run_stream(self) -> Response:
        try:
            resp = await self._open()
            if resp.status_code >= 400:
                await self._fail_from_error_response(resp)
            if "application/json" in resp.headers.get("content-type", "").lower():
                # 有些上游在串流還沒開始時就回傳單個 JSON 錯誤，不能當作 SSE 原樣轉送。
                try:
                    data = json.loads(await resp.aread())
                except ValueError:
                    data = None
                finally:
                    await resp.aclose()
                status = "upstream_error_body" if isinstance(data, dict) and is_error_payload(data) else "bad_upstream_response"
                if isinstance(data, dict):
                    self.upstream_reported = strip_upstream_cost(data)
                await self.finish(self.hold, status, upstream_status=resp.status_code)
                raise OpenAIError(502, "上游未提供串流，預扣待核對", status, "api_error")
        except BaseException:
            if not self.settled:
                await self.finish(self.hold, "error")
            raise

        progress = StreamProgress()
        return SettlingStreamingResponse(
            self._relay_lines(resp, progress),
            on_close=partial(self._close_stream, resp, progress),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    async def run_binary(self, usage: Usage) -> Response:
        """回應不是 JSON（例如語音檔）、費用在送出前就算好的請求：成功就收預扣的金額。"""
        try:
            resp = await self._open()
            if resp.status_code >= 400:
                await self._fail_from_error_response(resp)
            try:
                content = await resp.aread()
            except httpx.HTTPError as exc:
                await self.finish(self.hold, "upstream_broken")
                raise OpenAIError(502, "上游連線中途中斷", "upstream_broken", "api_error") from exc
            finally:
                await resp.aclose()
            # 上游可能用 HTTP 200 回傳夾帶 key 的錯誤 JSON，檢查是否為錯誤物件並遮蔽金鑰
            if content.lstrip().startswith(b"{"):
                try:
                    maybe_json = json.loads(content)
                except ValueError:
                    maybe_json = None
                if isinstance(maybe_json, dict) and is_error_payload(maybe_json):
                    await self.finish(self.hold, "upstream_error_body", upstream_status=resp.status_code)
                    raise OpenAIError(502, "上游回傳錯誤，預扣待核對（詳細內容[已遮蔽]）", "upstream_error_body", "api_error")
            if self.upstream_key:
                content = content.replace(self.upstream_key.encode(), "[已遮蔽]".encode())
            await self.finish(self.hold, "ok", usage)
            return Response(content, media_type=resp.headers.get("content-type", "application/octet-stream"))
        finally:
            if not self.settled:
                await self.finish(self.hold, "error")

    async def _relay_lines(self, resp: httpx.Response, progress: StreamProgress):
        tracker = self.api.stream_usage()
        async for line in resp.aiter_lines():
            if line.startswith("event:") and line[6:].strip() in ("error", "response.failed"):
                progress.has_error = True
            elif line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        event_obj = json.loads(payload)
                    except ValueError:
                        event_obj = None
                    if isinstance(event_obj, dict) and is_error_payload(event_obj):
                        progress.has_error = True
            tracker.feed(line)
            if tracker.usage is not None:
                progress.usage = tracker.usage
            line, removed = strip_upstream_cost_from_sse(line)
            self.upstream_reported.update(removed)
            if progress.has_error and line.startswith("data:"):
                yield 'data: {"type":"error","error":{"message":"上游錯誤，預扣待核對[已遮蔽]"}}\n\n'
                return
            if self.upstream_key and self.upstream_key in line:  # 串流裡的錯誤事件若夾帶站方 key，也不能轉出去
                line = line.replace(self.upstream_key, "[已遮蔽]")
            yield line + "\n"
        progress.completed = True

    async def _close_stream(self, resp: httpx.Response, progress: StreamProgress) -> None:
        try:
            await resp.aclose()
        finally:
            if progress.has_error:
                # 串流期間出現錯誤事件（含 response.failed）：不可標記為成功，保留預扣待人工複核
                await self.finish(self.hold, "upstream_error_body", progress.usage, upstream_status=resp.status_code)
            elif progress.usage is not None:
                status = "ok" if progress.completed else "interrupted"
                await self.finish(self.cost(progress.usage), status, progress.usage)
            else:
                # 沒拿到用量（使用者中途斷線、上游沒給）→ 保留預扣待核
                await self.finish(self.hold, "no_usage" if progress.completed else "interrupted")


@router.post("/chat/completions")
async def chat_completions(request: Request, auth: KeyAuth = Depends(api_key_auth)):
    state = request.app.state
    raw = await read_body_limited(request, state.settings.max_image_body_bytes)
    body = parse_json_object(raw)
    model, upstream = load_route(state.settings, body.get("model"))
    upstream_body, output_cap, stream, images = prepare_upstream_body(body, model)
    content = encode_upstream_body(upstream_body)
    has_tools = bool(upstream_body.get("tools"))
    # 用「實際要送給上游的內容」估算，上游計算 token 的對象就是它（夾帶的圖片另外按張算）
    size = text_bytes(content, images, state.settings)
    hold = estimate_hold(size, images.count, model.image_tokens, output_cap,
                         model.input_price_micro, model.output_price_micro, has_tools=has_tools)
    budget_reserve = estimate_daily_budget_reserve(
        state.settings, model, hold, body_bytes=size, images=images.count,
        output_cap=output_cap, has_tools=has_tools,
    )
    job = await start_job(state, auth, model, upstream, content, hold, stream, budget_reserve=budget_reserve)
    return await (job.run_stream() if stream else job.run_once())


async def start_job(state, auth: KeyAuth, model: ModelConfig, upstream: UpstreamConfig, content: bytes, hold: int,
                    stream: bool, api: ApiFormat = CHAT_API, cost: Callable[[Usage], int] | None = None,
                    *, budget_reserve: int | None = None) -> RelayJob:
    """佔用同時請求數的名額並預扣。之後由 RelayJob 負責結算與歸還名額。"""
    if state.bound_chain != (state.settings.chain_name, state.settings.resolved_chain_id()):
        raise OpenAIError(503, "帳本環境不符，暫停服務", "environment_mismatch", "server_error")
    if state.settings.daily_upstream_limit_micro is not None and budget_reserve is None:
        raise OpenAIError(
            503, "站方啟用了每日花費上限，但未提供進價保留估算，暫停服務", "upstream_cost_not_configured", "server_error"
        )
    # 預扣和結算用同一個折扣：送出後才改設定或停用邀請碼，不影響這一筆
    discount_bp = state.settings.referral_discount_bp if auth.referred else 0
    hold = apply_discount(hold, discount_bp)
    free_allowed = True
    if model.free_upstream:
        async with state.sessionmaker() as session:
            free_allowed = not await awaiting_review(session, model.free_upstream, model.name)
    limiter = state.limiter
    if not limiter.try_acquire(auth.user_id):
        raise OpenAIError(
            429, f"同時進行中的請求太多（上限 {limiter.limit}）", "too_many_concurrent_requests", "rate_limit_error"
        )
    try:
        usage_id = await place_hold(
            state.sessionmaker, user_id=auth.user_id, api_key_id=auth.api_key_id,
            model=model.name, stream=stream, hold=hold, upstream=upstream.name,
            daily_limit=state.settings.daily_upstream_limit_micro, budget_reserve=budget_reserve,
            # 跟折扣看同一個時間點的資格：沒打折的這一筆，推薦人也不拿回饋
            referral_rate_bp=state.settings.referral_rate_bp if auth.referred else 0,
            referral_monthly_cap_micro=state.settings.referral_monthly_cap_micro,
        )
    except HoldRejected as exc:
        limiter.release(auth.user_id)
        if exc.reason == "over_hold":
            raise OpenAIError(503, "此模型計費異常，暫停服務待站長對帳", "model_under_review", "server_error") from None
        if exc.reason == "key_revoked":
            raise OpenAIError(401, "API key 無效或已停用", "invalid_api_key", "authentication_error") from None
        if exc.reason == "daily_limit":
            log.warning("今天的上游花費已到上限 daily_upstream_limit_usd，暫停接新請求（user %s, model %s）",
                        auth.user_id, model.name)
            raise OpenAIError(503, "站方今天的用量已達上限，暫停服務，請稍後再試或聯絡站長",
                              "daily_limit_reached", "server_error") from None
        raise OpenAIError(
            402, f"餘額不足：這個請求最多可能花 {format_usd(hold)} 美元", "insufficient_balance", "insufficient_quota"
        ) from None
    except BaseException:
        limiter.release(auth.user_id)
        raise

    return RelayJob(state, auth, model, upstream, content, hold, usage_id, api, cost, budget_reserve=budget_reserve,
                    discount_bp=discount_bp, free_allowed=free_allowed)
