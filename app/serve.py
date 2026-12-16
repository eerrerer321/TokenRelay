"""正式啟動：python -m app.serve（設定讀自 config.ini 的 [server] 區段）

同一個程式開兩個入口，共用同一份狀態（同時請求數、登入失敗次數、掃鏈程式都只有一份）：
- 對外：HTTPS，用 win-acme 申請的憑證（預設 0.0.0.0:443）；或用 --public-proxy-port 開本機代理入口
- 對內：http://127.0.0.1:8000，只有這台電腦連得到，給你開後台（/admin）用
  （公開入口不提供 /admin；後台本身仍會檢查是不是本機）

win-acme 續簽時會覆蓋憑證檔：這裡定期檢查檔案有沒有變，變了就換上新憑證，不用重啟伺服器。
開發時繼續用 uvicorn app.main:create_app --factory 就好（不用憑證）。
"""

import argparse
import asyncio
import logging
import ssl
from pathlib import Path

import uvicorn
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import CONFIG_PATH, ConfigError, load_settings
from app.main import create_app

log = logging.getLogger("serve")


def _mtimes(*paths: str) -> tuple:
    return tuple(Path(p).stat().st_mtime_ns for p in paths)


async def watch_certificate(context: ssl.SSLContext, certfile: str, keyfile: str, interval: float) -> None:
    """憑證檔有變就重新載入。已經連上的連線不受影響，之後的新連線用新憑證。"""
    last = _mtimes(certfile, keyfile)
    while True:
        await asyncio.sleep(interval)
        try:
            current = _mtimes(certfile, keyfile)
            if current == last:
                continue
            context.load_cert_chain(certfile, keyfile)
            last = current
            log.info("已換上新的 HTTPS 憑證：%s", certfile)
        except (OSError, ssl.SSLError):
            # 例如 win-acme 正在寫檔、只寫了一半：舊憑證繼續用，下次再試
            log.exception("重新載入 HTTPS 憑證失敗，繼續用舊憑證")


def _config(app, host: str, port: int, *, lifespan: str, **ssl_files) -> uvicorn.Config:
    # 不直接把呼叫者送來的 X-Forwarded-For 當成連線來源。
    return uvicorn.Config(app, host=host, port=port, lifespan=lifespan, proxy_headers=False, server_header=False,
                          **ssl_files)


def _public_app(app: ASGIApp) -> ASGIApp:
    async def public_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope["path"]
            if path == "/admin" or path.startswith("/admin/"):
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
                return
        await app(scope, receive, send)

    return public_app


def _proxy_app(app: ASGIApp) -> ASGIApp:
    """代理入口：所有連線都來自本機的通道程式（例如 Tailscale Funnel），來源 IP 一律是 127.0.0.1。

    改讀通道附上的 X-Forwarded-For，登入失敗次數才會按客戶各自的 IP 計算，不會一個人打錯全站被鎖。
    只相信 127.0.0.1 送來的標頭，而且從最右邊（通道自己加的）往左取第一個不是 127.0.0.1 的位址，
    客戶自己偽造的 X-Forwarded-For 會排在左邊，不會被採用。這個入口只綁 127.0.0.1，外面連不進來。
    """
    return ProxyHeadersMiddleware(_public_app(app), trusted_hosts="127.0.0.1")


async def _run_server(server: uvicorn.Server):
    # 子工作直接拋 SystemExit 會中斷整個事件迴圈；先交給父工作關閉兩個入口。
    try:
        await server.serve()
    except SystemExit as exc:
        return exc
    if not server.started:
        raise RuntimeError("伺服器在啟動完成前意外結束")


async def _await_task_outcome(task: asyncio.Task) -> BaseException | None:
    try:
        return await task
    except asyncio.CancelledError:
        return None
    except BaseException as exc:
        return exc


async def serve(cert_check_seconds: float, public_proxy_port: int | None = None) -> None:
    settings = load_settings(CONFIG_PATH)
    if public_proxy_port is not None and (
        not 1 <= public_proxy_port <= 65535 or public_proxy_port == settings.server_local_port
    ):
        raise ConfigError("--public-proxy-port 必須是 1～65535，且不可與本機後台埠相同")
    app = create_app(settings, config_path=CONFIG_PATH)

    public_config: uvicorn.Config | None = None
    certfile = keyfile = ""
    if public_proxy_port is not None:
        public_config = _config(_proxy_app(app), "127.0.0.1", public_proxy_port, lifespan="off")
    elif settings.server_https_port:
        certfile, keyfile = settings.server_ssl_certfile, settings.server_ssl_keyfile
        for name, path in (("ssl_certfile", certfile), ("ssl_keyfile", keyfile)):
            if not path or not Path(path).is_file():
                raise ConfigError(f"[server] {name} 找不到檔案：{path or '（沒填）'}。win-acme 申請好憑證後填進來，"
                                  "或把 https_port 設成 0 先只開本機入口")
        public_config = _config(_public_app(app), settings.server_host, settings.server_https_port, lifespan="off",
                                ssl_certfile=certfile, ssl_keyfile=keyfile)
        public_config.load()  # 先載入，才拿得到 SSLContext 做續簽後的重新載入

    # 本機入口負責啟動／關閉資料庫和掃鏈程式；公開入口共用同一個 app。
    local = uvicorn.Server(_config(app, "127.0.0.1", settings.server_local_port, lifespan="on"))
    local_task = asyncio.create_task(_run_server(local))

    watcher: asyncio.Task | None = None
    public: uvicorn.Server | None = None
    public_task: asyncio.Task | None = None
    first_error: BaseException | None = None
    cancelled = False

    try:
        while not local.started:
            if local_task.done():  # 啟動失敗（例如埠被占用）：把錯誤丟出來
                exc = await _await_task_outcome(local_task)
                if exc is not None:
                    raise exc
                raise RuntimeError("本機伺服器在啟動完成前意外結束")
            await asyncio.sleep(0.05)
        log.info("後台：http://localhost:%s/admin（只有這台電腦能開）", settings.server_local_port)

        if public_config is None:
            log.warning("[server] https_port = 0：沒有開對外的 HTTPS 入口")
            exc = await _await_task_outcome(local_task)
            if exc is not None:
                raise exc
            return

        if public_proxy_port is None:
            watcher = asyncio.create_task(watch_certificate(public_config.ssl, certfile, keyfile, cert_check_seconds))

        public = uvicorn.Server(public_config)
        public_task = asyncio.create_task(_run_server(public))
        done, _ = await asyncio.wait({local_task, public_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    first_error = exc
                    break
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        # 先關憑證監視與對外入口，再關本機入口（它會收掉資料庫連線和掃鏈程式）
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

        shutdown_errors: list[BaseException] = []
        if public is not None and public_task is not None:
            public.should_exit = True
            if (err := await _await_task_outcome(public_task)) is not None:
                shutdown_errors.append(err)

        local.should_exit = True
        if (err := await _await_task_outcome(local_task)) is not None:
            shutdown_errors.append(err)

        if not cancelled:
            err_to_raise = first_error or (shutdown_errors[0] if shutdown_errors else None)
            if err_to_raise is not None:
                raise err_to_raise


def main() -> None:
    parser = argparse.ArgumentParser(description="正式啟動轉發站（HTTPS + 本機後台）")
    parser.add_argument("--cert-check-seconds", type=float, default=3600, help="多久檢查一次憑證檔有沒有更新")
    parser.add_argument("--public-proxy-port", type=int,
                        help="公開代理用的本機埠（擋掉 /admin，取代直接對外的 HTTPS 入口）")
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.cert_check_seconds, args.public_proxy_port))
    except ConfigError as exc:
        raise SystemExit(f"設定檔錯誤：{exc}") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
