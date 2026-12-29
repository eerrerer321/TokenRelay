# AI 模型轉發站

類似 OpenRouter 的私人練習專案：站方發 API key 給使用者，使用者在 Cherry Studio 這類工具裡
把它設成自訂的 OpenAI 相容 provider；站方依使用的模型轉發給上游，並從使用者的 USDT/USDC
儲值餘額扣款。

- 設計與資料流：[docs/設計.md](docs/設計.md)
- 已防護與尚未防護的攻擊手法：[docs/攻防清單.md](docs/攻防清單.md)
- 正式上線（Windows + win-acme HTTPS、開機自動啟動、備份）：[docs/部署.md](docs/部署.md)
- 換一台電腦當主機（要帶哪些檔案、新電腦要做哪三件事）：[docs/部署.md 第 7 節](docs/部署.md#7-換主機搬到另一台電腦)

## 第一次啟動

已有使用者或帳本的舊站請先看[升級與還原](docs/部署.md#6-舊站升級與還原)，不可直接用空資料庫取代舊帳。

以下指令都在專案根目錄、PowerShell 執行。

**1. 安裝套件**（開發機已經裝好，可以跳過；換電腦時才需要）

```powershell
python -m venv .venv
```
```powershell
.venv\Scripts\Activate.ps1
```
```powershell
pip install -r requirements.txt
```

**2. 建立設定檔**：所有要填的東西都在 `config.ini` 這一個檔案裡。先從範本複製一份：

```powershell
Copy-Item config.example.ini config.ini
```

用記事本或 VS Code 打開 `config.ini`，至少要填：

- `[site]` 的 `invite_code`：站長邀請碼，至少 12 個字元（留空 = 關閉註冊）。設了就開放註冊，朋友不填邀請碼也能註冊
- `[upstream:deepseek]` 的 `api_key`：上游給你的真實 API key
- `[model:deepseek-chat]` 的價格：你要賣給朋友的價格（美元 / 100 萬 tokens）

每個欄位的意思都寫在檔案的註解裡。要接其他上游、開放其他模型，就複製整個 `[upstream:...]`、`[model:...]` 區段改名稱。

> `config.ini` 已列在 `.gitignore`，不會進 git。裡面有上游的真實 key：**不要傳給別人、不要貼到聊天室、不要截圖**。外流了就到上游後台把 key 作廢重發。

幾個要注意的設定：

- 想開放圖片輸入，就把 `image_tokens` 設成「一張圖最多算幾 token」。數字要查上游文件的最壞情況，各家差很多；0 = 不接受圖片。夾帶圖片的對話請求整包上限是 `[site] max_image_body_bytes`（預設 20MB），圖片以外的內容仍受 `max_body_bytes`（預設 1MB）限制。
- `cached_input_price`：快取命中的輸入改收這個價格（不能高於 `input_price`）。長對話、agent 會一直重送前面的內容，上游（例如 DeepSeek、OpenAI）認出重複的部分會打折並回報命中數。留空 = 不打折，差價全歸站方；要不要讓利給朋友由你決定。
- OpenAI 的新模型要把 `max_tokens_field` 改成 `max_completion_tokens`。
- 為了避免額外計費，請求參數採白名單制（清單在 [docs/設計.md](docs/設計.md) 5.4）。朋友的工具如果送了白名單外的參數（例如 DeepSeek 的 `thinking`），會收到 400 並看到是哪個參數。確認那個參數不影響計費後，再加進 `app/relay.py` 的白名單。
- 如果上游是 OpenRouter，它可能因為 `tools`、`response_format` 改選較貴的供應商；售價要抓最貴的那家（見攻防清單 B）。
- 上游有特別要求時（opencode Go 是一個例子，`config.example.ini` 裡有整段範例）：
  - `headers`：每個請求固定附加的標頭，寫成一行 JSON，例如 `{"User-Agent": "my-relay/1.0"}`。驗證用的標頭（`Authorization`、`x-api-key` 等）由站方自己設定，不能寫在這裡。
  - `api_key_2`、`api_key_3`…：同一個上游有多個訂閱時，把其他 key 依序填在 `api_key` 下面，組成共用池。
    - 每位使用者固定用同一把，24 小時內有用過就一直沿用，重啟也不會換；超過 24 小時沒用才重新分配給使用者最少的那把。
    - 上游回 401、402、403、429 時換下一把重送，只收一次費，之後固定用新的那把。逾時和 5xx 不換 key 重送，避免上游重複收費。
    - 換 key 會寫進紀錄檔，只寫 `api_key_2` 這類名稱，不寫 key 本身。
  - 免費優先：在 `[model:...]` 填 `free_upstream`、`free_upstream_model`（範例在 `config.example.ini`），對話請求會先送免費上游，不行才走 `upstream`。
    - 額度用完、連不上或出錯時，免費上游會先休息（照上游的 `Retry-After`，沒給就 10 分鐘），這段期間所有使用者直接走付費上游。400、413、422 只有該請求改走付費。
    - 免費上游沒有的格式（`/v1/responses`、`/v1/messages`）直接走付費上游。串流開始後才出錯不會切換。
    - 對使用者的售價不變，只收一次費；收益試算會把這些請求列在免費上游，進價記 0。
    - 免費上游沒回報快取命中時，使用者的輸入會全部照 `input_price` 收，長對話可能比走付費上游貴。
  - `anthropic_auth = bearer`：上游的 Anthropic 入口要用 `Authorization: Bearer` 帶 key（預設是 Anthropic 官方的 `x-api-key`）。
  - `session_header`：上游要「對話 ID」時填標頭名稱（例如 `x-opencode-session`）。使用者的工具有帶同名標頭就沿用，但會先混入使用者 ID 再雜湊，不同使用者不會撞在一起，原始值也不會送到上游；沒帶就每把 key 固定一個。Claude Code、Codex 各自的原生對話標頭**不會**轉送。
- 設定檔打錯字（名稱、區段、數值格式）會在啟動時直接報錯，並指出是哪個區段的哪個名稱。改完設定要重啟伺服器才會生效。

確認設定檔讀得進來、模型和價格正確：

```powershell
python -m app.cli list-models
```

**3. 啟動**（只能用單一 worker，原因見攻防清單 C）

```powershell
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

**4. 註冊並拿 key**：瀏覽器打開 http://127.0.0.1:8000/
1. 「註冊」分頁：填 email、密碼，邀請碼選填
2. 登入後到「API Key」頁建立一把 `sk-` 開頭的 key（只會顯示這一次）
3. 網頁上還有：儲值（含收款 QR code）、模型與價格、用量紀錄、帳本、邀請回饋。登入「邀請回饋」可複製個人碼、查看邀請人數及最近 100 筆回饋。新朋友註冊時填入，或註冊後 7 天內補填一次，之後不能改綁；站長碼一樣享折扣，但沒有推薦人、不發回饋。

建議到「帳號安全」開啟兩步驟驗證（2FA）。確認密碼後，用驗證 App 掃描 QR code，輸入 6 位數驗證碼完成設定。將只顯示一次的 10 組備用碼分開離線保存，每組限用一次。開啟後，登入與重設密碼都需要驗證碼或備用碼。API 請求仍只憑金鑰驗證，金鑰外洩請立即停用並重建。

設定 QR code 只在產生它的那次登入有效，請於 5 分鐘內確認。開啟或關閉 2FA 會登出其他裝置，站長代為解除會登出所有裝置。變更前收到的密碼重設連結都會失效。

**5. 先測試連線（不扣款）**

本站已關閉 `/docs`、`/redoc` 與 `/openapi.json`。在自己的電腦用 PowerShell 7 執行下列本機測試，等提示出現才輸入本站金鑰，避免金鑰留在指令歷史。不要把金鑰貼到第三方測試服務。

```powershell
Invoke-RestMethod -Method Get -Uri 'http://127.0.0.1:8000/v1/models' -NoProxy -MaximumRedirection 0 -AllowUnencryptedAuthentication -Authentication Bearer -Token (Read-Host '本站 API Key' -AsSecureString)
```

`-AllowUnencryptedAuthentication` 僅供本機回送位址使用。遠端請登入可信任的 HTTPS 站台，從「工具設定」複製該站指令並核對網域。指令不跟隨重新導向。回傳 `object` 為 `list` 表示本站接受金鑰，`data` 列出開放的模型（可為空）。這個查詢不呼叫上游，無法驗證推論、工具呼叫或餘額。401 請檢查金鑰，404 請檢查路徑。

**6. 測試付費請求前，站長可在本機開發站給自己測試額度**（不用真的儲值）

```powershell
python -m app.cli credit --email 你的email --usd 5 --note 測試 --operation-id trial-credit-001
```

**7. 在工具裡設定**

登入「工具設定」，選擇本站列出的對話模型。OpenAI 相容工具的 Base URL 與 Codex CLI 的 `base_url` 通常填 `https://你的站台/v1`（本機為 `http://127.0.0.1:8000/v1`）。會自行補 `/v1` 的工具及 Claude Code 的 `ANTHROPIC_BASE_URL` 填站台根網址，確認最後的請求路徑只有一個 `/v1`。請使用本站發的金鑰，僅在可信任的本機工具中設定，確認目的地為本站。

「工具設定」依登入後的 `/api/models` 選擇範例。所有 `kind=chat` 模型都有 Chat Completions 的 JSON 請求範例。純聊天模型（`tools=false`）請關閉代理模式，不送 `tools`。Codex CLI 範例需要 `tools` 和 `responses` 都為真，Claude Code 範例需要 `tools` 和 `messages` 都為真。請勿僅憑 `/v1/models` 中出現模型名稱就推斷工具相容性。 OpenCode 與 Hermes 範例的思考程度由站方每天從公開的 models.dev 依上游網址與模型名稱查得（`app/model_efforts.py`），查不到就不寫。

## 其他 API：Claude Code、Codex CLI、embeddings、圖片、語音

| 使用者打的 API | 誰會用 | 模型的 `kind` | 上游要求 | 計費 |
|---|---|---|---|---|
| `/v1/chat/completions` | Cherry Studio 等大部分工具 | `chat`（預設） | OpenAI 相容 | 輸入／快取／輸出 token |
| `/v1/responses` | Codex CLI | `chat` | `[upstream]` 設 `responses = true` | 同上 |
| `/v1/messages` | Claude Code（Anthropic 格式） | `chat` | `[upstream]` 填 `anthropic_base_url` | 同上（讀快取的 token 用快取價，寫快取照一般輸入價） |
| `/v1/embeddings` | 知識庫、RAG | `embedding` | OpenAI 相容 | 只收輸入 token |
| `/v1/images/generations` | 產生圖片 | `image` | OpenAI 相容 | `image_price` × 張數（一次只能 1 張） |
| `/v1/audio/speech` | 文字轉語音 | `speech` | OpenAI 相容 | `input_price` × 字元數 / 100 萬 |

站方不做格式轉換：上游原生支援哪種格式，才開放那種 API。語音轉文字（`/v1/audio/transcriptions`）**還沒做**。

請求的 `model` 使用本站 `/v1/models` 列出的名稱。一般及串流回應中的 `model` 保留上游原值，可能與本站名稱不同。後續請求請沿用本站名稱。

以下網址、模型名均為占位範例，請以「工具設定」產生的內容為準。透過本機密鑰管理工具提供環境變數，避免把金鑰寫進專案或指令。命令列工具可能讀寫檔案、執行指令並傳送專案內容，請先檢查權限。

2026-12-18 在本機套用「工具設定」產生的參數，以測試金鑰連到轉發站。Codex CLI 0.179.0 經 `/v1/responses`、Claude Code 2.1.351 經 `/v1/messages` 各完成一次串流，兩者都收到模擬上游回傳的指定文字。Claude Code 使用 `--bare`，只提供 Read 工具。這輪未執行工具，正式上游、其他版本及完整工具操作仍須分別驗證。

**Claude Code**：建立獨立的 `~/.claude/relay-settings.json`（Windows：`%USERPROFILE%\.claude\relay-settings.json`），用 `claude --settings ~/.claude/relay-settings.json` 啟動。不要寫進 `settings.json` 或把 `ANTHROPIC_AUTH_TOKEN` 設成全域環境變數，否則原本的 Claude 登入會被蓋掉：

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://relay.example.com",
    "ANTHROPIC_AUTH_TOKEN": "YOUR_RELAY_KEY",
    "ANTHROPIC_MODEL": "YOUR_MESSAGES_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "YOUR_MESSAGES_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "YOUR_MESSAGES_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "YOUR_MESSAGES_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL": "YOUR_MESSAGES_MODEL",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ENABLE_TOOL_SEARCH": "false"
  }
}
```

- Claude Code 會自己在後面接 `/v1/messages`，所以網址**不要**加 `/v1`。核對網址後，在這個檔案的 `ANTHROPIC_AUTH_TOKEN` 填本站金鑰（Bearer 驗證），檔案勿分享或提交到 Git。
- 背景小任務、子代理會用 haiku／sonnet 等別名，全部指到站方有開放的模型，不然那些請求會收到「模型不存在」。
- 設定 `ENABLE_TOOL_SEARCH=false` 可避免工具搜尋加入本站不支援的 `defer_loading`。
- `cache_control`、`context_management`、`service_tier: "auto"` 會被站方拿掉（前者避免上游收「寫入快取」的較高費用，後者要 beta 標頭才能用）；`anthropic-beta` 標頭不轉送；上游代執行的工具（web search、code execution）、PDF 文件、`speed: "fast"`（兩倍價）會被拒絕，所以 Claude Code 內建的 WebSearch 不能用。
- 站方沒有 `/v1/messages/count_tokens`，請求會收到 404（不收費），後續行為取決於工具版本。

**Codex CLI**（0.134.0 以上）：建立獨立的 `~/.codex/relay.config.toml`（Windows：`%USERPROFILE%\.codex\relay.config.toml`），key 放在環境變數 `RELAY_CODEX_API_KEY`，用 `codex --profile relay` 啟動。不要寫進 `config.toml`，否則原本登入的 GPT 模型也會全部送到本站：

```toml
model = "YOUR_RESPONSES_MODEL"
model_provider = "relay"
web_search = "disabled"

[model_providers.relay]
name = "AI 模型轉發站"
base_url = "https://relay.example.com/v1"
env_key = "RELAY_CODEX_API_KEY"
wire_api = "responses"
```

- `web_search = "disabled"`：Codex 的 web search 是上游代執行的工具，站方會拒絕。
- `store` 一律被改成 false，`previous_response_id` 不支援（Codex 預設就不用它）；`prompt_cache_retention` 和 `client_metadata`（Codex 附上的用戶端識別資訊）會被拿掉，不轉給上游。
- 新版 Codex 的 `shell` 工具有開放，但只限 `environment` 是 `{"type": "local"}`（指令在使用者電腦上跑）；在上游容器裡跑的 `container_auto`／`container_reference` 會另外計費，一律拒絕。子代理工具包在 `namespace` 裡，裡面的工具照同一份白名單檢查。
- `apply_patch` 這類其他內建工具還沒開放：遇到「不支援的工具類型」錯誤時，錯誤訊息會寫出是哪一種。

## 改用 PostgreSQL

預設用 SQLite（`dev.db`）就能跑。要改用你電腦上的 PostgreSQL 18，先用 postgres 管理員帳號建好資料庫：

```powershell
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -c "CREATE USER relay WITH PASSWORD '換成你的密碼';" -c "CREATE DATABASE relay OWNER relay;"
```

再把 `config.ini` 的 `[site]` 裡的 `database_url` 改成 `postgresql+asyncpg://relay:你的密碼@localhost:5432/relay`。資料表會在啟動時自動建立。

**舊站升級前請先備份與核帳。** 新站會在空庫建表並記下鏈名與鏈 ID。既有帳本須先[在副本驗證升級](docs/部署.md#6-舊站升級與還原)，再用 `bind-environment` 綁定原環境。版本、必要表或欄位不相容會拒絕啟動；請保留原庫，勿刪庫重建。

## 儲值設定（方案 B）：先在 BSC 測試網練習

測試網上的幣是免費領的假錢，流程跟正式網一模一樣。`config.example.ini` 已經預先填好測試網的 RPC 和兩個測試代幣的合約，你只要補收款地址。

> 掃鏈程式已經對真的 BSC 測試網跑過：能讀到真實的轉帳紀錄，金額、合約、小數位數都正確。「付款 → 對上訂單 → 加餘額」這一整段，還要你用錢包實際轉一次才算驗證完。

1. **錢包加入 BSC 測試網**：在 MetaMask 新增網路，Chain ID `97`，RPC 用 `config.ini` 裡的 `rpc_url`，代幣符號 `tBNB`。
2. **準備兩個帳號**：在 MetaMask 再開一個帳號。
   - 收款帳號：把它的地址填進 `config.ini` 的 `[chain]` → `receive_address`。只要地址，**不要**填私鑰或助記詞。
   - 付款帳號：用來模擬朋友付款。
3. **領測試幣**：付款帳號到 [BNB Chain 官方水龍頭](https://docs.bnbchain.org/docs/bsc-faucet)（免費發測試幣的網站）領 tBNB（付手續費用）和測試 USDT／USDC。水龍頭可能有領取條件，以頁面為準。
4. **核對代幣合約**：在 MetaMask 點領到的代幣 → 代幣詳情，看它的合約地址，要跟 `config.ini` 的 `[token:USDT]`／`[token:USDC]` 的 `contract` 一樣。測試網有好幾種「USDT」，不一樣就把設定檔改成你實際拿到的那個，不然掃不到。
5. **重啟伺服器**：第一次掃描成功前會暫停建單。若建單回 503，請看本機後台的最後成功時間及積壓區塊，核對鏈 ID、區塊時間及節點是否支援 `eth_getLogs`。紀錄不顯示節點網址或原始錯誤。舊訂單可繼續查詢。
6. **試一次儲值**：在網頁的「儲值」頁建立訂單 → 從付款帳號轉「完全相同」的金額（含小數點後 4 位）到顯示的收款地址（可以用錢包掃 QR code，金額要自己輸入） → 等 15 個區塊確認（不到半分鐘）加上掃描間隔，就會到帳，網頁會自動更新狀態和餘額。

換成**正式網**：先準備全新、獨立的正式資料庫與收款地址，切換 `database_url`，不要複製測試帳本。將 `[chain]` 設為正確的 `name` 和 `chain_id`（BSC 正式網 56，測試網 97），核對正式合約、精度及可查轉帳紀錄的 RPC。節點網址可能含金鑰，不能分享。先用受控訂單查核入帳與對帳流程，再開放儲值。

金額對不上的轉帳（例如忘了打尾數）會留給人工處理：

```powershell
python -m app.cli list-unmatched
```
```powershell
python -m app.cli assign-transfer --id 轉帳編號 --email 使用者email
```

## 站長後台與管理指令

伺服器跑起來之後，在**同一台電腦**開 http://localhost:8000/admin （不用帳密，別台電腦開會是 404）：

- 總覽：使用者餘額合計、近 30 天收入、收款錢包目前的 BNB／USDT／USDC 餘額
- 收益試算：今天（台灣時間 00:00 起）、過去 7 天、過去 30 天，依上游與模型列出「向使用者收多少、上游花多少、毛利」。
  上游有回報實際花費（opencode、OpenRouter）就用回報值；沒有就用模型的進價 × token 數估算；進價沒填或上游沒回用量的請求列為「不知道」，不算進毛利。
  opencode Go 額度內的請求另外列出用掉多少方案額度。待核對的預扣先保留，結案再認列。
- **邀請回饋**：在 `/admin` 設定推薦人回饋比例（朋友實際扣款的 3%，填 0 暫停）、受邀者折扣（預設 2%，也就是 98 折）與每位邀請人的月上限（預設 20 美元）。存檔後從下一筆預扣生效，不重算舊帳。只回饋直接邀請人，直接加進站內餘額。
  例如朋友用掉定價 10 美元，實際扣款 9.80 美元，推薦人得 **0.294 美元**，站方實收 9.506 美元。不看上游成本，儲值和調帳都不發。待核款只在結案後按最終實收計算。
  關閉 `[site] invite_code` 會停止所有新註冊，但不影響已綁定的帳號。升級前請先看[舊站升級與還原](docs/部署.md#6-舊站升級與還原)。
- 模型與價格：開關模型、改售價和快取價、記錄進價並一鍵「售價 = 進價 × 倍數」、從上游載入模型清單（OpenRouter 會附進價）。
  上游是 OpenCode Go 時，訂閱能用的模型會自動全部列出，打開開關就以表上的建議售價開放：進價取最貴的情況（尖峰、超過長度門檻），
  售價至少 4 折，額度少的模型再往上調到扣掉受邀折扣和推薦回饋後仍保本。圖片輸入預設不開，要開就按「編輯」填 `image_tokens`。
  存檔會直接改寫 `config.ini` 的那幾行（註解不動，舊版存成 `config.ini.bak`），不用重啟
- 使用者：產生重設密碼連結（重設成功會作廢所有舊連結並登出所有裝置）、手動調整餘額。CLI 調整時每筆新業務要給不同的 `--operation-id`；網路中斷重試同一筆時，沿用相同編號與內容。
- 異常對帳：用量不明、上游逾時、當機遺留或超過預扣時，比對供應商帳單，在原用量上確認應收、部分退款或全退。每筆只可結案一次，不要另用一般調帳重複退款。若顯示 `over_hold`，同一上游的該模型會暫停接單，查明原因並修正價格或限制後再結案。

有設 `[smtp]` 的話，客戶可以在登入頁按「忘記密碼？」自己收信重設。
`[site] daily_upstream_limit_usd` 依台灣日期檢查站方預算。啟用前請先填好各模型最壞情況的進價，無法安全估算或預算不足會回 503。跨日仍在執行的請求要保留預算。供應商實際回報仍可能高於預估，請在供應商端另設支出限制。

其他功能用指令：

```powershell
python -m app.cli --help
```

## 測試

`node --check app/static/app.js` 檢查 JavaScript 語法。下列 pytest 測試涵蓋站內 API、模擬上游與靜態檔案檢查。瀏覽器實際複製、不同版本的用戶端與真實上游推論需另行驗證。

```powershell
python -m pytest
```

預設用暫存的 SQLite。要在 PostgreSQL 上跑，設定 `TEST_DATABASE_URL`，並指向一個**專門給測試用、可以清空**的資料庫（測試會刪光裡面的資料）：

```powershell
$env:TEST_DATABASE_URL = "postgresql+asyncpg://relay:密碼@localhost:5432/relay_test"; python -m pytest
```

## 時間

API 回傳的時間都是 UTC（結尾的 `Z`）。台灣時間 = UTC + 8 小時。
