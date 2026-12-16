"""本機 OpenCode 轉接層：把 OpenCode 背景服務包成 OpenAI 格式的 /v1/chat/completions。

用途：站長自己測試「用 OpenCode 登入的模型（例如 ChatGPT 帳號的 GPT）」能不能透過轉發站使用。
轉發站把它當成一般上游：[upstream:opencode-local] base_url = http://127.0.0.1:8790/v1

做法：每個請求在 OpenCode 開一個暫時 session（固定在一個空資料夾）→ 呼叫 session generate → 刪掉 session。

限制（只適合自己測試，不適合收費）：
- 已禁止所有工具，OpenCode 不再附上工具、MCP、skill 說明；但仍會附上模型系統提示和你的全域
  AGENTS.md／CLAUDE.md（實測約 3 千個輸入 token），這些內容會影響回覆，也可能被問出來。價格請設 0。
- 無法限制輸出長度（max_tokens 會被忽略）、不支援工具呼叫和圖片。
- 串流是等整段產生完才一次送出。

啟動：python -m app.opencode_bridge [--port 8790] [--provider openai]
"""

import argparse
import base64
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

DEFAULT_PORT = 8790
SERVICE_FILE = Path.home() / ".config" / "opencode" / "service.json"
URL_RE = re.compile(r"https?://127\.0\.0\.1:\d+")
# 轉發站會帶過來、但這裡無法照做的欄位：直接忽略，不讓請求失敗
IGNORED_FIELDS = {"model", "messages", "stream", "stream_options", "max_tokens", "max_completion_tokens",
                  "temperature", "top_p", "user", "n", "presence_penalty", "frequency_penalty", "seed", "stop",
                  "reasoning_effort"}


class BridgeError(Exception):
    def __init__(self, status: int, message: str, code: str = "bridge_error"):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


def error_response(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "api_error", "code": code}}, status_code=status)


def discover_opencode_url() -> str:
    """問 OpenCode 背景服務在哪個埠（每次重開可能不同）。"""
    try:
        out = subprocess.run(["opencode", "service", "status"], capture_output=True, text=True, timeout=30,
                             shell=os.name == "nt").stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"找不到 OpenCode 背景服務：{exc}。請先執行 opencode service start") from None
    match = URL_RE.search(out or "")
    if not match:
        raise SystemExit("OpenCode 背景服務沒有在執行，請先執行 opencode service start")
    return match.group(0)


def read_service_password() -> str:
    """OpenCode 背景服務的密碼。只讀進記憶體，不寫進任何日誌。"""
    password = os.environ.get("OPENCODE_SERVER_PASSWORD")
    if password:
        return password
    try:
        return json.loads(SERVICE_FILE.read_text(encoding="utf-8"))["password"]
    except (OSError, ValueError, KeyError):
        raise SystemExit(f"讀不到 OpenCode 服務密碼（{SERVICE_FILE}）") from None


def message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                raise BridgeError(400, "這個轉接層只支援純文字訊息（不支援圖片、檔案）", "unsupported_content")
            parts.append(part["text"])
        return "\n".join(parts)
    if content is None:
        return ""
    raise BridgeError(400, "messages 的 content 格式錯誤", "invalid_messages")


ROLE_LABELS = {"system": "System", "developer": "System", "user": "User", "assistant": "Assistant"}


def build_prompt(messages) -> str:
    """OpenCode 的 generate 只收一段文字：把對話攤平成「角色: 內容」。只有一則 user 訊息時原樣送出。"""
    if not isinstance(messages, list) or not messages:
        raise BridgeError(400, "messages 不能是空的", "invalid_messages")
    lines = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") not in ROLE_LABELS:
            raise BridgeError(400, "這個轉接層只支援 system／user／assistant 訊息（不支援工具呼叫）",
                              "unsupported_role")
        lines.append((msg["role"], message_text(msg.get("content"))))
    if len(lines) == 1 and lines[0][0] == "user":
        return lines[0][1]
    return "\n\n".join(f"{ROLE_LABELS[role]}: {text}" for role, text in lines)


def split_model(name: str, default_provider: str) -> dict:
    """「gpt-5.6-luna」→ 用預設 provider；「openai/gpt-5.6-luna」→ 指定 provider。"""
    if not isinstance(name, str) or not name.strip():
        raise BridgeError(400, "缺少 model", "invalid_model")
    provider, _, model = name.strip().rpartition("/")
    return {"id": model, "providerID": provider or default_provider}


def opencode_error(resp: httpx.Response) -> BridgeError:
    try:
        data = resp.json()
        detail = data.get("message") or data.get("_tag") or resp.text
    except ValueError:
        detail = resp.text
    status = resp.status_code if resp.status_code in (400, 401, 404, 422, 429) else 502
    return BridgeError(status, f"OpenCode 回應 HTTP {resp.status_code}：{str(detail)[:300]}", "opencode_error")


def create_app(opencode_url: str, password: str, *, workdir: Path, provider: str = "openai",
               api_key: str = "", transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
    workdir.mkdir(parents=True, exist_ok=True)  # 空資料夾：OpenCode 不會讀到任何專案檔案
    client = httpx.AsyncClient(base_url=opencode_url, headers={"Authorization": auth}, transport=transport,
                               timeout=httpx.Timeout(600, connect=10))
    @asynccontextmanager
    async def lifespan(_app):
        yield
        await client.aclose()

    app = FastAPI(title="OpenCode 轉接層", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def check_key(request: Request) -> None:
        if api_key and request.headers.get("authorization") != f"Bearer {api_key}":
            raise BridgeError(401, "轉接層 key 錯誤", "invalid_api_key")

    @app.exception_handler(BridgeError)
    async def handle(_request, exc: BridgeError):
        return error_response(exc.status, exc.message, exc.code)

    @app.get("/v1/models")
    async def models(request: Request):
        check_key(request)
        resp = await client.get("/api/model")
        if resp.status_code != 200:
            raise opencode_error(resp)
        rows = resp.json().get("data") or []
        return {"object": "list", "data": [
            {"id": m["id"] if m.get("providerID") == provider else f"{m['providerID']}/{m['id']}",
             "object": "model", "owned_by": m.get("providerID")}
            for m in rows if isinstance(m, dict) and m.get("id") and m.get("providerID")]}

    async def generate(model: dict, prompt: str) -> dict:
        resp = await client.post("/api/session", json={
            "title": "tokenrelay-bridge", "model": model,
            "location": {"directory": str(workdir.resolve())},
            # 禁止所有工具：OpenCode 就不會附上工具定義、MCP 和 skill 說明（實測約省 9 千個輸入 token），
            # 也確保轉發來的請求不能叫 OpenCode 讀檔或執行指令
            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        })
        if resp.status_code != 200:
            raise opencode_error(resp)
        session_id = resp.json()["data"]["id"]
        try:
            resp = await client.post(f"/api/session/{session_id}/generate", json={"prompt": prompt})
            if resp.status_code != 200:
                raise opencode_error(resp)
            return resp.json()["data"]
        finally:
            # 不留下暫時 session；刪不掉也不影響這次回覆
            try:
                await client.delete(f"/api/session/{session_id}")
            except httpx.HTTPError:
                pass

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        check_key(request)
        try:
            body = await request.json()
        except ValueError:
            raise BridgeError(400, "請求不是有效的 JSON", "invalid_json") from None
        if not isinstance(body, dict):
            raise BridgeError(400, "請求格式錯誤", "invalid_json")
        unsupported = sorted(set(body) - IGNORED_FIELDS)
        if unsupported:
            raise BridgeError(400, f"這個轉接層不支援：{', '.join(unsupported)}", "unsupported_parameter")
        model_name = body.get("model")
        model = split_model(model_name, provider)
        prompt = build_prompt(body.get("messages"))
        try:
            data = await generate(model, prompt)
        except httpx.TimeoutException:
            raise BridgeError(504, "OpenCode 回應逾時", "opencode_timeout") from None
        except httpx.HTTPError as exc:
            raise BridgeError(502, f"連不到 OpenCode：{type(exc).__name__}", "opencode_unreachable") from None
        tokens = data.get("tokens") or {}
        cache = tokens.get("cache") or {}
        cached = int(cache.get("read") or 0)
        prompt_tokens = int(tokens.get("input") or 0) + cached + int(cache.get("write") or 0)
        completion_tokens = int(tokens.get("output") or 0) + int(tokens.get("reasoning") or 0)
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                 "total_tokens": prompt_tokens + completion_tokens,
                 "prompt_tokens_details": {"cached_tokens": cached}}
        text = data.get("text") or ""
        cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())
        if not body.get("stream"):
            return {"id": cid, "object": "chat.completion", "created": created, "model": model_name,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                 "finish_reason": "stop"}],
                    "usage": usage}

        def chunk(choices, extra=None) -> str:
            obj = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model_name,
                   "choices": choices, **(extra or {})}
            return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

        async def events():
            yield chunk([{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}])
            yield chunk([{"index": 0, "delta": {}, "finish_reason": "stop"}])
            yield chunk([], {"usage": usage})
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    return app


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.opencode_bridge", description="本機 OpenCode 轉接層（自用測試）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--provider", default="openai", help="model 沒寫 provider 時用哪個（預設 openai）")
    parser.add_argument("--opencode-url", default=os.environ.get("OPENCODE_URL", ""),
                        help="OpenCode 背景服務網址；留空會自動查")
    parser.add_argument("--workdir", default=str(Path(tempfile.gettempdir()) / "tokenrelay-opencode-bridge"),
                        help="給 OpenCode 用的空資料夾")
    args = parser.parse_args()
    api_key = os.environ.get("BRIDGE_API_KEY", "")
    url = args.opencode_url or discover_opencode_url()
    app = create_app(url, read_service_password(), workdir=Path(args.workdir), provider=args.provider,
                     api_key=api_key)
    print(f"OpenCode 轉接層：http://127.0.0.1:{args.port}/v1 → {url}（只限本機）")
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")


if __name__ == "__main__":
    main()
