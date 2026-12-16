"""本機 OpenCode 轉接層：用假的 OpenCode 服務驗證格式轉換、session 清理與錯誤處理。"""

import json

import httpx
import pytest

from app.opencode_bridge import create_app
from app.relay import parse_usage, usage_from_sse_line


class FakeOpenCode:
    def __init__(self):
        self.calls, self.sessions, self.fail_generate = [], set(), None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, request.headers.get("authorization"),
                           json.loads(request.content) if request.content else None))
        path = request.url.path
        if path == "/api/model":
            return httpx.Response(200, json={"data": [{"id": "gpt-x", "providerID": "openai"},
                                                      {"id": "glm", "providerID": "opencode-go"}]})
        if path == "/api/session" and request.method == "POST":
            sid = f"ses_{len(self.calls)}"
            self.sessions.add(sid)
            return httpx.Response(200, json={"data": {"id": sid}})
        if path.endswith("/generate"):
            if self.fail_generate:
                return httpx.Response(self.fail_generate, json={"_tag": "ProviderRequestError", "message": "boom"})
            return httpx.Response(200, json={"data": {"text": "你好", "cost": 0, "tokens": {
                "input": 100, "output": 5, "reasoning": 2, "cache": {"read": 30, "write": 0}}}})
        if request.method == "DELETE":
            self.sessions.discard(path.rsplit("/", 1)[1])
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
async def bridge(tmp_path):
    fake = FakeOpenCode()
    app = create_app("http://opencode.test", "pw", workdir=tmp_path / "empty", api_key="bridge-key",
                     transport=httpx.MockTransport(fake.handler))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge") as client:
        yield client, fake


HEADERS = {"Authorization": "Bearer bridge-key"}


async def test_chat_translates_messages_usage_and_cleans_up_session(bridge, tmp_path):
    client, fake = bridge
    body = {"model": "gpt-x", "max_tokens": 50, "stream_options": {"include_usage": True},
            "messages": [{"role": "system", "content": "簡短回答"},
                         {"role": "user", "content": [{"type": "text", "text": "嗨"}]}]}
    r = await client.post("/v1/chat/completions", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["choices"][0]["message"]["content"] == "你好"
    # 輸入含快取讀取；輸出含推理 token。轉發站要讀得懂才能結算
    assert parse_usage(data["usage"]) == (130, 7, 30)
    create = next(c for c in fake.calls if c[1] == "/api/session")
    assert create[3]["model"] == {"id": "gpt-x", "providerID": "openai"}
    assert create[3]["location"]["directory"] == str((tmp_path / "empty").resolve())
    assert create[3]["permissions"] == [{"action": "*", "resource": "*", "effect": "deny"}]
    assert create[2].startswith("Basic ")
    generate = next(c for c in fake.calls if c[1].endswith("/generate"))
    assert generate[3] == {"prompt": "System: 簡短回答\n\nUser: 嗨"}
    assert not fake.sessions  # 用完就刪


async def test_stream_ends_with_usage_and_done(bridge):
    client, fake = bridge
    body = {"model": "opencode-go/glm", "stream": True, "messages": [{"role": "user", "content": "嗨"}]}
    r = await client.post("/v1/chat/completions", json=body, headers=HEADERS)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    lines = [line for line in r.text.splitlines() if line.startswith("data:")]
    assert lines[-1] == "data: [DONE]"
    assert "你好" in lines[0]
    assert [u for u in map(usage_from_sse_line, lines) if u] == [(130, 7, 30)]
    generate = next(c for c in fake.calls if c[1].endswith("/generate"))
    assert generate[3] == {"prompt": "嗨"}
    create = next(c for c in fake.calls if c[1] == "/api/session")
    assert create[3]["model"] == {"id": "glm", "providerID": "opencode-go"}


async def test_rejects_bad_key_tools_images_and_reports_opencode_errors(bridge):
    client, fake = bridge
    ok = {"model": "gpt-x", "messages": [{"role": "user", "content": "嗨"}]}
    assert (await client.post("/v1/chat/completions", json=ok)).status_code == 401
    for bad in ({**ok, "tools": []},
                {**ok, "messages": [{"role": "tool", "content": "x"}]},
                {**ok, "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]},
                {**ok, "messages": []}):
        r = await client.post("/v1/chat/completions", json=bad, headers=HEADERS)
        assert r.status_code == 400 and r.json()["error"]["message"], r.text
    assert not fake.calls  # 格式不對就不打擾 OpenCode
    fake.fail_generate = 502
    r = await client.post("/v1/chat/completions", json=ok, headers=HEADERS)
    assert r.status_code == 502 and "boom" in r.json()["error"]["message"]
    assert not fake.sessions  # 失敗也要清掉 session


async def test_models_list_for_admin_catalog(bridge):
    client, _ = bridge
    r = await client.get("/v1/models", headers=HEADERS)
    assert [m["id"] for m in r.json()["data"]] == ["gpt-x", "opencode-go/glm"]
