"""使用者網頁：網頁檔案與安全標頭、給網頁用的 API、前端程式的安全規則。"""

import re

import pytest
from sqlalchemy import select

from app.admin import ADMIN_STATIC
from app.main import STATIC_DIR
from app.models import ApiKey, UsageLog
from tests.conftest import RECEIVE, USDC, USDT, UPSTREAM_SECRET, auth


async def test_index_is_served_with_security_headers(h):
    r = await h.client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "form-action 'none'" in csp
    assert "'unsafe-inline'" not in csp  # 允許 inline script 的話，CSP 擋 XSS 的效果就沒了
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["strict-transport-security"] == "max-age=31536000"

    js = await h.client.get("/app.js")
    assert js.status_code == 200
    assert "javascript" in js.headers["content-type"]
    assert "content-security-policy" in js.headers
    assert js.headers["cache-control"] == r.headers["cache-control"] == "no-cache"


async def test_private_api_results_and_errors_are_never_cached(h):
    token, key = await h.user_with_key()
    responses = [
        await h.client.get("/api/me", headers=auth(token)),
        await h.client.post("/api/2fa/setup", json={"password": "correct-horse-1"}, headers=auth(token)),
        await h.client.get("/v1/models", headers=auth(key)),
        await h.client.get("/api/me"),
        await h.client.post("/api/login", content=b"{}", headers={"Content-Length": "99999999"}),
    ]
    assert [r.status_code for r in responses] == [200, 200, 200, 401, 413]
    for response in responses:
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"


async def test_api_routes_are_not_shadowed_by_web_files(h):
    """網頁掛在 / 底下，不能蓋掉 API，錯誤格式也要維持原樣。"""
    assert (await h.client.get("/health")).json() == {"ok": True}
    r = await h.client.get("/v1/models")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"  # 工具看得懂的 OpenAI 錯誤格式
    assert (await h.client.get("/api/me")).status_code == 401


async def test_api_docs_are_not_public(h):
    """公開文件頁會把整份 API（含後台路徑與參數）送給任何人，一律關掉。"""
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await h.client.get(path)).status_code == 404, path


async def test_web_api_query_limits_and_model_api_isolation(h):
    token, key = await h.user_with_key()
    query = "limit=5" + "&tag=a%26b" * 63  # 值裡的 & 經過編碼，重複欄名仍分別計數
    size = "q=" + "a" * (8192 - 2)
    for path in ("/api/usage?" + query, "/api/ledger?" + size):
        assert (await h.client.get(path, headers=auth(token))).status_code == 200
    for path in ("/api/usage?" + query + "&tag=x", "/api/ledger?" + size + "x"):
        r = await h.client.get(path, headers=auth(token))
        assert r.status_code == 400
        assert "查詢" in r.json()["detail"]
        assert r.headers["cache-control"] == "no-store"
    # 仍由原本的模型 API 處理身分及錯誤格式。
    url = "/v1/models?" + query + "&tag=x"
    assert (await h.client.get(url, headers=auth(key))).status_code == 200
    denied = await h.client.get(url)
    assert denied.status_code == 401 and denied.json()["error"]["code"] == "invalid_api_key"


async def test_query_rejected_before_web_body_processing(h):
    r = await h.client.post("/api/login?" + "x=1&" * 65, content=b"{}", headers={"content-length": "99999999"})
    assert r.status_code == 400 and "查詢" in r.json()["detail"]


async def test_oversized_body_is_rejected_before_it_is_read(h):
    """免 API key 的端點也要有大小上限：不能在整包讀進記憶體之後才檢查欄位。"""
    r = await h.client.post("/api/login", content=b"x" * 1_000_001, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert "上限" in r.json()["detail"]
    # 正常大小的請求不受影響（這個帳號不存在，回 401 而不是 413）
    ok = await h.client.post("/api/login", json={"email": "nobody@example.com", "password": "whatever-1"})
    assert ok.status_code == 401


async def test_oversized_chunked_body_is_rejected_on_api(h):
    """不帶 Content-Length、用分段上傳的大請求，也要在讀取途中就擋下。"""

    async def chunks():
        for _ in range(20):
            yield b"x" * 100_000

    r = await h.client.post("/api/login", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413


async def test_web_files_cannot_reach_outside_static_dir(h):
    for path in ("/%2e%2e/config.py", "/..%2fconfig.py", "/missing.html"):
        r = await h.client.get(path)
        assert r.status_code == 404, path
        assert "ConfigError" not in r.text


async def test_web_files_never_resolve_unc_paths(h, monkeypatch):
    """在任何 Windows 網路路徑解析之前拒絕要求，測試不發出 SMB 連線。"""
    import os

    seen, real = [], os.path.realpath

    def spy(path, *args, **kwargs):
        seen.append(str(path))
        if str(path).startswith("\\\\"):
            pytest.fail("不應解析 UNC 路徑")  # 即使框架退版也不讓測試真的連到網路磁碟
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", spy)
    for path in ("/%5C%5Cattacker.invalid%5Cshare%5Cx", "/%5C%5C%3F%5CUNC%5Cattacker.invalid%5Cshare"):
        r = await h.client.get(path)
        assert r.status_code == 404, path
    assert not [p for p in seen if p.startswith("\\\\")], seen


async def test_static_file_ranges_are_merged_and_invalid_ranges_rejected(h):
    full = await h.client.get("/app.js")
    assert full.status_code == 200
    part = await h.client.get("/app.js", headers={"Range": "bytes=4-9,0-5,6-11"})
    assert part.status_code == 206
    assert part.headers["content-range"] == f"bytes 0-11/{len(full.content)}"
    assert part.content == full.content[:12]
    invalid = await h.client.get("/app.js", headers={"Range": f"bytes={len(full.content)}-"})
    assert invalid.status_code == 416


async def test_model_prices_require_login_and_hide_upstream(h):
    assert (await h.client.get("/api/models")).status_code == 401
    await h.add_model("text-only", input_price=300_000, output_price=1_200_000, max_output_tokens=8192,
                      cached_input_price=30_000)
    await h.add_model("vision", image_tokens=1000)
    await h.add_model("chat-only", tools=False)
    await h.add_model("painter", kind="image", input_price=None, output_price=None, image_price=40_000)
    session_token = await h.register_login()
    r = await h.client.get("/api/models", headers=auth(session_token))
    assert r.status_code == 200
    assert r.json() == [
        # 純聊天：標示不支援工具，Codex（responses）、Claude Code（messages）設定頁也不列出
        {"name": "chat-only", "kind": "chat", "input_price_usd": "1.000000", "cached_input_price_usd": "1.000000",
         "output_price_usd": "2.000000", "image_price_usd": None, "max_output_tokens": 100,
         "accepts_images": False, "tools": False, "responses": False, "messages": False},
        # 圖片模型只有每張價格，其他價格欄位是 null（網頁顯示「—」）
        {"name": "painter", "kind": "image", "input_price_usd": None, "cached_input_price_usd": None,
         "output_price_usd": None, "image_price_usd": "0.040000", "max_output_tokens": 100,
         "accepts_images": False, "tools": False, "responses": False, "messages": False},
        {"name": "text-only", "kind": "chat", "input_price_usd": "0.300000", "cached_input_price_usd": "0.030000",
         "output_price_usd": "1.200000", "image_price_usd": None, "max_output_tokens": 8192,
         "accepts_images": False, "tools": True, "responses": True, "messages": True},
        # 沒設定快取價 → 顯示跟輸入價一樣（快取不打折）
        {"name": "vision", "kind": "chat", "input_price_usd": "1.000000", "cached_input_price_usd": "1.000000",
         "output_price_usd": "2.000000", "image_price_usd": None, "max_output_tokens": 100,
         "accepts_images": True, "tools": True, "responses": True, "messages": True},
    ]
    # 上游的 key、網址、真實模型名稱都不能出現在給使用者看的資料裡
    for secret in (UPSTREAM_SECRET, "http://upstream", "up-text-only", "fake"):
        assert secret not in r.text


async def test_deposit_options(h):
    assert (await h.client.get("/api/deposits/options")).status_code == 401
    session_token = await h.register_login()
    r = await h.client.get("/api/deposits/options", headers=auth(session_token))
    assert r.status_code == 200
    assert r.json() == {
        "enabled": True, "chain": "bsc-test", "to_address": RECEIVE,
        "tokens": [{"symbol": "USDT", "contract": USDT}, {"symbol": "USDC", "contract": USDC}],
        "min_usd": 1, "max_usd": 1000, "ttl_minutes": 30, "confirmations": 3,
    }

    h.app.state.settings.chain_rpc_url = ""  # 沒設定 RPC = 儲值關閉，網頁要能顯示「未開啟」
    r = await h.client.get("/api/deposits/options", headers=auth(session_token))
    assert r.json()["enabled"] is False


@pytest.mark.parametrize("page, count", [(STATIC_DIR / "index.html", 3), (ADMIN_STATIC / "admin.html", 2)])
def test_external_files_are_pinned_with_integrity(page, count):
    """CDN 上的檔案被竄改時，integrity 讓瀏覽器拒絕執行；沒鎖版本的話 integrity 也會隨更新失效。"""
    html = page.read_text(encoding="utf-8")
    tags = re.findall(r"<(?:script|link)\b[^>]*\bhttps://[^>]*>", html)
    assert len(tags) == count
    for tag in tags:
        assert re.search(r'integrity="sha(384|512)-[A-Za-z0-9+/=]{40,}"', tag), tag
        assert re.search(r"@\d+\.\d+\.\d+/|/\d+\.\d+\.\d+/", tag), f"沒有鎖定版本：{tag}"


@pytest.mark.parametrize("js_file, html_file", [(STATIC_DIR / "app.js", STATIC_DIR / "index.html"),
                                               (ADMIN_STATIC / "admin.js", ADMIN_STATIC / "admin.html")])
def test_frontend_never_injects_html(js_file, html_file):
    """伺服器回來的資料一律當純文字放進頁面；用 innerHTML 這類寫法就可能被塞入惡意程式（XSS）。
    後台更要小心：使用者自己填的 email 會顯示在站長的瀏覽器裡。"""
    js = js_file.read_text(encoding="utf-8")
    code = "\n".join(line for line in js.splitlines() if not line.strip().startswith("//"))
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert risky not in code, risky
    html = html_file.read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", html), "不能有 inline script（CSP 會擋，也代表寫法不安全）"
    assert not re.search(r"\son[a-z]+\s*=", html), "不能用 onclick= 這類 inline 事件"


async def test_usage_api_returns_expected_fields_and_statuses(h):
    """/api/usage 回傳的欄位名稱與前端 app.js 使用的一致，並能回傳各種結算／人工審核狀態。"""
    session_token, _ = await h.user_with_key()
    statuses = [
        "ok", "over_hold", "upstream_error_body", "reviewed", "refunded",
        "upstream_timeout", "no_usage", "abandoned", "interrupted",
        "upstream_broken", "bad_upstream_response", "error",
    ]
    async with h.sm.begin() as s:
        key_row = (await s.execute(select(ApiKey.id, ApiKey.user_id))).one()
        for status in statuses:
            s.add(UsageLog(
                user_id=key_row.user_id, api_key_id=key_row.id, model="gpt-test", upstream="fake",
                stream=False, hold_micro=1000, cost_micro=1000 if status != "refunded" else 0, status=status,
            ))

    r = await h.client.get("/api/usage?limit=50", headers=auth(session_token))
    assert r.status_code == 200
    rows = r.json()
    assert {row["status"] for row in rows} == set(statuses)
    expected_keys = {
        "id", "model", "stream", "status",
        "prompt_tokens", "completion_tokens", "hold_usd", "cost_usd", "created_at",
    }
    for row in rows:
        assert set(row) == expected_keys


def test_app_js_usage_statuses_and_awaiting_verification():
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    for status in ("over_hold", "upstream_error_body", "reviewed", "refunded"):
        assert re.search(rf"\b{status}\s*:", js), f"USAGE_STATUS 缺少 {status}"

    match = re.search(r"USAGE_AWAITING_VERIFICATION\s*=\s*new Set\(\[(.*?)\]\)", js, re.S)
    assert match is not None
    awaiting = set(re.findall(r'"([a-z_]+)"', match.group(1)))
    assert awaiting == {
        "upstream_timeout", "no_usage", "abandoned", "interrupted",
        "upstream_broken", "bad_upstream_response", "upstream_error_body", "error", "over_hold",
    }
    assert "usageStatusBadge(u.status)" in js
    for field in ("created_at", "model", "stream", "status", "prompt_tokens", "completion_tokens", "hold_usd", "cost_usd"):
        assert f"u.{field}" in js


def test_payment_details_can_all_be_hidden_when_order_is_closed():
    """已付款或過期的訂單不能再看到金額、地址、QR code：重複轉帳系統認不出來。"""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for field in ("order-amount", "order-address", "order-qr", "order-countdown"):
        before = html[:html.index(f'id="{field}"')]
        block = before[before.rindex("pay-info"):]
        assert block.count("<div") >= block.count("</div>"), f"{field} 不在 pay-info 區塊裡"
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert 'const payable = status === "pending" && left > 0;' in js
    assert 'querySelectorAll(".pay-info")) node.classList.toggle("d-none", !payable)' in js


def test_app_js_auth_401_and_stale_token_handling():
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "err.status === 401 && !getToken()" not in js
    assert "err.sessionExpired" in js
    assert "getToken() === sentToken" in js
    for auth_path in ("/api/login", "/api/register", "/api/password-forgot", "/api/password-reset"):
        assert re.search(rf'api\(\s*"{re.escape(auth_path)}"[^;]*\bauth:\s*false\b', js, re.S), auth_path


def test_tables_with_fixed_content_survive_logout():
    """登出會清空所有表格（不留前一個人的資料）；寫死的說明表要標 data-fixed，否則登入後是空的。"""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    bodies = re.findall(r"<tbody([^>]*)>(.*?)</tbody>", html, re.S)
    assert bodies
    for attributes, content in bodies:
        assert ("data-fixed" in attributes) == bool(content.strip()), attributes
    assert "tbody:not([data-fixed])" in (STATIC_DIR / "app.js").read_text(encoding="utf-8")
