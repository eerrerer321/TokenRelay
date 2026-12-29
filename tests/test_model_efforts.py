"""工具設定頁的思考程度：從公開模型資料庫比對、快取、來源故障時不影響網站。"""

import asyncio
import json

import httpx
import pytest

from app.model_efforts import SOURCE_URL, ModelEfforts, parse_efforts
from tests.conftest import auth

EFFORT = [{"type": "toggle"}, {"type": "effort", "values": ["low", "high", "max"]}]


def payload(options=EFFORT, api="http://upstream", model="up-gpt-test") -> bytes:
    return json.dumps({
        "other": {"api": "http://elsewhere/v1", "models": {model: {
            "reasoning_options": [{"type": "effort", "values": ["low", "medium"]}]}}},
        "fake": {"api": api, "models": {model: {"reasoning_options": options}, "plain": {}}},
    }).encode()


def test_matches_provider_url_and_model_override():
    assert parse_efforts(payload())["http://upstream", "up-gpt-test"] == ["low", "high", "max"]
    data = {"p": {"api": "http://a/v1", "models": {"m": {"provider": {"api": "http://b/v1/"},
                                                         "reasoning_options": EFFORT}}}}
    assert parse_efforts(json.dumps(data).encode()) == {("http://b", "m"): ["low", "high", "max"]}


@pytest.mark.parametrize("options", [None, [], [{"type": "toggle"}], [{"type": "effort", "values": None}],
                                     [{"type": "effort", "values": ["'; calc", "HIGH", 3, None, ""]}]])
def test_missing_or_unsafe_levels_are_dropped(options):
    assert ("http://upstream", "up-gpt-test") not in parse_efforts(payload(options))


@pytest.mark.parametrize("content", [b"<html>", b"[]", b'{"a": 1}', b'{"a": {}}', b'{"a": {"models": {"m": 1}}}'])
def test_bad_source_data_is_rejected(content):
    with pytest.raises(ValueError):
        parse_efforts(content)


async def test_cached_and_last_value_survives_source_failure(h):
    await h.add_model()
    await h.add_model("unknown")
    calls, broken = [], False

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(503) if broken else httpx.Response(200, content=payload())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        efforts, settings = ModelEfforts(http), h.app.state.settings
        assert await efforts.get(settings) == {"gpt-test": ["low", "high", "max"]}  # 對不上的不猜
        await efforts.get(settings)
        assert calls == [SOURCE_URL]
        broken, efforts.next_fetch = True, 0
        assert await efforts.get(settings) == {"gpt-test": ["low", "high", "max"]}
        await efforts.get(settings)
        assert len(calls) == 2


async def test_endpoint_needs_login_and_tolerates_unreachable_source(h):
    assert (await h.client.get("/api/model-efforts")).status_code == 401
    token = await h.register_login()
    h.upstream.mode = "connect_error"
    r = await h.client.get("/api/model-efforts", headers=auth(token))
    assert r.status_code == 200 and r.json() == {}


async def test_extreme_data_and_slow_download_back_off(h, monkeypatch):
    """巢狀太深、或一直慢慢傳不完：放棄並隔一段時間再試，不能讓請求 500 或一直等。"""
    await h.add_model()
    monkeypatch.setattr("app.model_efforts.FETCH_SECONDS", 0.05)

    async def slow():
        while True:
            yield b" "
            await asyncio.sleep(0.01)  # 每次都有收到資料，httpx 自己的逾時不會觸發

    for body in (b"[" * 200_000, slow()):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(200, content=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            efforts = ModelEfforts(http)
            for _ in range(2):
                assert await asyncio.wait_for(efforts.get(h.app.state.settings), 3) == {}
        assert len(calls) == 1
