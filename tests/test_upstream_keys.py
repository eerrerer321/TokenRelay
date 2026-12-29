"""上游多把 key 的共用池：固定用同一把（保住提示快取）、被拒絕才換、換 key 不重複收費。"""

import json

import httpx
import pytest

from app.config import ConfigError, UpstreamConfig, load_settings
from app.upstream_keys import STICKY_SECONDS, UpstreamKeyPool, retry_after_seconds
from tests.conftest import auth
from tests.test_config import MODEL, UPSTREAM, write

K1, K2, K3 = "sk-pool-one", "sk-pool-two", "sk-pool-three"
BODY = {"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}]}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def pool_config(*keys, **extra) -> UpstreamConfig:
    return UpstreamConfig(name="fake", base_url="http://upstream/v1", api_key=keys[0], responses=True,
                          anthropic_base_url="http://upstream/anthropic",
                          extra_keys={f"api_key_{i}": key for i, key in enumerate(keys[1:], 2)}, **extra)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def pool(tmp_path, clock):
    return UpstreamKeyPool(tmp_path / "pool.json", clock)


# ---------------------------------------------------------------- 分配規則


def test_user_keeps_the_same_key_and_new_users_are_spread(pool, clock):
    up = pool_config(K1, K2, K3)
    first = {user: pool.pick(up, user) for user in (1, 2, 3)}
    assert set(first.values()) == {K1, K2, K3}  # 平均分散
    for _ in range(5):  # 每次間隔不到 24 小時：一直用同一把，總時間超過 24 小時也不換
        clock.now += STICKY_SECONDS - 1
        assert {user: pool.pick(up, user) for user in first} == first


def test_idle_user_is_reassigned_to_the_least_used_key(pool, clock):
    up = pool_config(K1, K2)
    assert pool.pick(up, 1) == K1
    clock.now += STICKY_SECONDS - 10
    assert (pool.pick(up, 2), pool.pick(up, 3)) == (K2, K1)
    clock.now += 10  # 使用者 1 滿 24 小時沒用；這時 K1、K2 各有一人
    assert pool.pick(up, 4) == K1
    assert pool.pick(up, 1) == K2


def test_rate_limited_key_is_left_and_user_stays_on_the_new_one(pool, clock):
    up = pool_config(K1, K2)
    assert pool.pick(up, 1) == K1
    pool.rate_limited(up, K1, "30")
    assert pool.pick(up, 1, frozenset({K1})) == K2
    assert pool.pick(up, 5) == K2  # 休息中的 key 也不分給新使用者
    clock.now += 31
    assert pool.pick(up, 1) == K2  # K1 恢復後不換回去，免得快取又消失一次
    assert pool.pick(up, 6) == K1


def test_all_keys_resting_still_tries_the_one_that_recovers_first(pool):
    up = pool_config(K1, K2)
    pool.rate_limited(up, K1, "500")
    pool.rate_limited(up, K2, "100")
    assert pool.pick(up, 1) == K2
    assert pool.pick(up, 1, frozenset({K2})) is None


def test_late_success_on_the_old_key_does_not_move_the_user_back(pool):
    up = pool_config(K1, K2)
    pool.pick(up, 1)
    pool.rate_limited(up, K1, "30")
    assert pool.pick(up, 1) == K2
    pool.accepted(up, 1, K1, [])
    assert pool.pick(up, 1) == K2


def test_assignment_survives_restart_without_storing_keys(tmp_path, clock):
    path, up = tmp_path / "dir" / "pool.json", pool_config(K1, K2)
    before = UpstreamKeyPool(path, clock)
    assert (before.pick(up, 1), before.pick(up, 2)) == (K1, K2)
    after = UpstreamKeyPool(path, clock)
    assert after.pick(up, 2) == K2  # 重新分配的話，第一個來的會拿到 K1
    # 換了 key 的順序也跟著 key 走，不是跟著編號
    assert UpstreamKeyPool(path, clock).pick(pool_config(K2, K1), 2) == K2
    # 那把 key 從設定檔拿掉：改用剩下的
    assert UpstreamKeyPool(path, clock).pick(pool_config(K1, K3), 2) == K3
    assert not any(key in path.read_text(encoding="utf-8") for key in (K1, K2, K3))


@pytest.mark.parametrize("content", ["not json", "{}", "[1]", '[["fake", "x", "y", "z"]]', "null"])
def test_broken_state_file_does_not_stop_the_service(tmp_path, content):
    path = tmp_path / "pool.json"
    path.write_text(content, encoding="utf-8")
    assert UpstreamKeyPool(path).pick(pool_config(K1, K2), 1) == K1


def test_single_key_never_touches_the_state_file(tmp_path):
    path = tmp_path / "pool.json"
    pool = UpstreamKeyPool(path)
    up = pool_config(K1)
    pool.rate_limited(up, K1, None)
    pool.accepted(up, 1, K1, [])
    assert pool.pick(up, 1) == K1 and pool.pick(up, 1, frozenset({K1})) is None
    assert not path.exists()


@pytest.mark.parametrize("value, seconds", [
    (None, 60), ("", 60), ("90", 90), ("0", 1), ("-5", 60), ("Wed, 21 Oct 2026 07:28:00 GMT", 60),
    ("99999999999999999999", STICKY_SECONDS)])
def test_retry_after(value, seconds):
    assert retry_after_seconds(value) == seconds


# ---------------------------------------------------------------- 實際轉發


class KeyedUpstream(httpx.AsyncBaseTransport):
    """依 key 決定要不要拒絕；接受的請求交給原本的假上游。"""

    def __init__(self, inner):
        self.inner = inner
        self.reject: dict[str, int | Exception] = {}
        self.seen: list[str] = []

    async def handle_async_request(self, request):
        key = request.headers.get("x-api-key") or request.headers["authorization"].removeprefix("Bearer ")
        self.seen.append(key)
        action = self.reject.get(key)
        if isinstance(action, Exception):
            raise action
        if action:
            return httpx.Response(action, json={"error": {"message": f"rejected {key}"}}, request=request)
        return await self.inner.handle_async_request(request)


@pytest.fixture
async def keyed(h):
    transport = KeyedUpstream(h.upstream.transport)
    original = h.app.state.http
    h.app.state.http = httpx.AsyncClient(transport=transport)
    h.app.state.settings.upstreams["fake"] = pool_config(K1, K2)
    await h.add_model()
    yield transport
    await h.app.state.http.aclose()
    h.app.state.http = original


@pytest.mark.parametrize("status", [401, 402, 403, 429])
@pytest.mark.parametrize("stream", [False, True])
async def test_rejected_key_switches_and_charges_once(h, keyed, status, stream):
    _, key = await h.user_with_key(credit_micro=1_000_000)
    keyed.reject[K1] = status
    r = await h.client.post("/v1/chat/completions", json={**BODY, "stream": stream}, headers=auth(key))
    assert r.status_code == 200, r.text
    assert keyed.seen == [K1, K2]
    # 10 輸入 × $1/M + 20 輸出 × $2/M = 50 micro，只收一次
    assert await h.balance() == 1_000_000 - 50
    keyed.reject.clear()
    r = await h.client.post("/v1/chat/completions", json=BODY, headers=auth(key))
    assert r.status_code == 200 and keyed.seen[-1] == K2 and len(keyed.seen) == 3  # 固定在新的 key


async def test_all_api_keys_of_one_user_share_the_same_upstream_key(h, keyed):
    session, key = await h.user_with_key(credit_micro=1_000_000)
    second = await h.create_key(session)
    for k in (key, second, key):
        assert (await h.client.post("/v1/chat/completions", json=BODY, headers=auth(k))).status_code == 200
    assert keyed.seen == [K1] * 3


@pytest.mark.parametrize("style", ["x-api-key", "bearer"])
async def test_messages_api_switches_key_too(h, keyed, style):
    h.app.state.settings.upstreams["fake"] = pool_config(K1, K2, anthropic_auth=style)
    _, key = await h.user_with_key(credit_micro=1_000_000)
    keyed.reject[K1] = 403
    r = await h.client.post("/v1/messages", json={**BODY, "max_tokens": 50}, headers={"x-api-key": key})
    assert r.status_code == 200, r.text
    assert keyed.seen == [K1, K2]


async def test_every_key_rejected_refunds_and_hides_keys(h, keyed):
    _, key = await h.user_with_key(credit_micro=1_000_000)
    keyed.reject.update({K1: 401, K2: 401})
    r = await h.client.post("/v1/chat/completions", json=BODY, headers=auth(key))
    assert r.status_code == 502 and "sk-pool" not in r.text
    assert keyed.seen == [K1, K2]
    assert await h.balance() == 1_000_000
    # 全部都失敗多半是請求的問題：不能因此讓使用者離開原本的 key
    keyed.reject.clear()
    assert (await h.client.post("/v1/chat/completions", json=BODY, headers=auth(key))).status_code == 200
    assert keyed.seen[-1] == K1


@pytest.mark.parametrize("failure", [400, 500, 504, httpx.ReadTimeout("slow"), httpx.ConnectError("down")])
async def test_other_failures_are_never_resent_with_another_key(h, keyed, failure):
    """上游可能已經開始處理：換 key 重送會讓站方被收兩次錢。"""
    _, key = await h.user_with_key(credit_micro=1_000_000)
    keyed.reject[K1] = failure
    r = await h.client.post("/v1/chat/completions", json=BODY, headers=auth(key))
    assert r.status_code >= 400
    assert keyed.seen == [K1]


# ---------------------------------------------------------------- 設定檔


def test_config_reads_numbered_keys_in_order(tmp_path):
    text = UPSTREAM + "api_key_10 = sk-ten\napi_key_2 = sk-two\napi_key_3 =\n" + MODEL
    up = load_settings(write(tmp_path, text)).upstreams["up"]
    assert up.keys == ["sk-test", "sk-two", "sk-ten"]
    assert up.key_label("sk-ten") == "api_key_10" and up.key_label("sk-test") == "api_key"
    assert "sk-two" not in repr(up)


@pytest.mark.parametrize("line, expected", [
    ("api_key_2 = sk-test\n", "api_key_2 跟 api_key 是同一把 key"),
    ("api_key_2 = sk-two # 帳號B\n", "api_key_2：key 不能有空白或中文"),
    ("api_key_1 = sk-two\n", "不認得的名稱：api_key_1"),
    ("api_key_b = sk-two\n", "不認得的名稱：api_key_b"),
])
def test_config_mistakes_never_print_the_key(tmp_path, line, expected):
    with pytest.raises(ConfigError) as exc:
        load_settings(write(tmp_path, UPSTREAM + line + MODEL))
    assert expected in str(exc.value) and "sk-t" not in str(exc.value)


def test_state_file_is_json_list(tmp_path):
    path = tmp_path / "pool.json"
    UpstreamKeyPool(path).pick(pool_config(K1, K2), 7)
    assert [row[:2] for row in json.loads(path.read_text(encoding="utf-8"))] == [["fake", 7]]


def test_late_rejection_never_shortens_the_rest(pool, clock):
    """兩個進行中的請求先後被拒絕：後到的「60 秒」不能蓋掉先到的「3600 秒」；更久的才更新。"""
    up = pool_config(K1, K2)
    for name, wait in ((K1, "3600"), (K1, "60")):
        pool.rate_limited(up, name, wait)
    pool.pause("free", "3600")
    pool.pause("free", "60")
    clock.now += 3000
    assert pool.pick(up, 1) == K2 and pool.paused("free")
    pool.rate_limited(up, K1, "7200")
    pool.pause("free", "7200")
    clock.now += 3000
    assert pool.pick(up, 2) == K2 and pool.paused("free")
    clock.now += 4300
    assert pool.pick(up, 3) == K1 and not pool.paused("free")
