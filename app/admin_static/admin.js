// 站長後台。跟使用者網頁一樣的安全規則：伺服器資料一律當純文字放進頁面（textContent），不用 innerHTML。
"use strict";

function $(id) {
  return document.getElementById(id);
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

/** 會改東西的請求都帶 X-Admin-Request：別的網站沒辦法讓瀏覽器跨站送出這種請求（防 CSRF）。 */
async function api(path, { method = "GET", body } = {}) {
  const headers = { "X-Admin-Request": "1" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let resp;
  try {
    resp = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new Error("連不到伺服器");
  }
  const data = resp.status === 204 ? null : await resp.json().catch(() => null);
  if (!resp.ok) {
    const detail = data && data.detail;
    const err = new Error(typeof detail === "string" ? detail : `請求失敗（HTTP ${resp.status}）`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

function showAlert(message, type = "danger") {
  const box = el("div", { class: `alert alert-${type} alert-dismissible fade show`, role: "alert" }, message,
    el("button", { type: "button", class: "btn-close", "data-bs-dismiss": "alert", "aria-label": "關閉" }));
  $("alerts").append(box);
  if (type === "success") setTimeout(() => bootstrap.Alert.getOrCreateInstance(box).close(), 4000);
}

async function guarded(fn) {
  try {
    await fn();
  } catch (err) {
    showAlert(err.message || String(err));
  }
}

function fmtTime(iso) {
  return iso ? new Date(iso).toLocaleString() : "";
}

function emptyRow(tbody, cols, text) {
  tbody.replaceChildren(el("tr", {}, el("td", { colspan: cols, class: "text-center text-body-secondary" }, text)));
}

/** "1.500000" → "1.5"；null → "" */
function trimPrice(value) {
  if (value === null || value === undefined || value === "") return "";
  return String(value).includes(".") ? String(value).replace(/0+$/, "").replace(/\.$/, "") : String(value);
}

/** 美元文字 → micro 整數；格式不對回傳 null */
function toMicro(text) {
  const match = String(text).trim().match(/^(\d+)(?:\.(\d{0,6}))?$/);
  if (!match) return null;
  return Number(match[1]) * 1e6 + Number((match[2] || "").padEnd(6, "0"));
}

function fromMicro(micro) {
  const whole = Math.floor(micro / 1e6);
  const frac = String(micro % 1e6).padStart(6, "0");
  return trimPrice(`${whole}.${frac}`);
}

// ---------------------------------------------------------------- 總覽

async function loadOverview() {
  const data = await api("/admin/api/overview");
  $("stat-users").textContent = data.users;
  $("stat-owed").textContent = trimPrice(data.owed_usd) || "0";
  $("stat-revenue").textContent = trimPrice(data.revenue_30d_usd) || "0";
  $("stat-requests").textContent = data.requests_30d;
  const unresolved = Number(data.unresolved_reviews || 0);
  $("recon-badge").textContent = unresolved > 0 ? String(unresolved) : "";
  $("recon-badge").classList.toggle("d-none", unresolved <= 0);
  $("wallet-chain").textContent = data.chain;
  $("wallet-address").textContent = data.receive_address || "（config.ini 還沒填收款地址）";
  $("scan-health").textContent = data.scan
    ? `掃鏈${data.scan.ready ? "正常" : "未就緒"}，積壓 ${data.scan.backlog_blocks} 塊，最近成功：${fmtTime(data.scan.last_scan_at) || "尚無紀錄"}`
    : "";
  $("wallet-error").classList.toggle("d-none", !data.wallet_error);
  $("wallet-error").textContent = data.wallet_error ? "查不到餘額：" + data.wallet_error : "";
  const tbody = $("wallet-list");
  if (!data.wallet) return emptyRow(tbody, 2, data.wallet_error ? "—" : "儲值功能沒有開啟");
  tbody.replaceChildren(...Object.entries(data.wallet).map(([symbol, amount]) => el("tr", {},
    el("td", {}, symbol), el("td", { class: "text-end font-monospace" }, amount))));
}

$("overview-refresh").addEventListener("click", () => guarded(loadOverview));

// ---------------------------------------------------------------- 模型

let modelData = { models: [], upstreams: [], editable: false };
let goCatalog = []; // OpenCode Go 訂閱能用的所有模型（含已經開放的）
let editing = null; // 正在編輯的模型（null = 新增）

function ratio(sale, cost) {
  const s = toMicro(trimPrice(sale) || "x");
  const c = toMicro(trimPrice(cost) || "x");
  if (s === null || c === null || c === 0) return "";
  return "×" + (s / c).toFixed(2);
}

// 開分頁時：先顯示設定檔裡的模型，再補上訂閱清單（上游回得慢也不會卡住整頁）
async function openModels() {
  await loadModels();
  const catalog = await api("/admin/api/go-models");
  goCatalog = catalog.models;
  $("go-errors").textContent = `訂閱清單有缺：${catalog.errors.join("；")}`;
  $("go-errors").classList.toggle("d-none", !catalog.errors.length);
  renderModels();
}

async function loadModels() {
  modelData = await api("/admin/api/models");
  renderModels();
}

const sameRoute = (m, item) => m.upstream === item.upstream && m.upstream_model === item.id;

// 售價 ÷ 進價；賣得比保本還低就標紅
function ratioCell(m, item) {
  const ratios = [ratio(m.input_price, m.cost_input_price), ratio(m.output_price, m.cost_output_price)].filter(Boolean);
  const floor = item && item.break_even;
  const loss = floor && ratios.some((r) => Number(r.slice(1)) < Number(floor));
  return el("td", { class: "text-end small" }, ratios.join(" / ") || "—",
    floor ? el("div", { class: loss ? "text-danger" : "text-body-secondary" }, `保本 ×${floor}`) : "");
}

function longContextNote(item) {
  const long = item && item.long_context;
  if (!long) return "";
  const prices = [long.input_price, long.output_price].filter(Boolean).join(" / ");
  return el("div", { class: "text-body-secondary" }, `進價以超過 ${long.tokens / 1000}K tokens 計，以內是 ${prices}`);
}

// 訂閱裡有、設定檔還沒有的模型：打開開關就用建議值新增
function catalogRow(item) {
  const v = item.values || {};
  const taken = modelData.models.some((m) => m.name === item.id);
  const reason = item.reason || (taken ? "已有同名的模型" : "");
  const locked = reason || !modelData.editable;
  const price = (value) => el("td", { class: "text-end font-monospace" }, trimPrice(value) || "—");
  return el("tr", { class: "text-body-secondary" },
    el("td", {}, el("div", { class: "form-check form-switch m-0" }, el("input", {
      class: "form-check-input", type: "checkbox", role: "switch", "aria-label": "開放 " + item.id,
      ...(locked ? { disabled: "" } : {}), onchange: () => enableFromCatalog(item),
    }))),
    el("td", {}, el("code", {}, item.id),
      item.kind === "embedding" ? el("span", { class: "badge text-bg-info ms-1" }, KIND_LABELS.embedding) : ""),
    el("td", { class: "small" }, reason || `${item.upstream} / ${item.id}`, longContextNote(item)),
    price(v.input_price), price(v.output_price && (v.cached_input_price ?? v.input_price)), price(v.output_price),
    price(v.cost_input_price), price(v.cost_cached_input_price), price(v.cost_output_price),
    ratioCell(v, item),
    el("td", { class: "text-end" }, reason ? "" : el("button", {
      class: "btn btn-sm btn-outline-primary", type: "button", ...(locked ? { disabled: "" } : {}),
      onclick: () => openModelForm(null, item),
    }, "編輯")),
  );
}

function enableFromCatalog(item) {
  guarded(async () => {
    try {
      await api(`/admin/api/models/${encodeURIComponent(item.id)}`, { method: "POST", body: { values: item.values } });
      showAlert(`${item.id} 已開放`, "success");
    } finally {
      await loadModels();
    }
  });
}

function renderModels() {
  $("models-readonly").classList.toggle("d-none", modelData.editable);
  $("model-add").disabled = !modelData.editable;
  const tbody = $("model-list");
  const available = goCatalog.filter((item) => !modelData.models.some((m) => sameRoute(m, item)));
  if (!modelData.models.length && !available.length) return emptyRow(tbody, 11, "還沒有任何模型，按「手動新增」");
  const price = (v) => el("td", { class: "text-end font-monospace" }, trimPrice(v) || "—");
  const configured = modelData.models.map((m) => [m, goCatalog.find((item) => sameRoute(m, item))]);
  tbody.replaceChildren(...configured.map(([m, item]) => el("tr", { class: m.enabled ? "" : "text-body-secondary" },
    el("td", {}, el("div", { class: "form-check form-switch m-0" }, el("input", {
      class: "form-check-input", type: "checkbox", role: "switch", "aria-label": "開放 " + m.name,
      ...(m.enabled ? { checked: "" } : {}), ...(modelData.editable ? {} : { disabled: "" }),
      onchange: (event) => toggleModel(m, event.target),
    }))),
    el("td", {}, el("code", {}, m.name),
      m.kind === "chat" ? "" : el("span", { class: "badge text-bg-info ms-1" }, KIND_LABELS[m.kind] || m.kind)),
    el("td", { class: "small" }, `${m.upstream} / ${m.upstream_model}`,
      m.free_upstream ? el("div", {}, `免費優先：${m.free_upstream} / ${m.free_upstream_model}`) : "",
      longContextNote(item)),
    m.kind === "image" ? price(m.image_price && `${trimPrice(m.image_price)} / 張`) : price(m.input_price),
    price(m.kind === "chat" ? m.cached_input_price ?? m.input_price : null), price(m.output_price),
    m.kind === "image" ? price(m.cost_image_price && `${trimPrice(m.cost_image_price)} / 張`) : price(m.cost_input_price),
    price(m.cost_cached_input_price), price(m.cost_output_price),
    ratioCell(m, item),
    el("td", { class: "text-end" }, el("button", {
      class: "btn btn-sm btn-outline-primary", type: "button", ...(modelData.editable ? {} : { disabled: "" }),
      onclick: () => openModelForm(m),
    }, "編輯")),
  )), ...available.map(catalogRow));
}

function toggleModel(model, input) {
  guarded(async () => {
    try {
      await api(`/admin/api/models/${encodeURIComponent(model.name)}`,
        { method: "PUT", body: { values: { enabled: input.checked ? "true" : "false" } } });
      showAlert(`${model.name} 已${input.checked ? "開放" : "下架"}`, "success");
    } finally {
      await loadModels();
    }
  });
}

// 表單欄位 → config.ini 的名稱
const FIELDS = ["kind", "upstream", "upstream_model", "free_upstream", "free_upstream_model", "free_max_output_tokens", "input_price", "cached_input_price", "output_price",
  "image_price", "cost_image_price", "cost_input_price", "cost_cached_input_price", "cost_output_price", "max_output_tokens",
  "max_tokens_field", "image_tokens", "tools"];
const PRICE_FIELDS = new Set(FIELDS.filter((f) => f.endsWith("_price")));
const DEFAULTS = { kind: "chat", max_output_tokens: "4096", max_tokens_field: "max_tokens", image_tokens: "0",
  tools: "true" };
const KIND_LABELS = { chat: "對話", embedding: "embeddings", image: "產生圖片", speech: "文字轉語音" };
const KIND_HINTS = {
  chat: "使用者用 /v1/chat/completions。上游設了 responses = true 或 anthropic_base_url，也能用 Codex CLI、Claude Code。",
  embedding: "使用者用 /v1/embeddings，只收輸入 token。",
  image: "使用者用 /v1/images/generations，一次一張，按張數收費。",
  speech: "使用者用 /v1/audio/speech，按輸入字元數收費（不是 token）。",
};
const REQUIRED_BY_KIND = { chat: ["input_price", "output_price"], embedding: ["input_price"],
  speech: ["input_price"], image: ["image_price"] };

// 這個類型用不到的欄位：隱藏，儲存時清掉（寫回預設值）
function fieldUsed(form, field) {
  if (field.startsWith("free_") && !form.free_upstream.value) return false; // 沒選免費上游，另外兩格就沒有意義
  const box = form[field].closest("[data-kinds]");
  return !box || box.dataset.kinds.split(" ").includes(form.kind.value);
}

function applyKind() {
  const form = $("model-form");
  const kind = form.kind.value;
  for (const box of form.querySelectorAll("[data-kinds]")) {
    box.classList.toggle("d-none", !box.dataset.kinds.split(" ").includes(kind));
  }
  for (const field of FIELDS.filter((f) => PRICE_FIELDS.has(f))) {
    form[field].required = REQUIRED_BY_KIND[kind].includes(field);
  }
  $("f-in-label").textContent = kind === "speech" ? "每 100 萬字元" : "輸入";
  $("f-kind-hint").textContent = KIND_HINTS[kind];
}

$("f-kind").addEventListener("change", applyKind);

const COST_FIELDS = ["cost_input_price", "cost_cached_input_price", "cost_output_price", "cost_image_price"];
let upstreamCatalog = [];
let catalogFetchSeq = 0;
let lastUpstreamModel = "";
const manualCostDirty = new Set();

function resetUpstreamCatalog() {
  catalogFetchSeq += 1;
  upstreamCatalog = [];
  $("upstream-model-options").replaceChildren();
  $("f-fetch-hint").textContent = "";
}

function clearCostPrices({ keepManual = false } = {}) {
  const form = $("model-form");
  for (const field of COST_FIELDS) {
    if (keepManual && manualCostDirty.has(field)) continue;
    form[field].value = "";
    manualCostDirty.delete(field);
  }
}

for (const id of ["f-cost-in", "f-cost-cached", "f-cost-out", "f-cost-image"]) {
  $(id).addEventListener("input", (event) => {
    manualCostDirty.add(event.target.name);
  });
}

// item：訂閱清單裡還沒開放的模型，先填好建議值讓站長改
function openModelForm(model, item = null) {
  editing = model;
  // 寫明上游模型名稱：站長可能會改本站的名稱
  const preset = { ...DEFAULTS, ...item?.values, ...(item ? { upstream_model: item.id } : {}) };
  const form = $("model-form");
  form.reset();
  resetUpstreamCatalog();
  manualCostDirty.clear();
  $("f-upstream").replaceChildren(...modelData.upstreams.map((u) => el("option", { value: u }, u)));
  $("f-free-upstream").replaceChildren(el("option", { value: "" }, "不使用"),
    ...modelData.upstreams.map((u) => el("option", { value: u }, u)));
  $("model-modal-title").textContent = model ? `編輯模型：${model.name}` : "新增模型";
  form.name.readOnly = Boolean(model);
  form.name.value = model ? model.name : item?.id ?? "";
  form.enabled.checked = model ? model.enabled : true;
  for (const field of FIELDS) {
    const value = model ? model[field] : preset[field];
    form[field].value = PRICE_FIELDS.has(field) ? trimPrice(value) : (value ?? "");
  }
  if (model && model.upstream_model === model.name) form.upstream_model.value = "";
  lastUpstreamModel = form.upstream_model.value;
  applyKind();
  $("model-delete").classList.toggle("d-none", !model);
  bootstrap.Modal.getOrCreateInstance($("model-modal")).show();
}

$("model-modal").addEventListener("hidden.bs.modal", () => {
  resetUpstreamCatalog();
});

$("model-add").addEventListener("click", () => openModelForm(null));

$("f-apply-multiplier").addEventListener("click", () => {
  const form = $("model-form");
  const k = Number($("f-multiplier").value);
  if (!(k > 0)) return showAlert("倍數要是大於 0 的數字");
  const pairs = [["cost_input_price", "input_price"], ["cost_cached_input_price", "cached_input_price"],
    ["cost_output_price", "output_price"], ["cost_image_price", "image_price"]];
  for (const [cost, sale] of pairs) {
    if (!fieldUsed(form, cost)) continue;
    const micro = toMicro(form[cost].value);
    if (micro !== null && form[cost].value.trim() !== "") form[sale].value = fromMicro(Math.ceil(micro * k - 1e-9));
  }
});

$("f-upstream").addEventListener("change", () => {
  resetUpstreamCatalog();
  clearCostPrices();
});

$("f-fetch").addEventListener("click", () => guarded(async () => {
  const seq = ++catalogFetchSeq;
  const name = $("f-upstream").value;
  $("f-fetch-hint").textContent = "載入中…";
  let catalog;
  try {
    catalog = await api(`/admin/api/upstreams/${encodeURIComponent(name)}/models`);
  } catch (err) {
    if (seq !== catalogFetchSeq) return;
    $("f-fetch-hint").textContent = "";
    throw err;
  }
  if (seq !== catalogFetchSeq || $("f-upstream").value !== name) return;
  upstreamCatalog = catalog;
  $("upstream-model-options").replaceChildren(...upstreamCatalog.map((m) => el("option", { value: m.id })));
  const priced = upstreamCatalog.filter((m) => m.cost_input_price).length;
  $("f-fetch-hint").textContent = `上游有 ${upstreamCatalog.length} 個模型，點欄位就能挑選`
    + (priced ? `；其中 ${priced} 個有附價格，選了會自動填進價` : "（這個上游沒附價格，進價要自己查）");
}));

$("f-upstream-model").addEventListener("change", (event) => {
  const form = $("model-form");
  const value = event.target.value;
  const found = upstreamCatalog.find((m) => m.id === value);
  if (found) {
    for (const field of COST_FIELDS) {
      const price = found[field];
      form[field].value = (price !== null && price !== undefined && price !== "") ? trimPrice(price) : "";
      manualCostDirty.delete(field);
    }
    if (!editing && !form.name.value) form.name.value = found.id;
    lastUpstreamModel = value;
    return;
  }
  if (value !== lastUpstreamModel) {
    clearCostPrices({ keepManual: true });
    lastUpstreamModel = value;
  }
});

$("model-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.target;
  const values = {};
  for (const field of FIELDS) {
    const used = fieldUsed(form, field);
    const value = used ? form[field].value.trim() : "";
    if (editing) {
      const before = PRICE_FIELDS.has(field) ? trimPrice(editing[field]) : String(editing[field] ?? "");
      const unchanged = value === before || (field === "upstream_model" && value === "" && before === editing.name)
        || (!used && before === DEFAULTS[field]); // 用不到、本來就是預設值：不用在 config.ini 多寫一行空的
      if (!unchanged) values[field] = value; // 只送有改的，config.ini 才不會多出一堆沒用的行
    } else if (value !== "" && value !== DEFAULTS[field]) {
      values[field] = value;
    }
  }
  if (!editing || form.enabled.checked !== editing.enabled) values.enabled = form.enabled.checked ? "true" : "false";
  if (!editing && values.enabled === "true") delete values.enabled; // 預設就是開放
  const name = editing ? editing.name : form.name.value.trim();
  const free = form.free_upstream.value;
  // 換了主要的模型，免費路由卻沒跟著改：使用者會拿到舊模型，卻付新模型的價格
  if (editing && fieldUsed(form, "free_upstream") && !("free_upstream_model" in values || "free_upstream" in values)
      && ("upstream" in values || "upstream_model" in values)
      && !confirm(`「免費優先」沒有改，仍會先送到 ${free} / ${editing.free_upstream_model}。\n確定它跟新的上游是同一個模型嗎？`)) return;
  guarded(async () => {
    await api(`/admin/api/models/${encodeURIComponent(name)}`, { method: editing ? "PUT" : "POST", body: { values } });
    bootstrap.Modal.getInstance($("model-modal")).hide();
    showAlert(`已儲存 ${name}（寫回 config.ini，舊版存成 config.ini.bak）`, "success");
    await loadModels();
  });
});

$("model-delete").addEventListener("click", () => {
  if (!editing || !confirm(`確定要刪除 ${editing.name}？會從 config.ini 拿掉整個區段（舊版存成 config.ini.bak）。\n只是想暫時下架的話，關掉「開放」就好。`)) return;
  const name = editing.name;
  guarded(async () => {
    await api(`/admin/api/models/${encodeURIComponent(name)}`, { method: "DELETE" });
    bootstrap.Modal.getInstance($("model-modal")).hide();
    showAlert(`已刪除 ${name}`, "success");
    await loadModels();
  });
});

// ---------------------------------------------------------------- 使用者

let creditUser = null;
let creditSubmitting = false;
let activeCreditOpId = "";
const CREDIT_STORAGE_KEY = "admin_credit_pending";

function generateOpId() {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") {
    return globalThis.crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (globalThis.crypto && typeof globalThis.crypto.getRandomValues === "function") {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function loadPendingCredit() {
  try {
    const raw = globalThis.sessionStorage ? globalThis.sessionStorage.getItem(CREDIT_STORAGE_KEY) : null;
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed.operationId === "string" ? parsed : null;
  } catch {
    return null;
  }
}

function savePendingCredit(entry) {
  try {
    if (globalThis.sessionStorage) {
      globalThis.sessionStorage.setItem(CREDIT_STORAGE_KEY, JSON.stringify(entry));
    }
  } catch {
    // 無痕模式或停用 storage 時退回記憶體狀態
  }
}

function clearPendingCredit() {
  try {
    if (globalThis.sessionStorage) globalThis.sessionStorage.removeItem(CREDIT_STORAGE_KEY);
  } catch {
    // 忽略
  }
}

let pendingCreditOp = loadPendingCredit();

let allUsers = [];

async function loadUsers() {
  allUsers = await api("/admin/api/users");
  renderUsers();
}

/** 名單一次全部載入，搜尋只在網頁上篩選；調整餘額後重新載入也會保留搜尋字。 */
function renderUsers() {
  const keyword = $("user-search").value.trim().toLowerCase();
  const users = allUsers.filter((u) => u.email.toLowerCase().includes(keyword));
  $("user-count").textContent = keyword ? `符合 ${users.length} 位，共 ${allUsers.length} 位` : `共 ${allUsers.length} 位`;
  const tbody = $("user-list");
  if (!users.length) return emptyRow(tbody, 6, allUsers.length ? "找不到符合的 email" : "還沒有使用者");
  tbody.replaceChildren(...users.map((u) => el("tr", {},
    el("td", {}, u.id),
    el("td", {}, u.email, u.totp ? el("span", { class: "badge text-bg-success ms-1" }, "2FA") : null),
    el("td", {}, u.inviter_email || (u.site_invite ? "站長" : "—")),
    el("td", { class: "text-end font-monospace" }, trimPrice(u.balance_usd) || "0"),
    el("td", { class: "small" }, fmtTime(u.created_at)),
    el("td", { class: "text-end text-nowrap" },
      el("button", { class: "btn btn-sm btn-outline-secondary me-1", type: "button", onclick: () => resetLink(u) },
        "重設密碼連結"),
      u.totp ? el("button", { class: "btn btn-sm btn-outline-danger me-1", type: "button",
        onclick: () => disableTotp(u) }, "解除 2FA") : null,
      el("button", { class: "btn btn-sm btn-outline-primary", type: "button", onclick: () => openCredit(u) },
        "調整餘額")),
  )));
}

$("user-search").addEventListener("input", renderUsers);

/** 使用者手機遺失、備用碼也用完時，幫他解除兩步驟驗證。按之前請先用其他管道確認是本人。 */
function disableTotp(user) {
  if (!confirm(`確定要解除 ${user.email} 的兩步驟驗證？\n請先用其他管道確認是本人。解除後只要密碼就能登入，所有網頁登入與舊重設連結都會失效，API Key 仍可用。`)) return;
  guarded(async () => {
    await api(`/admin/api/users/${user.id}/disable-2fa`, { method: "POST" });
    showAlert(`已解除 ${user.email} 的兩步驟驗證`, "success");
    await loadUsers();
  });
}

function resetLink(user) {
  guarded(async () => {
    const data = await api(`/admin/api/users/${user.id}/reset-link`, { method: "POST" });
    $("reset-email").textContent = user.email;
    $("reset-minutes").textContent = data.expires_minutes;
    $("reset-link").value = data.link;
    $("reset-hint").textContent = data.link.startsWith("/")
      ? "config.ini 的 [site] public_url 沒填，所以只有路徑：前面要自己接上網站網址。" : "";
    bootstrap.Modal.getOrCreateInstance($("reset-modal")).show();
  });
}

$("reset-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("reset-link").value);
    $("reset-copy").textContent = "已複製";
    setTimeout(() => { $("reset-copy").textContent = "複製"; }, 1500);
  } catch {
    $("reset-link").select();
  }
});

// 關掉視窗就把連結清掉，不要留在畫面上
$("reset-modal").addEventListener("hidden.bs.modal", () => { $("reset-link").value = ""; });

function syncCreditOpDisplay(isRetry) {
  $("credit-op-id").textContent = activeCreditOpId || "-";
  $("credit-retry-hint").classList.toggle("d-none", !isRetry);
}

function openCredit(user) {
  creditUser = user;
  const form = $("credit-form");
  form.reset();
  creditSubmitting = false;
  $("credit-submit").disabled = false;
  $("credit-submit").textContent = "確定調整";
  $("credit-email").textContent = user.email;
  pendingCreditOp = pendingCreditOp || loadPendingCredit();
  if (pendingCreditOp && pendingCreditOp.userId === user.id) {
    form.usd.value = pendingCreditOp.usd;
    form.note.value = pendingCreditOp.note;
    activeCreditOpId = pendingCreditOp.operationId;
    syncCreditOpDisplay(true);
  } else {
    activeCreditOpId = generateOpId();
    syncCreditOpDisplay(false);
  }
  bootstrap.Modal.getOrCreateInstance($("credit-modal")).show();
}

for (const input of [$("credit-usd"), $("credit-note")]) {
  input.addEventListener("input", () => {
    if (!creditUser) return;
    const usd = $("credit-usd").value.trim();
    const note = $("credit-note").value.trim();
    const matchesPending = pendingCreditOp && pendingCreditOp.userId === creditUser.id
      && pendingCreditOp.usd === usd && pendingCreditOp.note === note;
    if (matchesPending) {
      activeCreditOpId = pendingCreditOp.operationId;
      syncCreditOpDisplay(true);
    } else {
      activeCreditOpId = generateOpId();
      syncCreditOpDisplay(false);
    }
  });
}

$("credit-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (creditSubmitting || !creditUser) return;
  const form = event.target;
  const user = creditUser;
  const usd = form.usd.value.trim();
  const note = form.note.value.trim();
  if (!confirm(`確定要調整 ${user.email} 的餘額 ${usd} 美元？`)) return;

  const samePending = pendingCreditOp && pendingCreditOp.userId === user.id
    && pendingCreditOp.usd === usd && pendingCreditOp.note === note;
  const operationId = samePending ? pendingCreditOp.operationId : (activeCreditOpId || generateOpId());
  activeCreditOpId = operationId;
  pendingCreditOp = { userId: user.id, usd, note, operationId };
  savePendingCredit(pendingCreditOp);
  syncCreditOpDisplay(Boolean(samePending));

  creditSubmitting = true;
  $("credit-submit").disabled = true;
  $("credit-submit").textContent = "處理中…";
  guarded(async () => {
    try {
      const data = await api(`/admin/api/users/${user.id}/credit`,
        { method: "POST", body: { usd, note, operation_id: operationId } });
      pendingCreditOp = null;
      clearPendingCredit();
      bootstrap.Modal.getInstance($("credit-modal")).hide();
      showAlert(`${user.email} 的餘額現在是 ${trimPrice(data.balance_usd) || "0"} 美元`, "success");
      await loadUsers();
    } catch (err) {
      if (err && err.status && err.status >= 400 && err.status < 500) {
        pendingCreditOp = null;
        clearPendingCredit();
        activeCreditOpId = generateOpId();
        syncCreditOpDisplay(false);
      } else {
        // 網路斷線或 5xx 可能已經入帳：保留同一個 operation_id，重試時才不會重複記帳
        syncCreditOpDisplay(true);
      }
      throw err;
    } finally {
      creditSubmitting = false;
      $("credit-submit").disabled = false;
      $("credit-submit").textContent = "確定調整";
    }
  });
});

// ---------------------------------------------------------------- 收益試算

let revenueData = null;
let revenuePeriod = "today";

/** "-0.500000" 這種負數也要能修剪 */
function money(value) {
  const text = String(value);
  return text.startsWith("-") ? "-" + (trimPrice(text.slice(1)) || "0") : trimPrice(text) || "0";
}

function renderRevenue() {
  const period = revenueData.periods.find((p) => p.code === revenuePeriod) || revenueData.periods[0];
  $("revenue-periods").replaceChildren(...revenueData.periods.map((p) => el("button", {
    type: "button", class: "btn btn-outline-primary" + (p.code === period.code ? " active" : ""),
    onclick: () => { revenuePeriod = p.code; renderRevenue(); },
  }, p.label)));
  const t = period.total;
  $("rev-revenue").textContent = money(t.revenue);
  $("rev-requests").textContent = `${t.requests} 個請求`;
  $("rev-cost").textContent = money(t.upstream_cost);
  $("rev-allowance").textContent = t.allowance === "0.000000" ? "" : `另用掉 Go 方案額度 ${money(t.allowance)}`;
  $("rev-profit").textContent = money(t.profit);
  $("rev-profit").classList.toggle("text-danger", String(t.profit).startsWith("-"));
  $("rev-net").textContent = `扣掉邀請回饋 ${money(t.referral)} → 淨額 ${money(t.net_profit)}`;
  $("rev-net").classList.toggle("text-danger", String(t.net_profit).startsWith("-"));
  $("rev-unknown").textContent = `${t.unknown} 筆`;
  $("rev-unknown-revenue").textContent = t.unknown ? `這些請求收了 ${money(t.unknown_revenue)}，沒算進毛利` : "";
  const tbody = $("revenue-list");
  if (!period.rows.length) return emptyRow(tbody, 8, "這段期間沒有請求");
  const num = (v, extra = "") => el("td", { class: "text-end font-monospace " + extra }, v);
  tbody.replaceChildren(...period.rows.map((r) => el("tr", {},
    el("td", {}, r.upstream || "（舊紀錄）"), el("td", {}, r.model),
    num(r.requests), num(money(r.revenue)), num(money(r.upstream_cost)),
    num(money(r.profit), String(r.profit).startsWith("-") ? "text-danger" : ""),
    num(r.allowance === "0.000000" ? "—" : money(r.allowance)),
    num(`${r.estimated}／${r.unknown}`))));
}

async function loadRevenue() {
  revenueData = await api("/admin/api/revenue");
  renderRevenue();
}

$("revenue-refresh").addEventListener("click", () => guarded(loadRevenue));

// ---------------------------------------------------------------- 邀請回饋

function previewReferral() {
  const rate = $("ref-rate").value.trim().replace(/%$/, "").trim();
  const discount = $("ref-discount").value.trim().replace(/%$/, "").trim();
  const cap = toMicro($("ref-cap").value.trim() || "20");
  const percent = /^\d{1,3}(\.\d{1,2})?$/;
  const valid = percent.test(rate) && Number(rate) <= 100 && percent.test(discount) && Number(discount) <= 50 && cap > 0;
  // 換成萬分之幾的整數再算，跟後端一致；直接用小數乘會有誤差
  const bp = (percentText) => Math.round(Number(percentText) * 100);
  const paid = Math.ceil(10_000_000 * (10_000 - bp(discount)) / 10_000);
  const reward = Math.min(cap, Math.floor(paid * bp(rate) / 10_000));
  $("ref-preview").textContent = valid
    ? `試算：朋友用掉定價 10 美元，實際扣款 ${fromMicro(paid)}，推薦人得 ${fromMicro(reward)}，你實收 ${
        fromMicro(paid - reward)} 美元（還沒扣上游成本，假設推薦人本月尚未領取）。`
    : "請確認回饋比例、折扣與每月上限。";
}

for (const id of ["ref-rate", "ref-discount", "ref-cap"]) $(id).addEventListener("input", previewReferral);

function renderReferral(d) {
  $("referral-readonly").classList.toggle("d-none", d.editable);
  $("referral-save").disabled = $("ref-rate").disabled = $("ref-discount").disabled = $("ref-cap").disabled = !d.editable;
  $("ref-paid").textContent = money(d.paid_usd);
  $("ref-month").textContent = money(d.this_month_usd);
  $("ref-invited").textContent = d.invited;
  $("ref-current").textContent = `${d.rate_percent}%／折扣 ${d.discount_percent}%`;
  $("ref-registration").textContent = d.registration_open ? "已開放註冊（邀請碼選填）" : "新帳號註冊已關閉";
  $("ref-rate").value = d.rate_percent;
  $("ref-discount").value = d.discount_percent;
  $("ref-cap").value = d.monthly_cap_usd === null ? "" : trimPrice(d.monthly_cap_usd);
  previewReferral();
}

let referralBusy = false;
async function loadReferral() {
  if (referralBusy) return;
  referralBusy = true;
  $("referral-save").disabled = $("ref-rate").disabled = $("ref-discount").disabled = $("ref-cap").disabled = true;
  try {
    renderReferral(await api("/admin/api/referral"));
  } finally {
    referralBusy = false;
  }
}

$("referral-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (referralBusy || $("referral-save").disabled) return;
  guarded(async () => {
    const values = { rate_percent: $("ref-rate").value.trim(), discount_percent: $("ref-discount").value.trim(), monthly_cap_usd: $("ref-cap").value.trim() };
    referralBusy = true;
    $("referral-save").disabled = $("ref-rate").disabled = $("ref-discount").disabled = $("ref-cap").disabled = true;
    try {
      renderReferral(await api("/admin/api/referral", { method: "PUT", body: { values } }));
      showAlert("已儲存，從下一筆預扣開始套用新設定。", "success");
    } catch (error) {
      $("referral-save").disabled = $("ref-rate").disabled = $("ref-discount").disabled = $("ref-cap").disabled = false;
      throw error;
    } finally {
      referralBusy = false;
    }
  });
});

async function loadInviters() {
  const rows = await api("/admin/api/referral/inviters");
  const tbody = $("inviter-list");
  if (!rows.length) return emptyRow(tbody, 7, "還沒有人用個人邀請碼邀請朋友");
  tbody.replaceChildren(...rows.map((r) => el("tr", {},
    el("td", {}, `#${r.user_id} ${r.email}`),
    el("td", { class: "font-monospace small" }, r.code || ""),
    el("td", { class: "small" }, ...r.invitees.map((i) =>
      el("div", {}, `#${i.user_id} ${i.email}（${fmtTime(i.created_at)}）`))),
    el("td", { class: "text-end font-monospace" }, money(r.paid_usd)),
    el("td", { class: "text-end font-monospace" }, money(r.this_month_usd)),
    el("td", {}, el("span", { class: "badge " + (r.active ? "text-bg-success" : "text-bg-secondary") },
      r.active ? "正常" : "已停用")),
    el("td", { class: "text-end" }, r.code === null ? null :
      el("button", { class: "btn btn-sm " + (r.active ? "btn-outline-danger" : "btn-outline-primary"),
                     type: "button", onclick: (e) => toggleInviter(r, e.currentTarget) },
        r.active ? "停用" : "恢復")),
  )));
}

function toggleInviter(row, button) {
  const message = row.active
    ? `確定要停用 ${row.email} 的邀請碼？\n別人不能再用這組碼註冊，他邀請的 ${row.invitees.length} 個帳號之後的消費也不再發回饋、不再打折。已發的不會追回。`
    : `確定要恢復 ${row.email} 的邀請碼？只從之後的消費開始發回饋和打折，停用期間的不補發。`;
  if (!confirm(message)) return;
  button.disabled = true;
  guarded(async () => {
    try {
      await api(`/admin/api/referral/inviters/${row.user_id}`, { method: "PUT", body: { active: !row.active } });
      showAlert(row.active ? `已停用 ${row.email} 的邀請碼。` : `已恢復 ${row.email} 的邀請碼。`, "success");
      await loadInviters();
    } finally {
      button.disabled = false;
    }
  });
}

$("inviters-refresh").addEventListener("click", () => guarded(loadInviters));

// ---------------------------------------------------------------- 異常對帳

const DECISION_LABELS = {
  confirmed_charged: "確認扣款",
  partial_refund: "部分退款",
  full_refund: "全額退款",
};

let reconPage = 1;
let reconData = null;
let reconItem = null;
let reconSubmitting = false;

function reconQuery() {
  const params = new URLSearchParams({
    page: String(reconPage),
    page_size: "20",
    status: $("recon-status").value,
    resolution: $("recon-resolution").value,
  });
  const upstream = $("recon-upstream").value.trim();
  const model = $("recon-model").value.trim();
  const user = $("recon-user").value.trim();
  if (upstream) params.set("upstream", upstream);
  if (model) params.set("model", model);
  if (user) params.set("user_email", user);
  return params.toString();
}

function updateReconUpstreams(upstreams) {
  const select = $("recon-upstream");
  const current = select.value;
  const options = [el("option", { value: "" }, "全部上游"),
    ...(upstreams || []).map((name) => el("option", { value: name }, name))];
  select.replaceChildren(...options);
  if (current && (upstreams || []).includes(current)) select.value = current;
}

function updateReconRefundPreview() {
  if (!reconItem) return;
  const raw = $("recon-net-usd").value.trim();
  const netMicro = toMicro(raw);
  const preview = $("recon-refund-preview");
  if (netMicro === null) {
    preview.textContent = "請輸入合法的非負美元金額（最多 6 位小數）";
    preview.className = "form-text text-danger";
    return;
  }
  if (netMicro > reconItem.original_cost_micro) {
    preview.textContent = `不可超過原收金額 ${trimPrice(reconItem.original_cost_usd) || "0"} 美元`;
    preview.className = "form-text text-danger";
    return;
  }
  const refund = reconItem.original_cost_micro - netMicro;
  preview.textContent = `將退回使用者 ${fromMicro(refund)} 美元（${refund} micro）`;
  preview.className = "form-text text-body-secondary";
}

function openReconModal(item) {
  if (!item.resolvable || item.status === "pending") return;
  reconItem = item;
  reconSubmitting = false;
  $("recon-submit").disabled = false;
  $("recon-submit").textContent = "確定結案";
  $("recon-usage-id").textContent = item.id;
  $("recon-modal-user").textContent = `${item.user.email} (#${item.user.id})`;
  $("recon-modal-status").textContent = item.status + (item.upstream_status ? ` (HTTP ${item.upstream_status})` : "");
  $("recon-modal-route").textContent = `${item.upstream || "—"} / ${item.model}`;
  $("recon-modal-amounts").textContent = `原收 ${trimPrice(item.original_cost_usd) || "0"} / 預扣 ${trimPrice(item.hold_usd) || "0"} 美元`;
  $("recon-modal-ref").textContent = item.supplier_ref || "—";
  $("recon-net-usd").value = trimPrice(item.original_cost_usd) || "0";
  $("recon-note").value = "";
  updateReconRefundPreview();
  bootstrap.Modal.getOrCreateInstance($("recon-modal")).show();
}

$("recon-preset-confirm").addEventListener("click", () => {
  if (!reconItem) return;
  $("recon-net-usd").value = trimPrice(reconItem.original_cost_usd) || "0";
  updateReconRefundPreview();
});

$("recon-preset-partial").addEventListener("click", () => {
  $("recon-net-usd").focus();
  $("recon-net-usd").select();
});

$("recon-preset-full").addEventListener("click", () => {
  $("recon-net-usd").value = "0";
  updateReconRefundPreview();
});

$("recon-net-usd").addEventListener("input", updateReconRefundPreview);

$("recon-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (reconSubmitting || !reconItem) return;
  const item = reconItem;
  const netUsd = $("recon-net-usd").value.trim();
  const note = $("recon-note").value.trim();
  const netMicro = toMicro(netUsd);
  if (netMicro === null || netMicro > item.original_cost_micro) {
    return showAlert("淨實收金額格式錯誤或超過原收金額");
  }
  if (!note) return showAlert("請填寫對帳備註");

  reconSubmitting = true;
  $("recon-submit").disabled = true;
  $("recon-submit").textContent = "結案中…";
  guarded(async () => {
    try {
      const res = await api(`/admin/api/reconciliation/${item.id}/resolve`,
        { method: "POST", body: { net_usd: netUsd, note } });
      bootstrap.Modal.getInstance($("recon-modal")).hide();
      showAlert(`用量 #${item.id} 已結案（${DECISION_LABELS[res.decision] || res.decision}，退款 ${trimPrice(res.refund_usd) || "0"} 美元）`,
        "success");
      await Promise.all([loadReconciliation(), loadOverview()]);
    } finally {
      reconSubmitting = false;
      $("recon-submit").disabled = false;
      $("recon-submit").textContent = "確定結案";
    }
  });
});

function renderReconciliation(data) {
  reconData = data;
  updateReconUpstreams(data.upstreams);
  const tbody = $("recon-list");
  $("recon-page-info").textContent = `第 ${data.page} / ${data.total_pages} 頁（共 ${data.total} 筆）`;
  $("recon-prev").disabled = data.page <= 1;
  $("recon-next").disabled = data.page >= data.total_pages;
  if (!data.items.length) return emptyRow(tbody, 10, "沒有符合條件的對帳紀錄");

  tbody.replaceChildren(...data.items.map((item) => {
    const statusCell = el("td", {},
      el("span", { class: "badge " + (item.is_long_pending ? "text-bg-secondary" : "text-bg-warning") }, item.status),
      item.upstream_status ? el("div", { class: "small text-body-secondary" }, `HTTP ${item.upstream_status}`) : null);

    const netRefundCell = item.resolved
      ? el("td", { class: "text-end font-monospace small" },
          el("div", {}, trimPrice(item.net_cost_usd) || "0"),
          el("div", { class: "text-success" }, `退 ${trimPrice(item.refund_usd) || "0"}`))
      : el("td", { class: "text-end font-monospace small text-body-secondary" }, "—");

    const noteCell = item.resolved
      ? el("td", { class: "small" },
          el("div", {}, `${DECISION_LABELS[item.decision] || item.decision}：${item.note || ""}`),
          item.refund_ledger ? el("div", { class: "text-body-secondary font-monospace" },
            `帳本 #${item.refund_ledger.id} (+${trimPrice(item.refund_ledger.amount_usd) || "0"})`) : null)
      : el("td", { class: "small text-body-secondary" }, item.is_long_pending ? `超過 ${data.pending_minutes} 分鐘未結算` : "待對帳");

    const actionCell = item.resolvable
      ? el("td", { class: "text-end text-nowrap" }, el("button", {
          class: "btn btn-sm btn-outline-primary", type: "button", onclick: () => openReconModal(item),
        }, "對帳結案"))
      : el("td", { class: "text-end small text-body-secondary text-nowrap" },
          item.status === "pending" ? "進行中（不可結案）" : "已結案");

    return el("tr", {},
      el("td", { class: "font-monospace" }, item.id),
      statusCell,
      el("td", { class: "small" }, el("div", {}, item.user.email), el("div", { class: "text-body-secondary" }, `#${item.user.id}`)),
      el("td", { class: "small" }, el("div", {}, item.upstream || "—"), el("div", { class: "font-monospace" }, item.model)),
      el("td", { class: "text-end font-monospace small" },
        el("div", {}, `預扣 ${trimPrice(item.hold_usd) || "0"}`),
        el("div", {}, `原收 ${trimPrice(item.original_cost_usd) || "0"}`),
        item.excess_usd ? el("div", { class: "text-danger" }, `超額未收 ${trimPrice(item.excess_usd)}`) : null,
        item.upstream_cost_usd !== null ? el("div", { class: "text-body-secondary" }, `上游 ${trimPrice(item.upstream_cost_usd) || "0"}`) : null),
      netRefundCell,
      el("td", { class: "small" }, fmtTime(item.created_at)),
      el("td", { class: "small font-monospace" }, item.supplier_ref || "—"),
      noteCell,
      actionCell);
  }));
}

async function loadReconciliation() {
  const data = await api(`/admin/api/reconciliation?${reconQuery()}`);
  renderReconciliation(data);
}

$("recon-filters").addEventListener("submit", (event) => {
  event.preventDefault();
  reconPage = 1;
  guarded(loadReconciliation);
});

for (const id of ["recon-resolution", "recon-status", "recon-upstream"]) {
  $(id).addEventListener("change", () => {
    reconPage = 1;
    guarded(loadReconciliation);
  });
}

$("recon-prev").addEventListener("click", () => {
  if (reconPage > 1) {
    reconPage -= 1;
    guarded(loadReconciliation);
  }
});

$("recon-next").addEventListener("click", () => {
  if (reconData && reconPage < reconData.total_pages) {
    reconPage += 1;
    guarded(loadReconciliation);
  }
});

// ---------------------------------------------------------------- 分頁

// ---------------------------------------------------------------- 轉帳審核

async function loadBankTopups() {
  let data;
  try {
    data = await api("/admin/api/bank-topups");
  } catch (err) {
    // 靜態檔可能比後端先更新。舊版尚無轉帳審核 API。
    if (err.status !== 404) throw err;
    document.querySelector('[data-bs-target="#tab-bank"]').parentElement.classList.add("d-none");
    return;
  }
  $("bank-badge").textContent = data.pending.length;
  $("bank-badge").classList.toggle("d-none", !data.pending.length);
  const rows = [...data.pending, ...data.recent];
  const tbody = $("bank-topup-list");
  if (!rows.length) return emptyRow(tbody, 8, "還沒有轉帳回報");
  tbody.replaceChildren(...rows.map((r) => el("tr", {},
    el("td", {}, r.id),
    el("td", {}, r.email),
    el("td", { class: "text-end font-monospace" }, r.amount_twd),
    el("td", { class: "font-monospace" }, r.last5,
      r.similar ? el("span", { class: "badge text-bg-danger ms-1" }, `另有 ${r.similar} 筆相同`) : null),
    el("td", { class: "text-end font-monospace" }, trimPrice(r.credit_usd)),
    el("td", { class: "small" }, fmtTime(r.created_at)),
    el("td", {}, { pending: "待確認", approved: "已入帳", rejected: "已退回" }[r.status] || r.status),
    el("td", { class: "text-end text-nowrap" }, r.status !== "pending" ? null : [
      ["確認入帳", "approve", "btn-primary"], ["退回", "reject", "btn-outline-danger"],
    ].reduce((box, [label, action, style]) => {
      box.append(el("button", { class: `btn btn-sm ${style} ms-1`, type: "button",
        onclick: (event) => decideTopup(r, action, label, event.target) }, label));
      return box;
    }, el("span"))),
  )));
}

function decideTopup(row, action, label, button) {
  const warning = action === "approve" && row.similar ? "另有相同金額與末五碼的回報，請核對此筆款項尚未入帳。\n" : "";
  if (!confirm(`${warning}${label}：${row.email} NT$${row.amount_twd}（末五碼 ${row.last5}）？`)) return;
  button.disabled = true;
  guarded(async () => {
    try {
      await api(`/admin/api/bank-topups/${row.id}/${action}`, { method: "POST", body: { review_token: row.review_token } });
      showAlert(`已${label} #${row.id}`, "success");
    } finally {
      await loadBankTopups();
    }
  });
}

$("bank-refresh")?.addEventListener("click", () => guarded(loadBankTopups));

const LOADERS = { "#tab-overview": loadOverview, "#tab-bank": loadBankTopups, "#tab-revenue": loadRevenue, "#tab-models": openModels,
                  "#tab-referral": () => Promise.all([loadReferral(), loadInviters()]),
                  "#tab-users": loadUsers, "#tab-reconciliation": loadReconciliation };
for (const button of document.querySelectorAll('[data-bs-toggle="tab"]')) {
  button.addEventListener("shown.bs.tab", () => guarded(LOADERS[button.dataset.bsTarget]));
}
guarded(loadOverview);
if ($("bank-refresh")) guarded(loadBankTopups);  // 分頁上的待審數量
