"""app.serve 雙伺服器生命週期測試：異常時先清理再往外拋、啟動失敗非零結束、健康關閉乾淨退場。"""

from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

import app.serve as serve_mod


async def test_cert_reload_retries_partial_rotation_and_stops_reloading_after_success(tmp_path, monkeypatch):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("old")
    key.write_text("old")
    attempts = []
    ticks = 0

    def reload_pair(c, k):
        attempts.append((c, k))
        if len(attempts) == 1:
            raise OSError("renewal in progress")

    async def step(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            os.utime(cert, (1000000000, 1000000000))
        if ticks == 4:
            raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(serve_mod.asyncio, "sleep", step)
        with pytest.raises(asyncio.CancelledError):
            await serve_mod.watch_certificate(SimpleNamespace(load_cert_chain=reload_pair), str(cert), str(key), 1)
    assert attempts == [(str(cert), str(key))] * 2


def _fake_settings(*, local_port: int = 8000, https_port: int = 0, cert: str = "", key: str = ""):
    return SimpleNamespace(
        server_local_port=local_port,
        server_https_port=https_port,
        server_host="0.0.0.0",
        server_ssl_certfile=cert,
        server_ssl_keyfile=key,
    )


class _FakeConfig:
    def __init__(self, app, *, host: str, port: int, lifespan: str, **_kwargs):
        self.app = app
        self.host = host
        self.port = port
        self.lifespan = lifespan
        self.ssl = object()

    def load(self) -> None:
        return None


def _install_fakes(monkeypatch, *, local_port=8000, proxy_port=8443, https_port=0, behaviors=None):
    behaviors = behaviors or {}
    created: dict[int, FakeServer] = {}
    events: list[str] = []

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.started = False
            self.should_exit = False
            self.cleaned_up = False
            created[config.port] = self

        async def serve(self) -> None:
            port = self.config.port
            behavior = behaviors.get(port, "wait")
            try:
                if behavior == "startup_crash":
                    raise OSError(f"port {port} in use")
                if behavior == "startup_sys_exit":
                    raise SystemExit(1)
                if behavior == "startup_silent_exit":
                    return
                self.started = True
                events.append(f"started:{port}")
                if behavior == "crash_after_start":
                    await asyncio.sleep(0.02)
                    raise RuntimeError(f"server {port} crashed")
                if behavior == "healthy_exit":
                    await asyncio.sleep(0.02)
                    self.should_exit = True
                    return
                while not self.should_exit:
                    await asyncio.sleep(0.01)
            finally:
                self.cleaned_up = True
                events.append(f"cleaned:{port}")

    monkeypatch.setattr(serve_mod, "load_settings", lambda _p: _fake_settings(local_port=local_port, https_port=https_port))
    monkeypatch.setattr(serve_mod, "create_app", lambda *_a, **_kw: (lambda *_x: None))
    monkeypatch.setattr(serve_mod.uvicorn, "Config", _FakeConfig)
    monkeypatch.setattr(serve_mod.uvicorn, "Server", FakeServer)
    return created, events, proxy_port


async def test_serve_public_crash_cleans_up_local_and_propagates(monkeypatch):
    created, events, proxy_port = _install_fakes(
        monkeypatch,
        behaviors={8000: "wait", 8443: "crash_after_start"},
    )
    with pytest.raises(RuntimeError, match="server 8443 crashed"):
        await serve_mod.serve(3600, public_proxy_port=proxy_port)

    assert created[8443].cleaned_up is True
    assert created[8000].should_exit is True
    assert created[8000].cleaned_up is True
    assert "cleaned:8000" in events


async def test_serve_local_crash_cleans_up_public_and_propagates(monkeypatch):
    created, events, proxy_port = _install_fakes(
        monkeypatch,
        behaviors={8000: "crash_after_start", 8443: "wait"},
    )
    with pytest.raises(RuntimeError, match="server 8000 crashed"):
        await serve_mod.serve(3600, public_proxy_port=proxy_port)

    assert created[8000].cleaned_up is True
    assert created[8443].should_exit is True
    assert created[8443].cleaned_up is True
    assert "cleaned:8443" in events


async def test_serve_startup_failures_exit_abnormally(monkeypatch, tmp_path):
    # 本機入口啟動時 bind 失敗
    _install_fakes(monkeypatch, behaviors={8000: "startup_crash"})
    with pytest.raises(OSError, match="port 8000 in use"):
        await serve_mod.serve(3600, public_proxy_port=8443)

    # 本機入口未啟動成功就提前結束
    _install_fakes(monkeypatch, behaviors={8000: "startup_silent_exit"})
    with pytest.raises(RuntimeError, match="啟動完成前意外結束"):
        await serve_mod.serve(3600, public_proxy_port=8443)

    # 對外入口啟動時 uvicorn SystemExit(1) → 必須先清理本機入口再拋出非零 SystemExit
    created, _events, proxy_port = _install_fakes(
        monkeypatch,
        behaviors={8000: "wait", 8443: "startup_sys_exit"},
    )
    with pytest.raises(SystemExit) as exc:
        await serve_mod.serve(3600, public_proxy_port=proxy_port)
    assert exc.value.code == 1
    assert created[8000].cleaned_up is True

    # 缺少 SSL 憑證檔 → 尚未啟動伺服器就應以 ConfigError 失敗
    monkeypatch.setattr(
        serve_mod,
        "load_settings",
        lambda _p: _fake_settings(local_port=8000, https_port=443, cert=str(tmp_path / "missing.crt"), key=""),
    )
    with pytest.raises(serve_mod.ConfigError, match="ssl_certfile"):
        await serve_mod.serve(3600, public_proxy_port=None)


async def test_serve_healthy_shutdown_is_clean(monkeypatch):
    created, _events, proxy_port = _install_fakes(
        monkeypatch,
        behaviors={8000: "wait", 8443: "healthy_exit"},
    )
    await serve_mod.serve(3600, public_proxy_port=proxy_port)
    assert created[8443].cleaned_up is True
    assert created[8000].should_exit is True
    assert created[8000].cleaned_up is True


def test_serve_main_exit_codes(monkeypatch):
    # 正常關閉 → 結束碼為 0（不拋錯）
    _install_fakes(monkeypatch, behaviors={8000: "healthy_exit"})
    monkeypatch.setattr(sys, "argv", ["app.serve"])
    serve_mod.main()

    # 參數設定錯誤 → SystemExit 非零
    monkeypatch.setattr(sys, "argv", ["app.serve", "--public-proxy-port", "8000"])
    with pytest.raises(SystemExit) as exc:
        serve_mod.main()
    assert exc.value.code != 0

    # 伺服器崩潰 → 非零結束（例外往上拋）
    _install_fakes(monkeypatch, behaviors={8000: "wait", 8443: "crash_after_start"})
    monkeypatch.setattr(sys, "argv", ["app.serve", "--public-proxy-port", "8443"])
    with pytest.raises(RuntimeError, match="crashed"):
        serve_mod.main()
