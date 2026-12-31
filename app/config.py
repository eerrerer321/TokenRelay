"""設定：全部集中在專案根目錄的 config.ini（範本是 config.example.ini）。

格式是 INI：[區段] 底下寫「名稱 = 值」，# 開頭的整行是註解。值留空 = 用預設值。
名稱或區段打錯字會在啟動時直接報錯，不會被默默忽略（例如把 receive_address 打成 recieve_address）。
上游與模型只存在這個檔案裡，不進資料庫：改完要重啟伺服器才生效。
"""

import configparser
import json
import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator

from app.billing import usd_to_micro

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CONFIG_PATH = Path("config.ini")
# 邀請碼太短，拿到網址的人可以換 IP 慢慢猜（登入／註冊失敗次數是按 IP 計數）
MIN_INVITE_CODE_LENGTH = 12
# 已知區塊鏈名稱對應的 EIP-155 chain_id（測試套件使用 bsc-test = 97）
KNOWN_CHAIN_IDS: dict[str, int] = {
    "bsc-testnet": 97,
    "bsc": 56,
    "bsc-test": 97,
}


class ConfigError(Exception):
    """設定檔有問題。訊息會指出是哪個區段的哪個名稱。"""


class TokenConfig(BaseModel):
    """[token:USDT] 這類區段：收哪個代幣。"""

    model_config = ConfigDict(frozen=True)

    symbol: str
    contract: str  # 合約地址，存成小寫
    decimals: int = Field(default=18, ge=0, le=36)  # BSC 上的 USDT/USDC 是 18

    @field_validator("contract")
    @classmethod
    def _check_contract(cls, value: str) -> str:
        if not ADDRESS_RE.match(value):
            raise ValueError("合約地址格式錯誤（應該是 0x 開頭、後面接 40 個 0-9 或 a-f）")
        return value.lower()


HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")  # HTTP 標頭名稱允許的字元
HEADER_VALUE_RE = re.compile(r"^[\x20-\x7e]*$")  # 只收可見的 ASCII：中文或換行要等到送出時才失敗，那時已經預扣了
# 站方自己會設定的標頭：驗證、內容格式、連線控制。讓設定檔蓋掉的話，上游 key 可能送錯地方或請求格式壞掉
RESERVED_HEADERS = frozenset({"authorization", "x-api-key", "anthropic-version", "content-type", "content-length",
                              "host", "transfer-encoding", "connection"})


class UpstreamConfig(BaseModel):
    """[upstream:名稱] 區段：一個 OpenAI 相容的上游。"""

    name: str
    base_url: str  # 例：https://api.deepseek.com/v1
    api_key: str = ""  # 不需要 key 的本機上游可以留空
    # 同一個上游的其他訂閱帳號：設定檔裡的 api_key_2、api_key_3…（名稱 → key），跟 api_key 組成共用池
    extra_keys: dict[str, str] = Field(default={}, repr=False)
    responses: bool = False  # 上游有 OpenAI 的 /responses（Codex CLI 用）才開
    # 上游的 Anthropic 格式入口（Claude Code 用的 /v1/messages），例如 https://api.deepseek.com/anthropic；留空 = 不支援
    anthropic_base_url: str = ""
    # Anthropic 入口怎麼帶 key：x-api-key（Anthropic 官方）或 bearer（Authorization: Bearer，例如 opencode Go）
    anthropic_auth: Literal["x-api-key", "bearer"] = "x-api-key"
    # 每個請求固定附加的標頭，設定檔裡寫成一行 JSON，例如 {"User-Agent": "my-relay/1.0"}
    headers: dict[str, str] = {}
    # 上游要「對話 ID」時填標頭名稱（例如 opencode Go 的 x-opencode-session）；留空 = 不送
    session_header: str = ""

    @property
    def keys(self) -> list[str]:
        """共用池裡的所有 key，照設定檔編號排序。至少有一個（不需要 key 的上游是空字串）。"""
        return [key for key in (self.api_key, *self.extra_keys.values()) if key] or [""]

    def key_label(self, key: str) -> str:
        """給紀錄檔用的名稱（例如 api_key_2），不能把 key 本身寫進紀錄。"""
        return next((name for name, value in self.extra_keys.items() if value == key), "api_key")

    @model_validator(mode="after")
    def _check_key_pool(self) -> "UpstreamConfig":
        seen: dict[str, str] = {}
        for name, key in {"api_key": self.api_key, **self.extra_keys}.items():
            # 訊息只寫名稱，不能把 key 印出來
            if not HEADER_VALUE_RE.match(key) or " " in key:
                raise ValueError(f"{name}：key 不能有空白或中文（註解請另外寫一行）")
            if key and key in seen:
                raise ValueError(f"{name} 跟 {seen[key]} 是同一把 key")
            seen[key] = name
        return self

    @field_validator("headers", mode="before")
    @classmethod
    def _parse_headers(cls, value):
        if not isinstance(value, str):
            return value
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError('要寫成一行 JSON，例如 {"User-Agent": "my-relay/1.0"}') from None
        if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
            raise ValueError('要寫成一行 JSON，名稱和值都是字串，例如 {"User-Agent": "my-relay/1.0"}')
        return value

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        for name, header_value in value.items():
            if not HEADER_NAME_RE.match(name):
                raise ValueError(f"標頭名稱格式錯誤：{name!r}")
            if name.lower() in RESERVED_HEADERS:
                raise ValueError(f"{name} 由站方自己設定，不能在這裡改")
            if not HEADER_VALUE_RE.match(header_value):
                raise ValueError(f"標頭 {name} 的值只能是英數字和一般符號（不能有中文或換行）")
        return value

    @field_validator("session_header")
    @classmethod
    def _check_session_header(cls, value: str) -> str:
        if value and not HEADER_NAME_RE.match(value):
            raise ValueError(f"標頭名稱格式錯誤：{value!r}")
        if value.lower() in RESERVED_HEADERS:
            raise ValueError(f"{value} 由站方自己設定，不能當對話 ID 的標頭")
        return value

    @model_validator(mode="after")
    def _check_session_not_in_headers(self) -> "UpstreamConfig":
        if self.session_header and self.session_header.lower() in {name.lower() for name in self.headers}:
            raise ValueError(f"headers 裡不能再寫 {self.session_header}（它是 session_header，每個請求會自動產生）")
        return self

    @field_validator("base_url", "anthropic_base_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if value == "":
            return value  # anthropic_base_url 可以留空；base_url 留空會被「必填」擋下
        if not value.startswith(("http://", "https://")):
            raise ValueError("必須以 http:// 或 https:// 開頭")
        try:
            # 例如 port 寫成文字：要在啟動時擋下。等到有人呼叫才失敗的話，預扣已經扣下去了
            httpx.URL(value)
        except httpx.InvalidURL as exc:
            raise ValueError(f"網址格式錯誤：{exc}") from None
        return value


class ModelConfig(BaseModel):
    """[model:名稱] 區段：對外開放的模型與售價。沒列在設定檔裡的模型一律拒絕。"""

    name: str  # 使用者在工具裡選的模型名稱
    upstream: str  # 對應哪個 [upstream:名稱]
    upstream_model: str  # 上游實際的模型名稱
    # chat：對話（chat/completions、responses、messages）；embedding：文字轉向量；image：產生圖片；speech：文字轉語音
    kind: Literal["chat", "embedding", "image", "speech"] = "chat"
    # 每 1M 輸入 token 幾 micro-USD（speech 是每 1M 個字元）。chat、embedding、speech 必填
    input_price_micro: int | None = Field(default=None, ge=0)
    output_price_micro: int | None = Field(default=None, ge=0)  # 每 1M 輸出 token 幾 micro-USD。chat 必填
    image_price_micro: int | None = Field(default=None, ge=0)  # 每張圖幾 micro-USD。image 必填
    # 上游回報「快取命中」的輸入 token 改用這個價格；None = 不打折，照輸入價收
    cached_input_price_micro: int | None = Field(default=None, ge=0)
    # 上游進價：計算每日預算、利潤及按倍數訂價用。
    cost_image_price_micro: int | None = Field(default=None, ge=0)
    cost_input_price_micro: int | None = Field(default=None, ge=0)
    cost_output_price_micro: int | None = Field(default=None, ge=0)
    cost_cached_input_price_micro: int | None = Field(default=None, ge=0)
    enabled: bool = True  # false = 暫時下架：使用者看不到、也呼叫不到
    max_output_tokens: int = Field(default=4096, gt=0)  # 必須是正數：負數會讓預扣變成「先送額度」
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    # 一張圖片在這個模型「最多」算幾個輸入 token；0 = 不接受圖片。各家算法差很多，要查上游文件填
    image_tokens: int = Field(default=0, ge=0)
    # false = 純聊天：上游不支援工具呼叫（例如本機 OpenCode 轉接層）。帶 tools 的請求在扣款前就擋下，
    # 客戶端模型清單也會標示，工具設定頁（Codex、Claude Code）不列出
    tools: bool = True
    # 免費優先：先送這個免費上游，不行（額度用完、出錯、不支援這種格式）才走上面的 upstream。留空 = 不用
    free_upstream: str = ""
    free_upstream_model: str = ""
    free_max_output_tokens: int | None = Field(default=None, gt=0)  # 免費模型的輸出上限比較小時填，超過就壓到這個數

    @field_validator("cached_input_price_micro")
    @classmethod
    def _check_cached_price(cls, value: int | None, info: ValidationInfo) -> int | None:
        # 預扣按一般輸入價估「最壞情況」；快取價比較貴的話，預扣就不再是上限
        input_price = info.data.get("input_price_micro")
        if value is not None and input_price is not None and value > input_price:
            raise ValueError("不可高於 input_price")
        return value

    @model_validator(mode="after")
    def _check_free_route(self) -> "ModelConfig":
        if bool(self.free_upstream) != bool(self.free_upstream_model):
            raise ValueError("free_upstream 和 free_upstream_model 要一起填")
        if self.free_max_output_tokens and not self.free_upstream:
            raise ValueError("free_max_output_tokens：要先填 free_upstream")
        if self.free_upstream and self.kind != "chat":
            raise ValueError("free_upstream：只支援對話模型（kind = chat）")
        return self

    @model_validator(mode="after")
    def _check_required_prices(self) -> "ModelConfig":
        required = {"chat": ("input_price", "output_price"), "embedding": ("input_price",),
                    "speech": ("input_price",), "image": ("image_price",)}[self.kind]
        for key in required:
            if getattr(self, f"{key}_micro") is None:
                # 少填價格就等於免費：一定要擋下來
                raise ValueError(f"{key}：必填" + ("" if self.kind == "chat" else f"（kind = {self.kind}）"))
        return self


class Settings(BaseModel):
    database_url: str = "sqlite+aiosqlite:///./dev.db"
    invite_code: str = ""  # 註冊用邀請碼；留空 = 關閉註冊
    public_url: str = ""  # 網站對外的網址，例如 https://relay.example.com（後台產生重設密碼連結用）
    session_ttl_hours: int = 24 * 7
    max_body_bytes: int = 1_000_000  # 單一請求內容上限，也間接限制了預扣金額
    # 對話請求可以夾帶圖片，整包放寬到這個大小；圖片以外的內容仍受 max_body_bytes 限制
    max_image_body_bytes: int = 20_000_000
    max_concurrent_per_user: int = 4
    max_keys_per_user: int = 20
    upstream_timeout_seconds: float = 300
    # 同一個 email 或 IP，在 login_lock_minutes 分鐘內登入（或註冊）失敗幾次就暫停嘗試
    login_max_failures: int = Field(default=5, gt=0)
    login_lock_minutes: int = Field(default=15, gt=0)
    # 每天（台灣時間 00:00 起算）上游總花費上限，超過就暫停接新請求；None = 不限制
    daily_upstream_limit_micro: int | None = None

    # ---- 邀請回饋：比例都用 basis point 存（100 = 1%），0 = 停用 ----
    # 推薦人拿朋友「實際扣款」的多少
    referral_rate_bp: int = Field(default=300, ge=0, le=10_000)
    # 用邀請碼（朋友或站長的）加入的帳號，每筆消費直接少收多少（200 = 98 折）
    referral_discount_bp: int = Field(default=200, ge=0, le=5_000)
    # 每位邀請人「台灣時間每個月」最多拿多少；None = 不設上限
    referral_monthly_cap_micro: int | None = Field(default=20_000_000, gt=0, le=2**63 - 1)

    # ---- 寄信（忘記密碼）；smtp_host 留空 = 不寄信，忘記密碼只能找站長 ----
    smtp_host: str = ""
    smtp_port: int = Field(default=465, gt=0, le=65535)
    smtp_security: Literal["ssl", "starttls"] = "ssl"  # ssl：465 埠一連線就加密；starttls：587 埠連上後才加密
    smtp_username: str = ""
    smtp_password: str = ""  # 寄信服務的密碼或應用程式密碼（機敏，不要外流）
    smtp_from: str = ""  # 寄件人地址

    # ---- 正式啟動（python -m app.serve）----
    server_host: str = "0.0.0.0"  # 對外 HTTPS 綁在哪個網路介面；0.0.0.0 = 所有
    server_https_port: int = Field(default=443, ge=0, le=65535)  # 0 = 不開對外入口
    server_ssl_certfile: str = ""  # win-acme 產生的 xxx-chain.pem（憑證 + 中繼憑證）
    server_ssl_keyfile: str = ""  # win-acme 產生的 xxx-key.pem（私鑰，不要外流）
    server_local_port: int = Field(default=8000, gt=0, le=65535)  # 本機後台入口，只綁 127.0.0.1

    # ---- 鏈上儲值（方案 B：單一收款地址 + 金額尾數）----
    chain_name: str = "bsc-testnet"
    chain_id: int | None = Field(default=None, gt=0)
    chain_rpc_url: str = ""
    chain_confirmations: int = 15
    chain_poll_seconds: float = 10
    chain_max_block_range: int = 500
    chain_start_block: int | None = None  # 第一次啟動從哪個區塊開始掃；留空 = 從當下開始
    chain_max_head_age_seconds: float = Field(default=120.0, gt=0)  # 最新區塊時間戳最多落後幾秒
    chain_head_stall_seconds: float = Field(default=120.0, gt=0)  # 鏈高最多幾秒沒推進視為停滯
    chain_max_scan_age_seconds: float | None = Field(default=None, gt=0)  # 上次成功掃鏈最多幾秒前
    chain_max_block_lag: int | None = Field(default=None, gt=0)  # 掃鏈最多落後已確認高度幾塊仍可開單
    receive_address: str = ""  # 你自己錢包的收款地址（只需要地址，不需要私鑰）
    tokens: dict[str, TokenConfig] = {}
    deposit_ttl_minutes: int = 30
    deposit_grace_minutes: int = 30  # 訂單過期後再多等多久才真的作廢（給晚到的轉帳）
    deposit_min_usd: int = 1
    deposit_max_usd: int = 1000
    max_pending_deposits: int = 3

    # ---- 台幣銀行轉帳儲值（人工確認）。四個欄位都填才啟用 ----
    bank_name: str = ""  # 例：○○銀行（代碼 000）
    bank_account_number: str = ""
    bank_account_name: str = ""
    bank_twd_per_usd: Decimal | None = Field(default=None, gt=0, max_digits=8)  # 1 美元額度賣幾元
    bank_min_twd: int = Field(default=100, gt=0)
    bank_max_twd: int = Field(default=3000, gt=0)
    bank_max_pending: int = Field(default=3, gt=0)

    # ---- Telegram 通知與審核；token 和 admin_id 都填才啟用 ----
    telegram_bot_token: str = ""
    telegram_admin_id: int | None = None
    telegram_approve_max_twd: int = Field(default=1000, ge=0)  # 超過這金額只能在本機後台確認

    # ---- 上游與模型 ----
    upstreams: dict[str, UpstreamConfig] = {}
    models: dict[str, ModelConfig] = {}

    @model_validator(mode="after")
    def _check_bank(self) -> "Settings":
        fields = (self.bank_name, self.bank_account_number, self.bank_account_name, self.bank_twd_per_usd)
        if any(fields) and not all(fields):
            raise ValueError("[bank] name、account_number、account_name、twd_per_usd 要全部填（或全部留空）")
        if self.bank_min_twd > self.bank_max_twd:
            raise ValueError("[bank] min_twd 不能大於 max_twd")
        return self

    @property
    def bank_enabled(self) -> bool:
        return bool(self.bank_account_number and self.bank_twd_per_usd)

    @field_validator("daily_upstream_limit_micro", mode="before")
    @classmethod
    def _parse_daily_limit(cls, value):
        if isinstance(value, str):
            value = usd_to_micro(value)
        if value is not None and value <= 0:
            raise ValueError("必須大於 0（不想限制就留空）")
        return value

    @field_validator("referral_rate_bp", "referral_discount_bp", mode="before")
    @classmethod
    def _parse_referral_rate(cls, value, info):
        if isinstance(value, str):
            text = value.strip().removesuffix("%").strip()
            if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", text):
                raise ValueError("請填入 0 到 100 的百分比，最多 2 位小數")
            percent = Decimal(text)
            if percent > 100:
                raise ValueError("必須介於 0 到 100（單位是百分比）")
            if info.field_name == "referral_discount_bp" and percent > 50:
                raise ValueError("折扣必須介於 0 到 50（單位是百分比，2 = 打 98 折）")
            return int(percent * 100)
        return value

    @field_validator("referral_monthly_cap_micro", mode="before")
    @classmethod
    def _parse_referral_cap(cls, value):
        if isinstance(value, str):
            if not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,6})?", value):
                raise ValueError("請填入正數美元金額，最多 6 位小數")
            value = usd_to_micro(value)
        if value is not None and value <= 0:
            raise ValueError("必須大於 0（不想發回饋請把 rate_percent 設成 0）")
        return value

    @field_validator("invite_code")
    @classmethod
    def _check_invite_code(cls, value: str) -> str:
        value = value.strip()
        if len(value) > 128:
            raise ValueError("不可超過 128 個字元")
        # 留空 = 關閉註冊，可以；但設了就要夠長——失敗次數只按 IP 計數，換 IP 就能繼續猜
        if value and len(value) < MIN_INVITE_CODE_LENGTH:
            raise ValueError(f"至少 {MIN_INVITE_CODE_LENGTH} 個字元（留空 = 關閉註冊）："
                             "太短會被人換 IP 慢慢猜出來，建議用密碼管理器產生")
        return value

    @field_validator("smtp_host", "smtp_username", "smtp_password", "smtp_from")
    @classmethod
    def _no_line_breaks(cls, value: str) -> str:
        if "\r" in value or "\n" in value:
            raise ValueError("不可包含換行")
        return value

    @model_validator(mode="after")
    def _check_mail(self) -> "Settings":
        if not self.smtp_host:
            return self
        if not EMAIL_RE.match(self.smtp_from):
            raise ValueError("[smtp] from_address：開了寄信（host 有填）就要填寄件人地址")
        if not self.public_url.startswith(("https://", "http://")):
            raise ValueError("[site] public_url：開了寄信就要填網站網址（信裡的重設連結會用到），例如 https://relay.example.com")
        return self

    @model_validator(mode="after")
    def _check_model_upstreams(self) -> "Settings":
        for model in self.models.values():
            if model.upstream not in self.upstreams:
                raise ValueError(f"模型 {model.name} 指定的上游 {model.upstream} 不存在"
                                 f"（要有一個 [upstream:{model.upstream}] 區段）")
            if model.free_upstream and model.free_upstream not in self.upstreams:
                raise ValueError(f"模型 {model.name} 指定的免費上游 {model.free_upstream} 不存在"
                                 f"（要有一個 [upstream:{model.free_upstream}] 區段）")
        return self

    @model_validator(mode="after")
    def _check_chain(self) -> "Settings":
        known_id = KNOWN_CHAIN_IDS.get(self.chain_name)
        if self.chain_id is not None and known_id is not None and self.chain_id != known_id:
            raise ValueError(
                f"[chain] chain_id：已知鏈 {self.chain_name} 的 chain_id 應為 {known_id}，不可設為 {self.chain_id}"
            )
        if self.chain_enabled and self.resolved_chain_id() is None:
            raise ValueError("[chain] chain_id：使用自訂鏈時必須填寫 chain_id")
        return self

    def resolved_chain_id(self) -> int | None:
        """回傳預期的數字 chain_id（顯式設定優先，否則查已知鏈名稱）。"""
        if self.chain_id is not None:
            return self.chain_id
        return KNOWN_CHAIN_IDS.get(self.chain_name)

    def effective_max_scan_age_seconds(self) -> float:
        if self.chain_max_scan_age_seconds is not None:
            return self.chain_max_scan_age_seconds
        return max(self.chain_poll_seconds * 6, 60.0)

    def effective_max_block_lag(self) -> int:
        if self.chain_max_block_lag is not None:
            return self.chain_max_block_lag
        return self.chain_max_block_range

    @property
    def mail_enabled(self) -> bool:
        return bool(self.smtp_host)

    @property
    def chain_enabled(self) -> bool:
        return bool(self.chain_rpc_url and self.receive_address and self.tokens)

    def token_configs(self) -> dict[str, TokenConfig]:
        return self.tokens

    def open_models(self) -> dict[str, ModelConfig]:
        """開放給使用者的模型（enabled = true）。"""
        return {name: m for name, m in self.models.items() if m.enabled}


# ---------------------------------------------------------------- 讀取 config.ini

# [區段] 裡的名稱 → Settings 的欄位
_SECTION_FIELDS = {
    "site": {
        "database_url": "database_url",
        "invite_code": "invite_code",
        "public_url": "public_url",
        "session_ttl_hours": "session_ttl_hours",
        "max_body_bytes": "max_body_bytes",
        "max_image_body_bytes": "max_image_body_bytes",
        "max_concurrent_per_user": "max_concurrent_per_user",
        "max_keys_per_user": "max_keys_per_user",
        "upstream_timeout_seconds": "upstream_timeout_seconds",
        "login_max_failures": "login_max_failures",
        "login_lock_minutes": "login_lock_minutes",
        "daily_upstream_limit_usd": "daily_upstream_limit_micro",
    },
    "referral": {
        "rate_percent": "referral_rate_bp",
        "discount_percent": "referral_discount_bp",
        "monthly_cap_usd": "referral_monthly_cap_micro",
    },
    "smtp": {
        "host": "smtp_host",
        "port": "smtp_port",
        "security": "smtp_security",
        "username": "smtp_username",
        "password": "smtp_password",
        "from_address": "smtp_from",
    },
    "server": {
        "host": "server_host",
        "https_port": "server_https_port",
        "ssl_certfile": "server_ssl_certfile",
        "ssl_keyfile": "server_ssl_keyfile",
        "local_port": "server_local_port",
    },
    "chain": {
        "name": "chain_name",
        "chain_id": "chain_id",
        "rpc_url": "chain_rpc_url",
        "receive_address": "receive_address",
        "confirmations": "chain_confirmations",
        "poll_seconds": "chain_poll_seconds",
        "max_block_range": "chain_max_block_range",
        "start_block": "chain_start_block",
        "max_head_age_seconds": "chain_max_head_age_seconds",
        "head_stall_seconds": "chain_head_stall_seconds",
        "max_scan_age_seconds": "chain_max_scan_age_seconds",
        "max_block_lag": "chain_max_block_lag",
    },
    "deposit": {
        "ttl_minutes": "deposit_ttl_minutes",
        "grace_minutes": "deposit_grace_minutes",
        "min_usd": "deposit_min_usd",
        "max_usd": "deposit_max_usd",
        "max_pending": "max_pending_deposits",
    },
    "bank": {
        "name": "bank_name",
        "account_number": "bank_account_number",
        "account_name": "bank_account_name",
        "twd_per_usd": "bank_twd_per_usd",
        "min_twd": "bank_min_twd",
        "max_twd": "bank_max_twd",
        "max_pending": "bank_max_pending",
    },
    "telegram": {
        "bot_token": "telegram_bot_token",
        "admin_id": "telegram_admin_id",
        "approve_max_twd": "telegram_approve_max_twd",
    },
}
_FIELD_TO_KEY = {field: (section, key) for section, keys in _SECTION_FIELDS.items() for key, field in keys.items()}
_TOKEN_KEYS = {"contract", "decimals"}
_UPSTREAM_KEYS = {"base_url", "api_key", "responses", "anthropic_base_url", "anthropic_auth", "headers",
                  "session_header"}
_EXTRA_KEY_RE = re.compile(r"^api_key_([2-9]|[1-9][0-9])$")  # 共用池：api_key_2 到 api_key_99
_PRICE_KEYS = ("input_price", "output_price", "cached_input_price", "image_price",
               "cost_input_price", "cost_output_price", "cost_cached_input_price", "cost_image_price")
_MODEL_KEYS = {"upstream", "upstream_model", *_PRICE_KEYS, "max_output_tokens", "max_tokens_field", "image_tokens",
               "enabled", "kind", "tools", "free_upstream", "free_upstream_model", "free_max_output_tokens"}
_MODEL_KEY_NAMES = {f"{key}_micro": key for key in _PRICE_KEYS}


def _error_text(error: dict) -> str:
    """把 pydantic 的英文錯誤換成中文。"""
    kind, ctx = error["type"], error.get("ctx", {})
    if kind == "missing":
        return "必填"
    if kind == "value_error":
        return str(ctx.get("error", error["msg"]))
    if kind in ("int_parsing", "int_from_float"):
        return "必須是整數"
    if kind == "float_parsing":
        return "必須是數字"
    if kind == "greater_than":
        return f"必須大於 {ctx['gt']}"
    if kind == "greater_than_equal":
        return f"不可小於 {ctx['ge']}"
    if kind == "less_than_equal":
        return f"不可大於 {ctx['le']}"
    if kind == "bool_parsing":
        return "只能是 true 或 false"
    if kind == "literal_error":
        return f"只能是 {ctx['expected']}"
    return error["msg"]


def _read_section(parser: configparser.ConfigParser, section: str, allowed, source: str) -> dict[str, str]:
    values = {}
    for key, value in parser[section].items():
        if key not in allowed:
            raise ConfigError(f"{source} [{section}] 不認得的名稱：{key}（是不是打錯字？）")
        value = value.strip()
        if value:  # 留空 = 用預設值
            values[key] = value
    return values


def _build(cls, section: str, source: str, key_names: dict | None = None, **values):
    try:
        return cls(**values)
    except ValidationError as exc:
        error = exc.errors()[0]
        field = str(error["loc"][0]) if error["loc"] else ""
        key = (key_names or {}).get(field, field)
        where = f"{key}：" if key else ""  # 整體檢查（例如必填價格）的錯誤訊息自己會帶名稱
        raise ConfigError(f"{source} [{section}] {where}{_error_text(error)}") from None


def parse_config(parser: configparser.ConfigParser, source: str = "config.ini") -> Settings:
    if parser.defaults():
        raise ConfigError(f"{source} 不支援 [DEFAULT] 區段")
    fields: dict = {}
    tokens: dict[str, TokenConfig] = {}
    upstreams: dict[str, UpstreamConfig] = {}
    models: dict[str, ModelConfig] = {}

    for section in parser.sections():
        kind, colon, name = (part.strip() for part in section.partition(":"))
        if not colon and kind in _SECTION_FIELDS:
            for key, value in _read_section(parser, section, _SECTION_FIELDS[kind], source).items():
                fields[_SECTION_FIELDS[kind][key]] = value
        elif colon and name and kind == "token":
            values = _read_section(parser, section, _TOKEN_KEYS, source)
            tokens[name.upper()] = _build(TokenConfig, section, source, symbol=name.upper(), **values)
        elif colon and name and kind == "upstream":
            pool = sorted((key for key in parser[section] if _EXTRA_KEY_RE.match(key)),
                          key=lambda key: int(key.rpartition("_")[2]))
            values = _read_section(parser, section, _UPSTREAM_KEYS | set(pool), source)
            extra_keys = {key: values.pop(key) for key in pool if key in values}
            upstreams[name] = _build(UpstreamConfig, section, source, name=name, extra_keys=extra_keys, **values)
        elif colon and name and kind == "model":
            values = _read_section(parser, section, _MODEL_KEYS, source)
            for key in _PRICE_KEYS:
                if key in values:
                    try:
                        values[f"{key}_micro"] = usd_to_micro(values.pop(key))
                    except ValueError as exc:
                        raise ConfigError(f"{source} [{section}] {key}：{exc}") from None
            values.setdefault("upstream_model", name)
            models[name] = _build(ModelConfig, section, source, _MODEL_KEY_NAMES, name=name, **values)
        else:
            raise ConfigError(f"{source} 不認得的區段：[{section}]")

    try:
        return Settings(**fields, tokens=tokens, upstreams=upstreams, models=models)
    except ValidationError as exc:
        error = exc.errors()[0]
        field = str(error["loc"][0]) if error["loc"] else ""
        if field in _FIELD_TO_KEY:
            section, key = _FIELD_TO_KEY[field]
            raise ConfigError(f"{source} [{section}] {key}：{_error_text(error)}") from None
        raise ConfigError(f"{source}：{_error_text(error)}") from None


def load_settings(path: Path = CONFIG_PATH) -> Settings:
    if not path.exists():
        raise ConfigError(f"找不到設定檔 {path}：請把 config.example.ini 複製成 config.ini 再填值")
    try:
        text = path.read_text(encoding="utf-8-sig")  # utf-8-sig：Windows 記事本存檔時加的 BOM 也能讀
    except UnicodeDecodeError:
        raise ConfigError(f"{path} 不是 UTF-8 編碼：請用 UTF-8 重新存檔") from None
    parser = configparser.ConfigParser(interpolation=None)  # 不把 % 當特殊符號：上游 key 裡可能有 %
    try:
        parser.read_string(text, source=str(path))
    except configparser.Error as exc:
        raise ConfigError(f"{path} 格式錯誤：{exc}") from None
    return parse_config(parser, str(path))


@lru_cache
def get_settings() -> Settings:
    return load_settings()
