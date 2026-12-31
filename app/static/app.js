// AI 模型轉發站 — 使用者網頁
//
// 安全規則（朋友會來攻擊，請維持）：
// 1. 伺服器回來的資料一律用 textContent 放進頁面，不用 innerHTML。
//    不然有人把 <script> 塞進 key 名稱之類的欄位，就能在別人的瀏覽器裡執行程式（XSS）。
// 2. 不寫 inline script／onclick：伺服器的 CSP 標頭只允許執行 /app.js 和鎖定版本的 CDN 檔案。
"use strict";

const TOKEN_KEY = "relay.session";
const POLL_MS = 10000;

// ---------------------------------------------------------------- 小工具

function $(id) {
  return document.getElementById(id);
}

/** 建立元素。children 裡的字串會變成純文字節點（不會被當成 HTML）。 */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

let memoryToken;
function getToken() {
  if (memoryToken !== undefined) return memoryToken;
  try { return sessionStorage.getItem(TOKEN_KEY); } catch { return null; }
}

function setToken(token) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
    memoryToken = undefined;
  } catch {
    memoryToken = token; // 瀏覽器禁止儲存時只保留到頁面關閉或重新整理
  }
}

/** API 回傳的時間是 UTC（結尾 Z），這裡轉成瀏覽器所在時區顯示。 */
function fmtTime(iso) {
  if (!iso) return "-";
  return new Date(iso).toLocaleString("zh-TW", { hour12: false });
}

function errorText(data, status) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return "輸入格式錯誤：" + detail.map((d) => d.msg).join("；");
  if (data && data.error && data.error.message) return data.error.message;
  return `請求失敗（HTTP ${status}）`;
}

class ApiError extends Error {
  constructor(message, status, { sessionExpired = false } = {}) {
    super(message);
    this.status = status;
    this.sessionExpired = sessionExpired;
  }
}

async function api(path, { method = "GET", body, auth = true } = {}) {
  const headers = {};
  const sentToken = auth ? getToken() : null;
  if (sentToken) headers.Authorization = "Bearer " + sentToken;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let resp;
  try {
    resp = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new ApiError("連不到伺服器，請確認網路", 0);
  }
  const data = resp.status === 204 ? null : await resp.json().catch(() => null);
  // 登出或換人後，即使舊請求成功，也不能把舊帳號的資料寫回畫面。
  if (sentToken && (getToken() !== sentToken || resetToken())) {
    throw new ApiError("登入狀態已變更", resp.status, { sessionExpired: true });
  }
  if (!resp.ok) {
    if (resp.status === 401 && sentToken) {
      // 登入過期：只在目前仍是同一組 token 時才清掉回登入頁，避免遲到的舊請求覆蓋剛登入的新狀態
      if (getToken() === sentToken) {
        setToken(null);
        route();
      }
      throw new ApiError(errorText(data, resp.status), resp.status, { sessionExpired: true });
    }
    throw new ApiError(errorText(data, resp.status), resp.status);
  }
  return data;
}

function showAlert(message, type = "danger") {
  const box = el("div", { class: `alert alert-${type} alert-dismissible fade show`, role: "alert" },
    message,
    el("button", { type: "button", class: "btn-close", "data-bs-dismiss": "alert", "aria-label": "關閉" }));
  $("alerts").append(box);
  if (type === "success") setTimeout(() => bootstrap.Alert.getOrCreateInstance(box).close(), 5000);
}

function clearAlerts() {
  $("alerts").replaceChildren();
}

/** 包住非同步動作：失敗時顯示錯誤訊息，而不是默默沒反應。 */
async function guarded(fn) {
  try {
    await fn();
  } catch (err) {
    // 已登入狀態過期時會直接導回登入頁，不額外跳錯誤；登入帳密錯誤（sessionExpired = false）要顯示錯誤
    if (err instanceof ApiError && err.sessionExpired) return;
    showAlert(err.message || String(err));
  }
}

function submitOnce(form, fn) {
  const button = form.querySelector('button[type="submit"]');
  if (button.disabled) return;
  button.disabled = true;
  guarded(fn).finally(() => { button.disabled = false; });
}

function badge(text, color) {
  return el("span", { class: `badge text-bg-${color}` }, text);
}

function emptyRow(tbody, cols, text) {
  tbody.replaceChildren(el("tr", {}, el("td", { colspan: cols, class: "text-center text-body-secondary" }, text)));
}

// 狀態碼 → 中文與顏色
const USAGE_STATUS = {
  ok: ["成功", "success"],
  pending: ["進行中", "info"],
  upstream_unreachable: ["上游連不到（不收費）", "secondary"],
  upstream_error: ["上游錯誤（不收費）", "secondary"],
  upstream_timeout: ["上游逾時，保留預扣", "warning"],
  upstream_broken: ["上游中途斷線", "warning"],
  bad_upstream_response: ["上游回應異常", "warning"],
  upstream_error_body: ["上游回傳錯誤內容", "warning"],
  no_usage: ["上游沒給用量", "warning"],
  interrupted: ["中途中斷", "warning"],
  abandoned: ["伺服器重啟時未完成", "warning"],
  over_hold: ["實際費用超過預扣", "warning"],
  error: ["錯誤", "danger"],
  reviewed: ["站長已確認", "secondary"],
  refunded: ["已退費", "success"],
};
const USAGE_AWAITING_VERIFICATION = new Set([
  "upstream_timeout",
  "no_usage",
  "abandoned",
  "interrupted",
  "upstream_broken",
  "bad_upstream_response",
  "upstream_error_body",
  "error",
  "over_hold",
]);
const DEPOSIT_STATUS = {
  pending: ["待付款", "warning"],
  paid: ["已入帳", "success"],
  expired: ["已過期", "secondary"],
};
const LEDGER_KIND = {
  hold: "預扣",
  settle: "結算退回差額",
  refund: "對帳退款",
  deposit: "儲值",
  deposit_manual: "人工入帳",
  deposit_bank: "銀行轉帳儲值",
  adjust: "站長調整",
  referral: "邀請回饋",
  referral_reverse: "追回邀請回饋",
};

function statusBadge(map, status) {
  const [text, color] = map[status] || [status, "secondary"];
  return badge(text, color);
}

function usageStatusBadge(status) {
  const [label, color] = USAGE_STATUS[status] || [status, "secondary"];
  const text = USAGE_AWAITING_VERIFICATION.has(status) ? `${label}（待站長確認）` : label;
  return badge(text, color);
}

// ---------------------------------------------------------------- 複製按鈕

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy-from]");
  if (!button) return;
  const source = $(button.dataset.copyFrom);
  const text = "value" in source && source.tagName === "INPUT" ? source.value : source.textContent;
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    showAlert("瀏覽器不允許自動複製，請手動選取複製");
    return;
  }
  const original = button.textContent;
  button.textContent = "已複製";
  setTimeout(() => { button.textContent = original; }, 1500);
});

// ---------------------------------------------------------------- 登入／註冊

// 開了兩步驟驗證的帳號：密碼對了之後伺服器給一張短效的待驗證憑證（只放在記憶體，不存進瀏覽器）
let mfaToken = null;

function showMfa(token) {
  mfaToken = token;
  $("mfa-form").reset();
  $("auth-card").classList.toggle("d-none", Boolean(token));
  $("mfa-card").classList.toggle("d-none", !token);
  $("forgot-card").classList.add("d-none");
  if (token) $("mfa-code").focus();
}

function finishLogin(token) {
  if (!token) throw new Error("登入回應不完整，請重新登入");
  $("tab-login").reset();
  $("tab-register").reset();
  $("forgot-form").reset();
  $("forgot-card").classList.add("d-none");
  setToken(token);
  clearAlerts();
  if (!location.hash || location.hash === "#") location.hash = "#overview";
  else route();
}

$("tab-login").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    const data = await api("/api/login", {
      method: "POST",
      body: { email: form.email.value, password: form.password.value },
      auth: false,
    });
    form.password.value = "";
    if (resetToken() || getToken() || !form.classList.contains("active")) return;
    if (data.mfa_required) {
      showMfa(data.mfa_token);
      return;
    }
    remindTotp = true;  // 只用密碼就能登入 = 還沒開兩步驟驗證
    finishLogin(data.token);
  });
});

// 首次登入時建議開啟兩步驟驗證。每個帳號在同一個瀏覽器只提醒一次，記在 localStorage，不送到伺服器
let remindTotp = false;

function showTotpReminder(userId) {
  remindTotp = false;
  const key = "totp_reminded_" + userId;
  try {
    if (localStorage.getItem(key)) return;
    localStorage.setItem(key, "1");
  } catch { /* 瀏覽器禁止儲存：下次登入會再提醒 */ }
  if (currentView() === "security") return;  // 已經在設定頁，不用再提醒
  bootstrap.Modal.getOrCreateInstance($("totp-remind-modal")).show();
}

$("totp-remind-go").addEventListener("click", () => {
  bootstrap.Modal.getInstance($("totp-remind-modal"))?.hide();
  location.hash = "#security";
});

$("mfa-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  const challenge = mfaToken;
  if (!challenge) return;
  submitOnce(form, async () => {
    let data;
    try {
      data = await api("/api/login/2fa", {
        method: "POST",
        body: { mfa_token: challenge, code: form.code.value },
        auth: false,
      });
    } catch (err) {
      if (mfaToken !== challenge) return;
      if (err.status === 401 || err.status === 429) showMfa(null);
      throw err;
    } finally {
      if (mfaToken === challenge) form.reset();
    }
    if (mfaToken !== challenge) return;
    showMfa(null);
    finishLogin(data.token);
  });
});

$("mfa-cancel").addEventListener("click", () => {
  showMfa(null);
  $("tab-login").reset();
  clearAlerts();
  $("login-email").focus();
});

for (const id of ["tab-login", "tab-register"]) {
  const form = $(id);
  document.querySelector(`[data-bs-target="#${id}"]`).addEventListener("hide.bs.tab", () => {
    form.password.value = "";
    $("forgot-card").classList.add("d-none");
  });
}

// 折扣百分比 → 「98 折」「9 折」
const zhe = (percent) => `${String(100 - Number(percent)).replace(/^(\d)0$/, "$1")} 折`;

// 註冊頁的優惠說明：比例由後台設定，抓不到就不顯示，不影響註冊
fetch("/api/referral/offer").then((r) => (r.ok ? r.json() : null)).then((offer) => {
  if (offer && Number(offer.discount_percent) > 0) {
    $("reg-offer").textContent = `填邀請碼，每次消費享 ${zhe(offer.discount_percent)}。`;
  }
}).catch(() => {});

$("tab-register").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    await api("/api/register", {
      method: "POST",
      body: { email: form.email.value, password: form.password.value, invite_code: form.invite_code.value },
      auth: false,
    });
    if (resetToken() || getToken() || !form.classList.contains("active")) return;
    $("login-email").value = form.email.value;
    form.reset();
    bootstrap.Tab.getOrCreateInstance(document.querySelector('[data-bs-target="#tab-login"]')).show();
    showAlert("註冊成功，請登入", "success");
  });
});

$("forgot-toggle").addEventListener("click", () => {
  $("forgot-card").classList.toggle("d-none");
  $("forgot-email").value = $("login-email").value;
});

$("forgot-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    await api("/api/password-forgot", { method: "POST", body: { email: form.email.value }, auth: false });
    if (resetToken() || getToken()) return;
    form.reset();
    $("forgot-card").classList.add("d-none");
    clearAlerts();
    // 不管這個 email 有沒有註冊，都顯示一樣的訊息（伺服器也一樣），避免被拿來查誰註冊過
    showAlert("如果這個 email 有註冊，重設密碼的信已經寄出。請在 30 分鐘內打開信裡的連結；"
      + "收件匣找不到的話，也看看垃圾信件匣。", "info");
  });
});

$("logout-btn").addEventListener("click", () => {
  const token = getToken();
  guarded(async () => {
    try { await api("/api/logout", { method: "POST" }); } finally {
      if (token === getToken()) {
        setToken(null);
        history.replaceState(null, "", location.pathname);
        route();
      }
    }
  });
});

// ---------------------------------------------------------------- 共用：帳號資訊

async function refreshMe() {
  const me = await api("/api/me");
  $("nav-email").textContent = me.email;
  $("nav-balance").textContent = "$" + me.balance_usd;
  $("nav-balance").className = "badge fs-6 " + (me.balance_micro > 0 ? "text-bg-success" : "text-bg-danger");
  const [whole, cents] = me.balance_usd.split(".");  // 小數字級較小，整數一眼看得到
  $("overview-balance").replaceChildren(whole, cents ? el("span", { class: "cents" }, "." + cents) : "");
  return me;
}

// ---------------------------------------------------------------- 總覽

async function loadOverview() {
  $("api-base").textContent = location.origin + "/v1";
  const rows = await api("/api/usage?limit=5");
  const tbody = $("overview-usage");
  if (!rows.length) return emptyRow(tbody, 5, "還沒有任何請求");
  tbody.replaceChildren(...rows.map((u) => el("tr", {},
    el("td", {}, fmtTime(u.created_at)),
    el("td", {}, u.model),
    el("td", {}, usageStatusBadge(u.status)),
    el("td", { class: "text-end" }, `${u.prompt_tokens ?? "-"} / ${u.completion_tokens ?? "-"}`),
    el("td", { class: "text-end font-monospace" }, u.cost_usd),
  )));
}

// ---------------------------------------------------------------- 模型與價格

const MODEL_KINDS = { chat: "對話", embedding: "embeddings", image: "產生圖片", speech: "文字轉語音" };

async function loadModels() {
  const [rows, referral] = await Promise.all([api("/api/models"), api("/api/referral")]);
  $("model-discount").textContent = `你已使用邀請碼，實際扣款是下表價格的 ${zhe(referral.discount_percent)}。`;
  $("model-discount").classList.toggle("d-none", !referral.discount_active);
  const tbody = $("model-list");
  // 只列出目前有開放的類型，其他收費規則先不顯示
  const available = new Set(rows.map((m) => (m.kind === "chat" && !m.tools ? "chat-only" : m.kind)));
  if (rows.some((m) => m.accepts_images)) available.add("image-input");
  for (const row of $("price-rules").querySelectorAll("[data-kind]")) row.classList.toggle("d-none", !available.has(row.dataset.kind));
  if (!rows.length) return emptyRow(tbody, 8, "站長還沒開放任何模型");
  const short = (usd) => String(usd).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, ""); // 0.120000 → 0.12
  const price = (v, unit = "") => el("td", { class: "text-end font-monospace" }, v == null ? "—" : short(v) + unit);
  tbody.replaceChildren(...rows.map((m) => {
    const chat = m.kind === "chat";
    return el("tr", {},
      el("td", {}, el("code", {}, m.name)),
      el("td", {}, MODEL_KINDS[m.kind] || m.kind),
      // 輸入欄：對話、embeddings 是每 100 萬 tokens；語音是每 100 萬字元；圖片是每張
      m.kind === "image" ? price(m.image_price_usd, " / 張") : price(m.input_price_usd, m.kind === "speech" ? " / 百萬字元" : ""),
      price(m.cached_input_price_usd),
      price(m.output_price_usd),
      el("td", { class: "text-end" }, chat ? m.max_output_tokens.toLocaleString() : "—"),
      el("td", {}, !chat ? "—" : m.accepts_images ? badge("可以", "success") : badge("不接受", "secondary")),
      el("td", {}, !chat ? "—" : m.tools ? badge("可以", "success") : badge("純聊天", "warning")),
    );
  }));
}

// ---------------------------------------------------------------- 工具設定（OpenCode、Hermes Agent、Codex、Claude Code）

let setupModels = [];
let setupRequest = 0;

function psQuote(value) {
  return `'${String(value).replaceAll("'", "''")}'`;
}

function psReadKeyLines(varName = "$k", plainVar = "$apiKey") {
  return [
    `  ${varName} = Read-Host '請貼上本站 API Key（輸入會隱藏，不寫入歷史）' -AsSecureString`,
    `  $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR(${varName})`,
    `  try { ${plainVar} = [Runtime.InteropServices.Marshal]::PtrToStringAuto($ptr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }`,
    `  if (-not ${plainVar}) { throw '未輸入 API Key，已取消（未修改任何檔案）。' }`,
  ];
}

function psWriteUtf8NoBom(pathExpr, contentExpr) {
  return `[IO.File]::WriteAllText(${pathExpr}, ${contentExpr}, (New-Object Text.UTF8Encoding($false)))`;
}

// OpenCode 不認得自訂模型時會套通用的 low／medium／high；知道模型真正支援哪些就明列出來
// 能收圖的模型也要標明：沒寫的話 OpenCode 會直接把圖片丟掉，不會提醒
function opencodeModel(model, efforts, images) {
  return {
    name: model,
    ...(efforts?.length ? { variants: Object.fromEntries(efforts.map((e) => [e, { reasoningEffort: e }])) } : {}),
    ...(images ? { modalities: { input: ["text", "image"], output: ["text"] } } : {}),
  };
}

function opencodeProvider(model, efforts, images) {
  return {
    tokenrelay: {
      npm: "@ai-sdk/openai-compatible",
      name: "Token Relay",
      options: {
        baseURL: location.origin + "/v1",
        apiKey: "{env:RELAY_API_KEY}",
      },
      models: {
        [model]: opencodeModel(model, efforts, images),
      },
    },
  };
}

function opencodeConfig(model, efforts, images) {
  return JSON.stringify({ $schema: "https://opencode.ai/config.json", provider: opencodeProvider(model, efforts, images) }, null, 2);
}

function opencodeInstallScript(model, efforts, images) {
  return [
    "& {",
    "  $ErrorActionPreference = 'Stop'",
    ...psReadKeyLines(),
    "  $dir = Join-Path $env:USERPROFILE '.config\\opencode'",
    "  New-Item -ItemType Directory -Force -Path $dir | Out-Null",
    "  $jsonc = Join-Path $dir 'opencode.jsonc'",
    "  $file = if (Test-Path $jsonc) { $jsonc } else { Join-Path $dir 'opencode.json' }",
    "  if (Test-Path $file) {",
    "    $raw = [IO.File]::ReadAllText($file, [Text.Encoding]::UTF8)",
    "    $clean = [regex]::Replace($raw, '(?m)^\\s*//.*$', '')",
    "    try { $cfg = $clean | ConvertFrom-Json } catch { throw \"無法自動解析 $file（可能含行尾註解或尾逗號），未修改任何檔案，請展開下方手動設定。\" }",
    "  } else {",
    "    $cfg = [PSCustomObject]@{ '$schema' = 'https://opencode.ai/config.json' }",
    "  }",
    "  if (-not $cfg.PSObject.Properties['provider'] -or -not $cfg.provider) {",
    "    $cfg | Add-Member -NotePropertyName 'provider' -NotePropertyValue ([PSCustomObject]@{}) -Force",
    "  }",
    // 逐欄合併：之前加過的模型、自己調的選項（例如 timeout）都留著，只更新本站需要的欄位
    "  function Merge-Setting($target, $values) {",
    "    foreach ($p in $values.PSObject.Properties) {",
    "      $old = $target.PSObject.Properties[$p.Name]",
    "      $object = [Management.Automation.PSCustomObject]",
    "      if ($old -and $old.Value -is $object -and $p.Value -is $object) { Merge-Setting $old.Value $p.Value }",
    "      else { $target | Add-Member -NotePropertyName $p.Name -NotePropertyValue $p.Value -Force }",
    "    }",
    "  }",
    `  Merge-Setting $cfg.provider (${psQuote(JSON.stringify(opencodeProvider(model, efforts, images)))} | ConvertFrom-Json)`,
    // 改寫後註解會消失，所以備份檔名帶時間：重跑時不會蓋掉最初那份
    "  if (Test-Path $file) { $bak = \"$file.$(Get-Date -Format yyyyMMdd-HHmmss).bak\"; Copy-Item -LiteralPath $file -Destination $bak -Force; Write-Host \"已備份：$bak\" }",
    `  ${psWriteUtf8NoBom("$file", "($cfg | ConvertTo-Json -Depth 20) + [Environment]::NewLine")}`,
    "  [Environment]::SetEnvironmentVariable('RELAY_API_KEY', $apiKey, 'User')",
    "  $env:RELAY_API_KEY = $apiKey; $apiKey = $null",
    `  Write-Host ('完成！已更新 ' + $file + ' 並儲存使用者環境變數 RELAY_API_KEY。請重開 OpenCode 並選擇 Token Relay / ' + ${psQuote(model)} + '。') -ForegroundColor Green`,
    "}",
  ].join("\n");
}

// Hermes 預設送 medium；模型不支援時它會改送較弱的 low，但上游是把 medium 當成更強的那級，所以補上對應的預設
const hermesDefaultEffort = (efforts) => efforts?.length && !efforts.includes("medium")
  ? ["high", "xhigh", "max"].find((e) => efforts.includes(e)) : undefined;

function hermesConfig(model, efforts, images) {
  const effort = hermesDefaultEffort(efforts);
  return [
    "providers:",
    "  tokenrelay:",
    `    base_url: ${JSON.stringify(location.origin + "/v1")}`,
    '    key_env: "RELAY_API_KEY"',
    '    transport: "chat_completions"',
    ...(efforts?.length || images ? ["    models:", `      ${JSON.stringify(model)}:`] : []),
    ...(efforts?.length ? [`        reasoning_efforts: [${efforts.join(", ")}]`] : []),
    ...(images ? ["        supports_vision: true"] : []), // 沒寫的話 Hermes 會先多送一次請求把圖片轉成文字
    ...(effort ? ["agent:", "  reasoning_overrides:", `    ${JSON.stringify(model)}: ${effort}`] : []),
  ].join("\n");
}

const hermesRun = (model) => `hermes -m ${/^[\w.:/+-]+$/.test(model) ? model : psQuote(model)} --provider tokenrelay`;

function hermesInstallScript(model, efforts, images) {
  // 用 hermes 自己的指令改 config.yaml，只新增供應商，不動已經設好的預設模型
  const set = (key, value) => [
    `  hermes config set ${psQuote(key)} ${psQuote(value)} | Out-Null`,
    "  if ($LASTEXITCODE -ne 0) { throw 'hermes config set 失敗，請展開下方手動設定。' }",
  ];
  const modelKey = model.replaceAll(".", "\\."); // hermes 用「.」分階層，模型名稱裡的點要跳脫
  const effort = hermesDefaultEffort(efforts);
  const overrideKey = "agent.reasoning_overrides." + modelKey;
  return [
    "& {",
    "  $ErrorActionPreference = 'Stop'",
    "  if (-not (Get-Command hermes -ErrorAction SilentlyContinue)) { throw '找不到 hermes 指令，請先安裝 Hermes Agent 再開新視窗執行（未修改任何檔案）。' }",
    ...psReadKeyLines(),
    "  $dir = if ($env:HERMES_HOME) { $env:HERMES_HOME } else { Join-Path $env:LOCALAPPDATA 'hermes' }",
    "  New-Item -ItemType Directory -Force -Path $dir | Out-Null",
    // 備份檔名帶時間，重跑才不會蓋掉最初那份；中途失敗就用它還原
    "  $stamp = Get-Date -Format yyyyMMdd-HHmmss; $saved = @{}",
    "  foreach ($f in 'config.yaml', '.env') { $p = Join-Path $dir $f; $saved[$p] = $null; if (Test-Path $p) { $saved[$p] = \"$p.$stamp.bak\"; Copy-Item -LiteralPath $p -Destination $saved[$p] -Force; Write-Host \"已備份：$($saved[$p])\" } }",
    // 讀設定：沒設過回空字串；讀取失敗回 $null，不能當成沒設過
    "  $read = { param($key) $out = @(hermes config get $key 2>&1); $ok = $LASTEXITCODE -eq 0; if ($ok) { (@($out | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] }) -join ' ').Trim() } elseif (\"$out\" -match 'not set') { '' } else { $null } }",
    "  try {",
    "  $envFile = Join-Path $dir '.env'",
    "  $envLines = if (Test-Path $envFile) { @([IO.File]::ReadAllLines($envFile, [Text.Encoding]::UTF8)) } else { @() }",
    "  $envOut = @($envLines | Where-Object { $_ -notmatch '^\\s*RELAY_API_KEY\\s*=' }) + \"RELAY_API_KEY=$apiKey\"",
    `  ${psWriteUtf8NoBom("$envFile", "($envOut -join [Environment]::NewLine) + [Environment]::NewLine")}`,
    "  $apiKey = $null",
    ...set("providers.tokenrelay.base_url", location.origin + "/v1"),
    ...set("providers.tokenrelay.key_env", "RELAY_API_KEY"),
    ...set("providers.tokenrelay.transport", "chat_completions"),
    ...(efforts?.length ? set(`providers.tokenrelay.models.${modelKey}.reasoning_efforts`, `[${efforts.join(", ")}]`) : []),
    ...(images ? set(`providers.tokenrelay.models.${modelKey}.supports_vision`, "true") : []),
    // 全新安裝還沒選過模型時，hermes 會先跳設定精靈；只有這種情況才設成預設
    "  $ErrorActionPreference = 'Continue'; $default = & $read 'model.default'",
    "  if ($null -eq $default) { Write-Warning '讀不到 Hermes 目前的預設模型，這項先不更動。' }",
    "  if ($default -eq '') {",
    ...set("model.provider", "tokenrelay"),
    ...set("model.default", model),
    "  }",
    // 使用者自己選過的強度不動
    ...(effort ? [
      `  if ((& $read ${psQuote(overrideKey)}) -eq '' -and (& $read 'agent.reasoning_effort') -in '', 'medium') {`,
      ...set(overrideKey, effort),
      "  }",
    ] : []),
    "  } catch {",
    "    $ErrorActionPreference = 'Stop'; $reason = $_.Exception.Message",
    "    foreach ($p in @($saved.Keys)) { if ($saved[$p]) { Copy-Item -LiteralPath $saved[$p] -Destination $p -Force } elseif (Test-Path $p) { Remove-Item -LiteralPath $p -Force } }",
    "    throw \"$reason（已還原成執行前的設定）\"",
    "  }",
    `  Write-Host ('完成！已更新 ' + $dir + ' 的 config.yaml 與 .env。請執行 ' + ${psQuote(hermesRun(model))}) -ForegroundColor Green`,
    "}",
  ].join("\n");
}

function codexConfig(model, efforts) {
  // TOML 的字串跟 JSON 字串寫法相容，直接用 JSON.stringify 處理引號
  return [
    `model = ${JSON.stringify(model)}`,
    'model_provider = "relay"',
    'web_search = "disabled"',
    // 不寫的話會沿用主設定裡給 GPT 用的強度，例如 persistent 會變成完全不思考
    ...(efforts?.includes("high") ? ['model_reasoning_effort = "high"'] : []),
    "",
    "[model_providers.relay]",
    'name = "AI 模型轉發站"',
    `base_url = ${JSON.stringify(location.origin + "/v1")}`,
    // 跟 OpenCode 用不同的名稱：共用的話，後設定的那把會連另一個工具的扣款帳號一起換掉
    'env_key = "RELAY_CODEX_API_KEY"',
    'wire_api = "responses"',
  ].join("\n");
}

function codexInstallScript(model, efforts) {
  // 只寫獨立的 profile 檔，不碰 config.toml：使用者原本的 ChatGPT 登入和 GPT 模型才不會受影響
  return [
    "& {",
    "  $ErrorActionPreference = 'Stop'",
    ...psReadKeyLines(),
    "  $dir = Join-Path $env:USERPROFILE '.codex'",
    "  New-Item -ItemType Directory -Force -Path $dir | Out-Null",
    "  $file = Join-Path $dir 'relay.config.toml'",
    `  $out = @(${codexConfig(model, efforts).split("\n").map(psQuote).join(", ")})`,
    "  if (Test-Path $file) { $bak = \"$file.$(Get-Date -Format yyyyMMdd-HHmmss).bak\"; Copy-Item -LiteralPath $file -Destination $bak -Force; Write-Host \"已備份：$bak\" }",
    `  ${psWriteUtf8NoBom("$file", "($out -join [Environment]::NewLine) + [Environment]::NewLine")}`,
    "  [Environment]::SetEnvironmentVariable('RELAY_CODEX_API_KEY', $apiKey, 'User')",
    "  $env:RELAY_CODEX_API_KEY = $apiKey; $apiKey = $null",
    "  Write-Host \"完成！已建立 $file 並儲存使用者環境變數 RELAY_CODEX_API_KEY。請開新視窗執行 codex --profile relay。\" -ForegroundColor Green",
    "}",
  ].join("\n");
}

function claudeConfig(model, token = "貼上本站金鑰") {
  return JSON.stringify({
    env: {
      ANTHROPIC_BASE_URL: location.origin, // Claude Code 會自己接 /v1/messages
      ANTHROPIC_AUTH_TOKEN: token,
      ANTHROPIC_MODEL: model,
      ANTHROPIC_DEFAULT_OPUS_MODEL: model,
      ANTHROPIC_DEFAULT_SONNET_MODEL: model,
      ANTHROPIC_DEFAULT_HAIKU_MODEL: model,
      CLAUDE_CODE_SUBAGENT_MODEL: model,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
      // 「工具搜尋」要 Anthropic 官方的功能（defer_loading），本站會拒絕，Claude Code 被拒幾次才改送完整工具清單；
      // 直接關掉就一開始送完整清單
      ENABLE_TOOL_SEARCH: "false",
    },
  }, null, 2);
}

function claudeInstallScript(model) {
  // 寫成獨立檔案，用 --settings 指定才套用。金鑰也放在這個檔案：設成全域環境變數的話，
  // 直接執行 claude 會改用這把金鑰，蓋掉使用者原本的 Claude 登入
  const lines = claudeConfig(model, "__RELAY_KEY__").split("\n").map(psQuote).join(", ");
  return [
    "& {",
    "  $ErrorActionPreference = 'Stop'",
    ...psReadKeyLines(),
    "  $dir = Join-Path $env:USERPROFILE '.claude'",
    "  New-Item -ItemType Directory -Force -Path $dir | Out-Null",
    "  $file = Join-Path $dir 'relay-settings.json'",
    `  $out = (@(${lines}) -join [Environment]::NewLine).Replace('"__RELAY_KEY__"', (ConvertTo-Json $apiKey))`,
    `  ${psWriteUtf8NoBom("$file", "$out + [Environment]::NewLine")}`,
    "  $apiKey = $null; $out = $null",
    "  Write-Host \"完成！已建立 $file。請執行 claude --settings `\"$file`\"\" -ForegroundColor Green",
    "}",
  ].join("\n");
}

function renderSetup(status = "") {
  const select = $("setup-model");
  const local = location.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  const safeOrigin = location.protocol === "https:" || local;
  const model = safeOrigin && setupModels.find((m) => m.name === select.value);
  const codex = model?.tools && model.responses;
  const claude = model?.tools && model.messages;
  select.disabled = !safeOrigin || !setupModels.length;
  if (!status && !safeOrigin) status = "此連線未加密。請改用本站 HTTPS 網址或本機回送位址，再設定金鑰。";
  $("setup-model-note").textContent = status || (!model ? "目前沒有可用的對話模型。"
    : model.tools ? "" : "這是純聊天模型，請關閉工具的代理模式與工具呼叫。");
  $("setup-examples").classList.toggle("d-none", !model);
  $("setup-base").textContent = model ? location.origin + "/v1" : "";
  $("setup-model-name").textContent = model?.name || "";
  const checkUrl = location.origin.replaceAll("'", "''") + "/v1/models";
  $("setup-check").textContent = model
    ? `$k = Read-Host '本站 API Key' -AsSecureString; $p = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($k); try { Invoke-RestMethod -Method Get -Uri '${checkUrl}' -MaximumRedirection 0 -Headers @{ Authorization = "Bearer $([Runtime.InteropServices.Marshal]::PtrToStringAuto($p))" } } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($p); $k = $null }`
    : "";
  $("setup-chat").textContent = model ? JSON.stringify({
    model: model.name, messages: [{ role: "user", content: "你好" }], max_tokens: 16,
  }, null, 2) : "";
  $("setup-opencode-cmd").textContent = model ? opencodeInstallScript(model.name, model.efforts, model.accepts_images) : "";
  $("setup-opencode").textContent = model ? opencodeConfig(model.name, model.efforts, model.accepts_images) : "";
  $("setup-hermes-cmd").textContent = model ? hermesInstallScript(model.name, model.efforts, model.accepts_images) : "";
  $("setup-hermes").textContent = model ? hermesConfig(model.name, model.efforts, model.accepts_images) : "";
  $("setup-hermes-run").textContent = model ? hermesRun(model.name) : "";
  $("setup-codex-cmd").textContent = codex ? codexInstallScript(model.name, model.efforts) : "";
  $("setup-codex").textContent = codex ? codexConfig(model.name, model.efforts) : "";
  $("setup-claude-cmd").textContent = claude ? claudeInstallScript(model.name) : "";
  $("setup-claude").textContent = claude ? claudeConfig(model.name) : "";
  for (const [id, supported, format] of [["codex", codex, "Responses"], ["claude", claude, "Messages"]]) {
    $("setup-" + id + "-steps").classList.toggle("d-none", !supported);
    const warning = $("setup-" + id + "-unsupported");
    warning.classList.toggle("d-none", !model || !!supported);
    document.querySelector(`[data-bs-target="#setup-pane-${id}"]`).classList.toggle("unsupported", !supported);
    warning.textContent = model?.tools ? `此模型未開放 ${format} 格式，請換一個模型。` : "此工具需要工具呼叫，純聊天模型不支援。";
  }
  for (const button of $("setup-examples").querySelectorAll("[data-copy-from]")) {
    button.disabled = !$(button.dataset.copyFrom).textContent;
  }
}

async function loadSetup() {
  const request = ++setupRequest;
  const select = $("setup-model");
  const previous = select.value;
  let status = "";
  setupModels = [];
  select.replaceChildren();
  renderSetup("正在載入模型清單…");
  try {
    // 思考程度來自外部網站：最多等 3 秒就先顯示，晚到再補上；抓不到就不寫，工具會用自己的預設
    const loadingEfforts = api("/api/model-efforts").catch(() => ({}));
    const [rows, efforts] = await Promise.all([api("/api/models"),
      Promise.race([loadingEfforts, new Promise((resolve) => setTimeout(resolve, 3000))])]);
    if (request !== setupRequest) return;
    setupModels = rows.filter((m) => m.kind === "chat" && typeof m.name === "string" && m.name.trim())
      .map((m) => ({ ...m, efforts: efforts?.[m.name] }));
    if (!efforts) {
      status = "正在載入思考程度，指令稍後會自動更新…";
      loadingEfforts.then((late) => {
        if (request !== setupRequest) return;
        setupModels = setupModels.map((m) => ({ ...m, efforts: late[m.name] }));
        renderSetup();
      });
    }
  } catch (err) {
    if (request !== setupRequest) return;
    renderSetup("模型清單載入失敗，請重新整理後再試。");
    throw err;
  }
  select.replaceChildren(...setupModels.map((m) => el("option", { value: m.name }, m.name)));
  // 預設選第一個兩種工具都能用的模型
  const preferred = setupModels.find((m) => m.name === previous) || setupModels.find((m) => m.tools && m.responses && m.messages)
    || setupModels[0];
  if (preferred) select.value = preferred.name;
  renderSetup(status);
}

$("setup-model").addEventListener("change", () => renderSetup());
// 路由會先等帳號資料回來才呼叫 loadSetup，這段期間也不能露出上次的範例。
window.addEventListener("hashchange", () => {
  if (location.hash !== "#setup") return;
  setupRequest++;
  setupModels = [];
  renderSetup("等待載入模型清單，若連線失敗請重新整理。");
});

// ---------------------------------------------------------------- 用量紀錄、帳本

async function loadUsage() {
  const rows = await api("/api/usage?limit=200");
  const tbody = $("usage-list");
  if (!rows.length) return emptyRow(tbody, 8, "還沒有任何請求");
  tbody.replaceChildren(...rows.map((u) => el("tr", {},
    el("td", {}, fmtTime(u.created_at)),
    el("td", {}, u.model),
    el("td", {}, u.stream ? "是" : "否"),
    el("td", {}, usageStatusBadge(u.status)),
    el("td", { class: "text-end" }, u.prompt_tokens ?? "-"),
    el("td", { class: "text-end" }, u.completion_tokens ?? "-"),
    el("td", { class: "text-end font-monospace" }, u.hold_usd),
    el("td", { class: "text-end font-monospace" }, u.cost_usd),
  )));
}

async function loadLedger() {
  const rows = await api("/api/ledger?limit=200");
  const tbody = $("ledger-list");
  if (!rows.length) return emptyRow(tbody, 4, "還沒有任何餘額變動");
  tbody.replaceChildren(...rows.map((e) => el("tr", {},
    el("td", {}, fmtTime(e.created_at)),
    el("td", {}, LEDGER_KIND[e.kind] || e.kind),
    el("td", { class: "text-end font-monospace " + (e.amount_usd.startsWith("-") ? "text-danger" : "text-success") },
      e.amount_usd),
    el("td", { class: "small text-body-secondary" }, e.ref ?? ""),
  )));
}

// ---------------------------------------------------------------- 邀請回饋

async function loadReferral() {
  const token = getToken();
  $("ref-details").classList.add("d-none");
  $("ref-status").classList.remove("d-none");
  $("ref-status").textContent = "正在取得邀請碼…";
  $("ref-code").value = "";
  let data;
  try {
    data = await api("/api/referral");
  } catch (err) {
    if (getToken() === token) $("ref-status").textContent = "無法取得邀請資料，請重新整理。";
    throw err;
  }
  if (getToken() !== token) return;
  const messages = [];
  if (!data.code_active) messages.push("此邀請碼已停用，新註冊與回饋都已暫停，請聯絡站長。");
  else if (!data.registration_open) messages.push("目前暫停新帳號註冊。");
  if (data.rate_percent === "0") messages.push("新請求暫停發放回饋。");
  $("ref-status").textContent = messages.join(" ");
  $("ref-status").classList.toggle("d-none", !messages.length);
  $("ref-details").classList.remove("d-none");
  $("ref-copy").disabled = !data.registration_open || !data.code_active;
  $("ref-code").value = data.code;
  $("ref-rate").textContent = data.rate_percent;
  const offer = Number(data.discount_percent) > 0 ? zhe(data.discount_percent) : "原價";
  $("ref-discount").textContent = offer;
  $("ref-my-discount").textContent = `你已使用邀請碼，每次消費享 ${offer}，扣款時直接折抵。`;
  $("ref-my-discount").classList.toggle("d-none", !data.discount_active);
  $("ref-backfill-offer").textContent = offer;
  $("ref-backfill-until").textContent = data.backfill_until ? fmtTime(data.backfill_until) : "";
  $("ref-backfill").classList.toggle("d-none", !data.backfill_until);
  $("ref-invited").textContent = data.invited;
  $("ref-earned").textContent = "$" + data.earned_usd;
  $("ref-month").textContent = "$" + data.this_month_usd;
  $("ref-cap").textContent = data.monthly_cap_usd ? `／上限 $${data.monthly_cap_usd}` : "";
  const tbody = $("referral-list");
  if (!data.commissions.length) return emptyRow(tbody, 3, "尚無回饋入帳");
  tbody.replaceChildren(...data.commissions.map((c) => el("tr", {},
    el("td", {}, fmtTime(c.created_at)),
    el("td", { class: "text-end" }, c.rate_percent + "%"),
    el("td", { class: "text-end font-monospace " + (c.amount_usd.startsWith("-") ? "text-danger" : "text-success") },
      c.amount_usd),
  )));
}

$("ref-backfill").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    await api("/api/referral/inviter", { method: "POST", body: { invite_code: form.invite_code.value } });
    form.reset();
    showAlert("已補填邀請碼，從下一次請求開始享折扣。", "success");
    await loadReferral();
  });
});

// ---------------------------------------------------------------- API Key

async function loadKeys() {
  const rows = await api("/api/keys");
  const tbody = $("key-list");
  if (!rows.length) return emptyRow(tbody, 5, "還沒有 key，先建立一把");
  tbody.replaceChildren(...rows.map((k) => el("tr", {},
    el("td", {}, k.name),
    el("td", {}, el("code", {}, k.key_prefix)),
    el("td", {}, k.is_active ? badge("使用中", "success") : badge("已停用", "secondary")),
    el("td", {}, fmtTime(k.created_at)),
    el("td", { class: "text-end" }, k.is_active
      ? el("button", { class: "btn btn-outline-danger btn-sm", type: "button", onclick: () => revokeKey(k) }, "停用")
      : null),
  )));
}

function revokeKey(key) {
  if (!confirm(`確定要停用「${key.name}」（${key.key_prefix}）？停用後無法恢復，用這把 key 的工具會立刻失效。`)) return;
  guarded(async () => {
    await api(`/api/keys/${key.id}`, { method: "DELETE" });
    showAlert("已停用", "success");
    await loadKeys();
  });
}

$("key-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    const data = await api("/api/keys", { method: "POST", body: { name: form.name.value.trim() || "default" } });
    form.reset();
    $("new-key-value").value = data.key;
    bootstrap.Modal.getOrCreateInstance($("new-key-modal")).show();
    await loadKeys();
  });
});

// 關掉視窗後把 key 從頁面上清掉，避免留在畫面上被看到
$("new-key-modal").addEventListener("hidden.bs.modal", () => { $("new-key-value").value = ""; });

// ---------------------------------------------------------------- 儲值

let depositOptions = null;
let currentOrder = null;
let pollTimer = null;
let countdownTimer = null;

/** 參考匯率只是輔助資訊：抓不到就不顯示，不能影響儲值。 */
async function loadExchangeRate() {
  let rate = null;
  try {
    rate = (await api("/api/exchange-rate")).rate;
  } catch { /* 不顯示就好 */ }
  $("fx-rate").classList.toggle("d-none", !rate);
  if (!rate) return;
  $("fx-value").textContent = rate.usd_twd;
  $("fx-buy").textContent = rate.buy;
  $("fx-sell").textContent = rate.sell;
  $("fx-period").textContent = ratePeriod(rate.start, rate.end);
}

function ratePeriod(start, end) {
  return `${start.replaceAll("-", "/")}～${end.replaceAll("-", "/")}`;
}

// ---- 銀行轉帳 ----

const BANK_STATUS = {
  pending: ["待確認", "warning"],
  approved: ["已入帳", "success"],
  rejected: ["已退回", "secondary"],
};
let bankOptions = null;
let bankPending = new Set();
let bankTimer = null;

async function loadBank() {
  $("bank-main")?.classList.add("d-none");
  clearInterval(bankTimer);
  try {
    bankOptions = await api("/api/bank-topups/options");
  } catch (err) {
    if (err.status !== 404 || err.sessionExpired) throw err;
    bankOptions = null;
  }
  const rows = bankOptions ? await api("/api/bank-topups") : [];
  const visible = bankOptions?.enabled || bankOptions?.message || rows.length > 0;
  $("tab-btn-bank").parentElement.classList.toggle("d-none", !visible);
  if (!visible) return bootstrap.Tab.getOrCreateInstance($("tab-btn-crypto")).show();
  renderBankList(rows);
  $("bank-main").classList.remove("d-none");
  if (!bankOptions.enabled) return;
  $("bank-name").textContent = bankOptions.bank_name;
  $("bank-account").textContent = bankOptions.account_number;
  $("bank-holder").textContent = bankOptions.account_name;
  $("bank-rate").textContent = bankOptions.twd_per_usd;
  $("bank-rate-period").textContent = ratePeriod(bankOptions.rate_start, bankOptions.rate_end);
  const amount = $("bank-amount");
  amount.min = bankOptions.min_twd;
  amount.max = bankOptions.max_twd;
  renderBankPreview();
}

function renderBankPreview() {
  if (!bankOptions?.enabled) return;
  const twd = Number($("bank-amount").value);
  $("bank-preview").textContent = twd > 0
    ? `約入帳 ${(twd / Number(bankOptions.twd_per_usd)).toFixed(2)} 美元`
    : `${bankOptions.min_twd} ~ ${bankOptions.max_twd} 元，不含手續費`;
}

async function refreshBankList() {
  renderBankList(await api("/api/bank-topups"));
}

function renderBankList(rows) {
  if (rows.some((r) => r.status === "approved" && bankPending.has(r.id))) {
    showAlert("轉帳已確認，額度已入帳", "success");
    guarded(refreshMe);
  }
  bankPending = new Set(rows.filter((r) => r.status === "pending").map((r) => r.id));
  const { enabled, message, min_twd, max_twd, max_pending } = bankOptions;
  const full = bankPending.size >= max_pending;
  $("bank-payment").classList.toggle("d-none", !enabled || full);
  const notice = !enabled ? (message ? `${message}。` : "銀行轉帳已停用，仍可查詢紀錄。")
    : full ? `已達 ${max_pending} 筆待審上限，請等候審核，暫勿轉帳。`
    : `每筆新台幣 ${min_twd}～${max_twd} 元，最多 ${max_pending} 筆待審。若金額和轉出帳號末五碼都與待審紀錄相同，請等審核完成再轉帳。`;
  $("bank-notice").textContent = notice + " 若已付款但無法回報，請聯繫站長，勿重複匯款。";
  clearInterval(bankTimer);
  // 有待確認的才定期查；離開儲值頁就停
  if (bankPending.size) {
    bankTimer = setInterval(() => {
      if (currentView() !== "deposit") return clearInterval(bankTimer);
      guarded(refreshBankList);
    }, POLL_MS);
  }
  const tbody = $("bank-list");
  if (!rows.length) return emptyRow(tbody, 6, "還沒有轉帳回報");
  tbody.replaceChildren(...rows.map((r) => el("tr", {},
    el("td", { class: "d-none d-sm-table-cell" }, r.id),
    el("td", { class: "text-end font-monospace" }, r.amount_twd),
    el("td", { class: "font-monospace" }, r.last5),
    el("td", { class: "text-end font-monospace" }, Number(r.credit_usd).toFixed(2)),
    el("td", {}, statusBadge(BANK_STATUS, r.status)),
    el("td", { class: "small" }, fmtTime(r.created_at)),
  )));
}

$("bank-amount")?.addEventListener("input", renderBankPreview);
$("bank-form")?.addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    await api("/api/bank-topups", {
      method: "POST",
      body: { amount_twd: Number(form.amount_twd.value), last5: form.last5.value },
    });
    form.reset();
    renderBankPreview();
    showAlert("已送出回報，等站長確認入帳", "success");
    await refreshBankList();
  });
});

async function loadDeposit() {
  if ($("bank-payment")) guarded(loadBank);
  loadExchangeRate();
  if (!depositOptions) depositOptions = await api("/api/deposits/options");
  const opts = depositOptions;
  $("deposit-disabled").classList.toggle("d-none", opts.enabled);
  $("deposit-main").classList.toggle("d-none", !opts.enabled);
  if (opts.enabled) {
    const select = $("deposit-token");
    if (!select.options.length) {
      select.replaceChildren(...opts.tokens.map((t) => el("option", { value: t.symbol }, t.symbol)));
      const amount = $("deposit-amount");
      amount.min = opts.min_usd;
      amount.max = opts.max_usd;
      $("deposit-range").textContent =
        `${opts.min_usd} ~ ${opts.max_usd} 美元；訂單 ${opts.ttl_minutes} 分鐘內要付款`;
    }
  }
  await refreshDepositList();
}

async function refreshDepositList() {
  const rows = await api("/api/deposits");
  const tbody = $("deposit-list");
  if (currentOrder) {
    const latest = rows.find((o) => o.id === currentOrder.id);
    if (latest) showOrder(latest);
  }
  if (!rows.length) return emptyRow(tbody, 6, "還沒有儲值紀錄");
  tbody.replaceChildren(...rows.map((o) => el("tr", {},
    el("td", {}, o.id),
    el("td", {}, o.token),
    el("td", { class: "text-end font-monospace" }, o.pay_amount),
    el("td", {}, statusBadge(DEPOSIT_STATUS, o.status)),
    el("td", {}, o.status === "paid" ? `入帳 ${fmtTime(o.paid_at)}` : fmtTime(o.expires_at)),
    el("td", { class: "text-end" }, o.status === "pending"
      ? el("button", { class: "btn btn-outline-primary btn-sm", type: "button", onclick: () => showOrder(o) }, "查看付款資訊")
      : null),
  )));
}

function showOrder(order) {
  const wasPending = currentOrder && currentOrder.id === order.id && currentOrder.status === "pending";
  currentOrder = order;
  $("order-empty").classList.add("d-none");
  $("order-card").classList.remove("d-none");
  $("order-id").textContent = order.id;
  $("order-amount").textContent = order.pay_amount;
  $("order-token").textContent = order.token;
  $("order-address").textContent = order.to_address;
  $("order-chain").textContent = order.chain;
  $("order-contract").textContent = order.token_contract;
  const status = $("order-status");
  const [text, color] = DEPOSIT_STATUS[order.status] || [order.status, "secondary"];
  status.textContent = text;
  status.className = `badge text-bg-${color}`;
  renderOrderState();
  drawQr(order.to_address);

  if (order.status === "paid" && wasPending) {
    showAlert(`儲值 ${order.amount_usd} 美元已入帳`, "success");
    guarded(refreshMe);
  }
  startOrderTimers();
}

// 只有還能付款時才顯示金額、地址和 QR code：已付款或過期的訂單再轉一次，系統認不出是誰的錢
function renderOrderState() {
  const { status, expires_at: expiresAt } = currentOrder;
  const left = new Date(expiresAt) - Date.now();
  const payable = status === "pending" && left > 0;
  for (const node of $("order-card").querySelectorAll(".pay-info")) node.classList.toggle("d-none", !payable);
  $("order-paid").classList.toggle("d-none", status !== "paid");
  $("order-closed").classList.toggle("d-none", payable || status === "paid");
  $("order-closed").textContent = status === "pending"
    ? "已超過付款期限，請不要再轉帳。如果剛剛已經轉了，請稍候，系統還會再等一段時間。"
    : "這張訂單已過期，請不要再轉帳。要儲值請重新建立訂單。";
  if (payable) {
    $("order-countdown").textContent =
      `${Math.floor(left / 60000)} 分 ${String(Math.floor((left % 60000) / 1000)).padStart(2, "0")} 秒`;
  }
}

function drawQr(address, img = $("order-qr")) {
  if (typeof qrcode !== "function") {
    img.classList.add("d-none"); // QR 函式庫載不到時，還是可以手動複製地址
    return;
  }
  const qr = qrcode(0, "M");
  qr.addData(address);
  qr.make();
  img.src = qr.createDataURL(6, 8);
  img.classList.remove("d-none");
}

function startOrderTimers() {
  clearInterval(countdownTimer);
  clearInterval(pollTimer);
  if (!currentOrder || currentOrder.status !== "pending") return;
  countdownTimer = setInterval(renderOrderState, 1000);
  // 待付款時定期查訂單狀態；離開儲值頁就停
  pollTimer = setInterval(() => {
    if (currentView() !== "deposit") return clearInterval(pollTimer);
    guarded(refreshDepositList);
  }, POLL_MS);
}

$("deposit-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  guarded(async () => {
    const order = await api("/api/deposits", {
      method: "POST",
      body: { token: form.token.value, amount_usd: Number(form.amount_usd.value) },
    });
    showOrder(order);
    await refreshDepositList();
  });
});

// ---------------------------------------------------------------- 帳號安全（兩步驟驗證）

let viewVersion = 0;
let setupTimer;

function clearTotpSetup() {
  // 密鑰只在設定當下顯示；離開或完成後從頁面清掉
  clearTimeout(setupTimer);
  $("totp-setup-form").reset();
  $("totp-enable-form").reset();
  $("totp-disable-form").reset();
  $("totp-secret").value = "";
  $("totp-qr").removeAttribute("src");
  $("totp-enable-form").classList.add("d-none");
  $("totp-setup-form").classList.remove("d-none");
}

async function loadSecurity() {
  const view = viewVersion;
  const data = await api("/api/2fa");
  if (view !== viewVersion) return;
  $("totp-status").replaceChildren(
    data.enabled ? badge("已開啟", "success") : badge("未開啟", "secondary"),
    data.enabled ? ` 剩 ${data.recovery_codes_left} 組備用碼` : "",
  );
  $("totp-off").classList.toggle("d-none", data.enabled);
  $("totp-disable-form").classList.toggle("d-none", !data.enabled);
  clearTotpSetup();
}

$("totp-restart").addEventListener("click", clearTotpSetup);

$("totp-setup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  const view = viewVersion;
  submitOnce(form, async () => {
    const password = form.password.value;
    form.reset();
    const data = await api("/api/2fa/setup", { method: "POST", body: { password } });
    if (view !== viewVersion) return;
    $("totp-secret").value = data.secret;
    drawQr(data.otpauth_uri, $("totp-qr"));
    form.classList.add("d-none");
    $("totp-enable-form").classList.remove("d-none");
    $("totp-enable-code").focus();
    setupTimer = setTimeout(() => {
      clearTotpSetup();
      showAlert("設定已逾時，請重新產生 QR code。", "warning");
    }, 5 * 60 * 1000);
  });
});

$("totp-enable-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  submitOnce(form, async () => {
    let data;
    try {
      data = await api("/api/2fa/enable", { method: "POST", body: { code: form.code.value } });
    } catch (err) {
      if (err.status === 409) await loadSecurity();
      throw err;
    }
    clearTotpSetup();
    $("recovery-codes").textContent = data.recovery_codes.join("\n");
    bootstrap.Modal.getOrCreateInstance($("recovery-modal")).show();
    await loadSecurity();
  });
});

// 關掉視窗後把備用碼從頁面上清掉
$("recovery-modal").addEventListener("hidden.bs.modal", () => { $("recovery-codes").textContent = ""; });

$("totp-disable-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  if (!confirm("確定要關閉兩步驟驗證？其他裝置會被登出，備用碼和舊重設連結會作廢。")) return;
  submitOnce(form, async () => {
    try {
      await api("/api/2fa/disable", { method: "POST", body: { password: form.password.value, code: form.code.value } });
    } finally {
      form.reset();
    }
    showAlert("已關閉兩步驟驗證", "success");
    await loadSecurity();
  });
});

// ---------------------------------------------------------------- 頁面切換

const LOADERS = {
  overview: loadOverview,
  deposit: loadDeposit,
  keys: loadKeys,
  setup: loadSetup,
  models: loadModels,
  usage: loadUsage,
  ledger: loadLedger,
  referral: loadReferral,
  security: loadSecurity,
};

function currentView() {
  const name = location.hash.replace(/^#/, "");
  return Object.hasOwn(LOADERS, name) ? name : "overview";
}

function showSection(name) {
  for (const section of document.querySelectorAll("[data-view]")) {
    section.classList.toggle("d-none", section.dataset.view !== name);
  }
  for (const link of document.querySelectorAll("#nav-links .nav-link")) {
    link.classList.toggle("active", link.getAttribute("href") === "#" + name);
  }
}

/** 重設密碼連結長這樣：/#reset/<token>。token 放在 # 後面，瀏覽器不會把它送到伺服器或其他網站。 */
function resetToken() {
  const match = location.hash.match(/^#reset\/([A-Za-z0-9_-]{1,128})$/);
  return match ? match[1] : null;
}

$("reset-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  if (form.password.value !== form.confirm.value) {
    showAlert("兩次輸入的密碼不一樣");
    return;
  }
  const token = resetToken();
  submitOnce(form, async () => {
    await api("/api/password-reset", {
      method: "POST",
      body: { token, password: form.password.value, code: form.code.value },
      auth: false,
    });
    if (token !== resetToken()) return;
    form.reset();
    setToken(null); // 舊的登入在伺服器端已經失效
    history.replaceState(null, "", location.pathname); // 把用過的 token 從網址列和瀏覽紀錄拿掉
    clearAlerts();
    route();
    showAlert("密碼已更新，請用新密碼登入", "success");
  });
});

function clearPrivateView() {
  clearAlerts();
  remindTotp = false;
  for (const id of ["new-key-modal", "recovery-modal", "totp-remind-modal"]) {
    window.bootstrap?.Modal.getInstance($(id))?.hide();
  }
  $("new-key-value").value = "";
  $("recovery-codes").textContent = "";
  $("key-form").reset();
  $("deposit-form").reset();
  $("bank-form")?.reset();
  bankOptions = null;
  $("bank-main")?.classList.add("d-none");
  bankPending = new Set();
  clearInterval(bankTimer);
  for (const id of ["bank-name", "bank-account", "bank-holder", "bank-rate", "bank-preview"]) if ($(id)) $(id).textContent = "";
  setupRequest++;
  setupModels = [];
  $("setup-model").replaceChildren();
  renderSetup();
  $("ref-code").value = "";
  $("ref-inviter-code").value = "";
  $("ref-details").classList.add("d-none");
  $("order-card").classList.add("d-none");
  $("order-empty").classList.remove("d-none");
  $("order-qr").removeAttribute("src");
  // data-fixed 是寫死在頁面上的說明表，不是使用者資料，不用清
  for (const row of document.querySelectorAll("[data-view] tbody:not([data-fixed])")) row.replaceChildren();
  for (const id of ["nav-email", "nav-balance", "overview-balance", "order-id", "order-address",
    "order-amount", "order-contract", "order-status", "order-countdown", "ref-status", "ref-rate", "ref-cap",
    "ref-earned", "ref-invited", "ref-month", "ref-my-discount", "model-discount"]) {
    $(id).textContent = "";
  }
  currentOrder = null;
  depositOptions = null;
  clearInterval(pollTimer);
  clearInterval(countdownTimer);
}

function route() {
  const view = ++viewVersion;
  clearTotpSetup();
  $("totp-off").classList.add("d-none");
  $("totp-disable-form").classList.add("d-none");
  $("totp-status").textContent = "讀取中…";
  $("reset-form").reset();
  if (resetToken()) {
    showMfa(null);
    $("tab-login").reset();
    $("tab-register").reset();
    clearPrivateView();
    $("navbar").classList.add("d-none");
    showSection("reset");
    return;
  }
  if (!getToken()) {
    $("navbar").classList.add("d-none");
    clearPrivateView();
    showSection("auth");
    return;
  }
  $("navbar").classList.remove("d-none");
  const name = currentView();
  showSection(name);
  // 手機版選單：點完就收起來
  const collapse = bootstrap.Collapse.getInstance($("nav-links"));
  if (collapse) collapse.hide();
  guarded(async () => {
    const me = await refreshMe();
    if (view !== viewVersion || name !== currentView() || resetToken()) return;
    if (remindTotp) showTotpReminder(me.id);
    await LOADERS[name]();
  });
}

// 金鑰和備用碼只顯示一次。必要的樣式或對話框載入失敗時，先擋下操作並說明原因。
if (!window.bootstrap?.Modal || getComputedStyle($("navbar")).display !== "none") {
  document.body.replaceChildren(el("p", { role: "alert" },
    "網頁元件載入失敗，請確認網路能連到 cdn.jsdelivr.net，再重新整理。"));
} else {
  $("load-status").hidden = true;
  window.addEventListener("hashchange", route);
  route();
}
