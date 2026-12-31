"""程式進入點。啟動：uvicorn app.main:create_app --factory --port 8000（設定讀自 config.ini）"""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.datastructures import MutableHeaders

from app import accounts, admin, apis, bank_topups, deposits, exchange_rate, model_efforts, relay
from app.billing import ConcurrencyLimiter, settle_abandoned_holds
from app.chain import ChainWatcher
from app.config import CONFIG_PATH, Settings, load_settings
from app.db import create_tables, make_engine, make_sessionmaker
from app.exchange_rate import ExchangeRate
from app.model_efforts import ModelEfforts
from app.instance_lock import instance_lock
from app.mailer import smtp_send
from app.security import WEB_SECURITY_HEADERS, LoginGuard
from app.settlement import database_key, recovery_dir
from app.telegram_bot import TelegramApi, TopUpBot
from app.upstream_keys import UpstreamKeyPool


def _omit_access_query(record: logging.LogRecord) -> bool:
    """保留存取紀錄，但不寫入對帳查詢的信箱等參數。"""
    # Uvicorn 的 HTTP 存取紀錄依序傳入來源、方法、路徑含查詢、HTTP 版本、狀態碼。
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str) and "?" in args[2]:
        record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
    return True


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("uvicorn.access").addFilter(_omit_access_query)
# 節點網址可能把金鑰放在路徑或查詢參數；不要將整個請求網址寫入排程日誌。
for logger_name in ("httpx", "httpcore"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)
log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
WEB_API_PREFIXES = ("/api/", "/admin/api/")


class WebFiles(StaticFiles):
    """提供 app/static 裡的網頁，並加上安全標頭。"""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(WEB_SECURITY_HEADERS)
        response.headers["Cache-Control"] = "no-cache"  # 檔名固定，部署後需重新驗證前端版本
        return response


class PrivateApiResponses:
    """帳號、後台及模型回應可能含密鑰或個資。只改標頭，不緩衝串流內容。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith((*WEB_API_PREFIXES, "/v1/")):
            await self.app(scope, receive, send)
            return

        async def send_private(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
            await send(message)

        await self.app(scope, receive, send_private)


class WebApiQueryLimit:
    """在 FastAPI 解析參數前限制網頁與後台查詢量。模型轉發沿用原本的協定。"""

    MAX_BYTES = 8 * 1024
    MAX_FIELDS = 64

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(WEB_API_PREFIXES):
            query = scope.get("query_string", b"")
            # 先限制原始位元組，再按未解碼的 & 計數。重複名稱各算一項，%26 仍屬於值。
            if len(query) > self.MAX_BYTES or sum(1 for item in query.split(b"&") if item) > self.MAX_FIELDS:
                # 超限時會早於路由的 Depends 回應，仍須保留後台既有的 404／403 防護。
                if scope["path"].startswith("/admin/api/"):
                    try:
                        await admin.local_only(Request(scope))
                    except HTTPException as exc:
                        await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, send)
                        return
                detail = f"查詢字串最多 {self.MAX_FIELDS} 項、{self.MAX_BYTES} bytes"
                await JSONResponse({"detail": detail}, status_code=400)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class BodySizeLimit:
    """擋掉超過上限的請求內容。

    登入、註冊、忘記密碼、後台這些端點是把整個 body 讀進記憶體後才交給 Pydantic 檢查欄位長度，
    所以「欄位最長 254 字元」擋不住「body 有 500MB」。這裡在讀取時邊算大小，超過就回 413。
    轉發端點（/v1/…）自己用 relay.read_body_limited 做同一件事、回 OpenAI 格式的錯誤，跳過避免重複。
    """

    METHODS = frozenset({"POST", "PUT", "PATCH"})

    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] not in self.METHODS
                or scope["path"].startswith("/v1/")):
            await self.app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.limit:
            await self._reject(send)
            return
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            size += len(body)
            if size > self.limit:  # 沒有 Content-Length 的分段上傳也要邊讀邊算
                await self._reject(send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        body, replayed = b"".join(chunks), False

        async def replay():
            # 內容只送一次；之後交回原本的 receive，串流回應才收得到使用者斷線的通知
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    async def _reject(self, send):
        body = json.dumps({"detail": f"請求內容超過上限 {self.limit} bytes"}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 413, "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode()),
        ]})
        await send({"type": "http.response.body", "body": body})


def create_app(
    settings: Settings | None = None,
    *,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    rpc_transport: httpx.AsyncBaseTransport | None = None,
    start_watcher: bool = True,
    config_path: Path | None = None,
) -> FastAPI:
    """建立 app。測試時可以把上游與 RPC 換成假的 transport。

    config_path：後台改模型時要寫回的設定檔。沒給 settings 時就是 config.ini；
    直接給 settings（測試）又沒給 config_path 時，後台只能看、不能改。
    """
    if settings is None:
        config_path = config_path or CONFIG_PATH
        settings = load_settings(config_path)  # config.ini 有錯會在這裡直接報錯，伺服器不會啟動

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = make_engine(settings.database_url)
        try:
            async with instance_lock(engine):
                recovery_key = await create_tables(engine, settings)
                async with runtime(app, engine, recovery_key):
                    yield
        finally:
            await engine.dispose()

    @asynccontextmanager
    async def runtime(app: FastAPI, engine, recovery_key):
        state = app.state
        state.settings = settings
        state.config_path = config_path
        state.config_lock = asyncio.Lock()  # 後台同時改兩次設定檔時排隊，不會互相蓋掉
        state.bound_chain = (settings.chain_name, settings.resolved_chain_id())
        state.sessionmaker = make_sessionmaker(engine, recovery_key=recovery_key)
        recovered = await settle_abandoned_holds(state.sessionmaker)
        if recovered:
            log.warning("已處理 %s 筆遺留預扣，請至後台核對未結案項目", recovered)
        state.limiter = ConcurrencyLimiter(settings.max_concurrent_per_user)
        state.upstream_keys = UpstreamKeyPool(
            recovery_dir(state.sessionmaker).parent / f"upstream_keys-{database_key(state.sessionmaker)}.json")
        state.login_guard = LoginGuard(settings.login_max_failures, settings.login_lock_minutes * 60)
        state.mfa_challenges = {}  # 密碼已對、等待兩步驟驗證碼的登入（見 accounts.start_mfa_challenge）
        state.totp_setups = {}  # 尚未確認的 QR code 只留在本程序，重啟後重新設定
        # 忘記密碼的申請次數（每次申請都算，不只失敗）；測試會把 send_mail 換成假的
        state.forgot_email_guard = LoginGuard(accounts.FORGOT_PER_EMAIL, accounts.FORGOT_WINDOW_SECONDS)
        state.forgot_ip_guard = LoginGuard(accounts.FORGOT_PER_IP, accounts.FORGOT_WINDOW_SECONDS)
        state.send_mail = partial(smtp_send, settings)
        state.deposit_lock = asyncio.Lock()
        state.http = httpx.AsyncClient(
            transport=upstream_transport, timeout=httpx.Timeout(settings.upstream_timeout_seconds, connect=10)
        )
        state.exchange_rate = ExchangeRate(state.http)
        state.model_efforts = ModelEfforts(state.http)
        rpc_http = httpx.AsyncClient(transport=rpc_transport, timeout=20)
        state.watcher = ChainWatcher(settings, state.sessionmaker, rpc_http) if settings.chain_enabled else None
        state.topup_bot = None
        if settings.bank_enabled and settings.telegram_bot_token and settings.telegram_admin_id:
            state.topup_bot = TopUpBot(TelegramApi(settings.telegram_bot_token, state.http), state.sessionmaker,
                                       settings.telegram_admin_id, settings.telegram_approve_max_twd)
        task = asyncio.create_task(state.watcher.run_forever()) if state.watcher and start_watcher else None
        bot_task = asyncio.create_task(state.topup_bot.run_forever()) if state.topup_bot and start_watcher else None
        try:
            yield
        finally:
            for background in (task, bot_task):
                if background:
                    background.cancel()
                    with suppress(asyncio.CancelledError):
                        await background
            await state.http.aclose()
            await rpc_http.aclose()

    # 公開文件頁（/docs、/redoc、/openapi.json）會把整份 API 連後台路徑與參數一起送給任何人，關掉
    app = FastAPI(title="AI 模型轉發站", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodySizeLimit, limit=settings.max_body_bytes)
    app.add_middleware(WebApiQueryLimit)
    app.add_middleware(PrivateApiResponses)
    app.add_exception_handler(relay.OpenAIError, relay.openai_error_handler)
    app.include_router(relay.router)
    app.include_router(apis.router)
    app.include_router(accounts.router)
    app.include_router(deposits.router)
    app.include_router(bank_topups.router)
    app.include_router(exchange_rate.router)
    app.include_router(model_efforts.router)
    app.include_router(admin.router)

    @app.get("/health", tags=["系統"])
    async def health():
        return {"ok": True}

    @app.get("/ready", tags=["系統"])
    async def ready(response: Response):
        try:
            async with app.state.sessionmaker() as session:
                await asyncio.wait_for(session.execute(select(1)), timeout=3)
            ok = app.state.watcher is None or app.state.watcher.is_ready()
        except Exception:
            ok = False
        if not ok:
            response.status_code = 503
        return {"ok": ok}

    # 一定要放最後：上面的 API 路由優先，其他路徑才交給網頁檔案
    app.mount("/", WebFiles(directory=STATIC_DIR, html=True), name="web")
    return app
