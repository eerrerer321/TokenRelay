"""程式進入點。啟動：uvicorn app.main:create_app --factory --port 8000（設定讀自 config.ini）"""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path

import httpx
from fastapi import FastAPI, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from app import accounts, admin, apis, deposits, relay
from app.billing import ConcurrencyLimiter, settle_abandoned_holds
from app.chain import ChainWatcher
from app.config import CONFIG_PATH, Settings, load_settings
from app.db import create_tables, make_engine, make_sessionmaker
from app.instance_lock import instance_lock
from app.mailer import smtp_send
from app.security import WEB_SECURITY_HEADERS, LoginGuard

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# 節點網址可能把金鑰放在路徑或查詢參數；不要將整個請求網址寫入排程日誌。
for logger_name in ("httpx", "httpcore"):
    logging.getLogger(logger_name).setLevel(logging.WARNING)
log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


class WebFiles(StaticFiles):
    """提供 app/static 裡的網頁，並加上安全標頭。"""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(WEB_SECURITY_HEADERS)
        return response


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
        state.login_guard = LoginGuard(settings.login_max_failures, settings.login_lock_minutes * 60)
        # 忘記密碼的申請次數（每次申請都算，不只失敗）；測試會把 send_mail 換成假的
        state.forgot_email_guard = LoginGuard(accounts.FORGOT_PER_EMAIL, accounts.FORGOT_WINDOW_SECONDS)
        state.forgot_ip_guard = LoginGuard(accounts.FORGOT_PER_IP, accounts.FORGOT_WINDOW_SECONDS)
        state.send_mail = partial(smtp_send, settings)
        state.deposit_lock = asyncio.Lock()
        state.http = httpx.AsyncClient(
            transport=upstream_transport, timeout=httpx.Timeout(settings.upstream_timeout_seconds, connect=10)
        )
        rpc_http = httpx.AsyncClient(transport=rpc_transport, timeout=20)
        state.watcher = ChainWatcher(settings, state.sessionmaker, rpc_http) if settings.chain_enabled else None
        task = asyncio.create_task(state.watcher.run_forever()) if state.watcher and start_watcher else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await state.http.aclose()
            await rpc_http.aclose()

    app = FastAPI(title="AI 模型轉發站", lifespan=lifespan)
    app.add_exception_handler(relay.OpenAIError, relay.openai_error_handler)
    app.include_router(relay.router)
    app.include_router(apis.router)
    app.include_router(accounts.router)
    app.include_router(deposits.router)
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
