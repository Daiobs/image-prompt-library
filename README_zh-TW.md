# Image Prompt Library

**收藏圖片，保留提示詞，接著創作。** 一個以本機為主的工作區，讓你收集圖片參考、整理私人圖庫、生成圖片，並透過 Agent 反覆完善想法。

[![CI](https://github.com/Daiobs/image-prompt-library/workflows/CI/badge.svg)](https://github.com/Daiobs/image-prompt-library/actions/workflows/ci.yml)
[![License: AGPL-3.0-or-later](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue)](LICENSE)

[English](README.md) · **繁體中文** · [简体中文](README_zh-CN.md)

[功能](#功能) · [快速開始](#快速開始) · [API 與圖片設定](#api-與圖片設定) · [常見問題](#常見問題) · [文件](#文件)

圖庫使用本機 SQLite 與圖片檔案。儲存、瀏覽、搜尋和整理不需要生成服務帳號；選用的 AI 功能會把請求送到所選供應商的伺服器處理。

> **獨立維護：** 由 [Daiobs](https://github.com/Daiobs/image-prompt-library) 維護，基於 [EddieTYP/image-prompt-library](https://github.com/EddieTYP/image-prompt-library) **v0.11.2**。本倉庫目前以原始碼維護，尚未提供發行安裝程式。請勿使用上游安裝或更新程式覆蓋此版本。本 README 描述隨附的原始碼，不代表每項功能都已包含在公開發行版或你目前安裝的副本中。詳見[維護與啟動說明](docs/INDEPENDENT_MAINTENANCE.md)。

上游歷史：[v0.11.0 — Grok OAuth](docs/releases/v0.11.0.md) 與 [v0.11.2 — 直接 Images 請求](docs/releases/v0.11.2.md) 保留原專案的歷史發行說明，並非本獨立倉庫的目前發行版。請依上方原始碼維護步驟操作，不要執行上游安裝或更新指令。

<details>
<summary>📷 預覽圖庫——歷史公開截圖</summary>

![Library 中儲存的圖片與提示詞卡片](docs/assets/screenshots/local-app-library-overview.jpg)

![依收藏集排列的 Explore 畫面](docs/assets/screenshots/local-app-explore.jpg)

![參考卡片詳情：圖片、提示詞語言版本與來源](docs/assets/screenshots/local-app-detail.jpg)

這些既有截圖使用公開範例素材，呈現較早的圖庫畫面，並非最新的畫廊或 Agent 介面。新圖庫預設為空。

</details>

## 功能

| 工作區 | 可以做什麼 |
| --- | --- |
| **Explore** | 依收藏集瀏覽參考圖、搜尋及排序，再開啟圖片並複製提示詞。 |
| **Library** | 管理圖片／提示詞卡片、語言版本、標籤、收藏集、我的最愛與垃圾桶。 |
| **畫廊（Gallery）** | 提交圖片請求、查看佇列與歷史、比較結果，將選定的圖片收錄至 Library。 |
| **Agent** | 討論想法、由圖片反推提示詞，透過保存的對話與分支繼續創作。 |

### 🗂️ 收錄與整理

- **快速收錄**可將單張圖片連同提示詞及來源一起儲存。從瀏覽器收集內容時，可使用[本機 Chrome 側邊欄擴充功能](docs/BROWSER_CAPTURE.md)。
- **一張卡片可保存多張圖片**，包括結果圖和參考圖。在完整編輯器中上傳、拖放或貼上圖片檔案，選擇封面、調整順序，儲存前先預覽變更。文字欄位仍可正常貼上文字。
- 原始提示詞與翻譯可放在同一卡片，切換語言版本後閱讀或複製。啟用範本功能時，可在重用的生成提示詞中加入 `{{variables}}`，例如 `{{subject}}`。
- 搜尋標題、提示詞、標籤、收藏集、來源及備註；將關鍵字與 `tag:portrait`、`collection:architecture`、`sort:title` 等**結構化搜尋條件**搭配使用。也可調整排序，切換 Library 條目按直向或橫向順序排列；卡片內部始終是圖片在上、文字在下。
- 選取多張卡片後執行批次操作。**Tag** 會建議現有標籤；**Move** 可搜尋收藏集。收藏、封存或移至垃圾桶時，不必逐張編輯。
- **垃圾桶**保留已刪除卡片的圖片、提示詞和順序，方便還原。永久刪除需要另外確認，會移除記錄與圖片關聯；圖片檔案仍留在磁碟上，因此不會立即釋放空間。垃圾桶功能推出前已刪除的記錄不會自動復原。

### 🎨 生成與收錄

在**畫廊**輸入提示詞，選擇供應商與模型，並視需要從 Library、歷史記錄，或上傳、貼上、拖放的圖片檔案加入參考圖。選擇生成 1 張或一組 3／5／10 張圖片，再於**畫廊**查看目前及歷史任務。

- 檢視原圖、提示詞、請求參數與實際回傳尺寸；在燈箱中縮放、平移，或將選定的原圖下載為 ZIP。
- **另存為新項目**、附加至未經修改的來源卡片，或將後續結果加入第一張已收錄結果所建立的卡片。
- 還原請求後再次嘗試，或選擇**在 Agent 中繼續**，將圖片帶入對話。加入參考圖不會自動送出請求。
- 畫廊與 Agent 使用**同一套伺服器端生成佇列與 Library**，不需要第二個資產資料庫或額外的 Node 服務。
- **清理圖片**會清理符合條件、尚未收錄的結果檔案，並將它們從畫廊隱藏；任務記錄與原始請求仍保留在歷史中。這不等於「刪除記錄」，已收錄至 Library 的資產與受保護的參考圖會保留。

歷史記錄首次載入 48 筆，預設顯示**全部狀態**；可篩選進行中、成功、已收錄或失敗，瀏覽器會記住選擇。成功包含已收錄的結果；已清理的圖片不出現在畫廊及其計數中。關鍵字搜尋涵蓋已載入的頁面，按**載入更多**可查看更早的記錄。分頁內的中繼資料快取可在重新整理時暫時顯示前次清單，有效期最長 30 分鐘；其中不含圖片內容或憑證，也無法自行提交請求。

已生成的圖片若因本機資料庫登記失敗而待恢復，可在原任務點擊**恢復本地結果**，無須再次付費生成。匯入草稿會先驗證全部暫存圖片，再一次提交完整條目。詳見[本機結果恢復與匯入安全](docs/LOCAL_RESULT_RECOVERY.md)。

### 💬 與 Agent 協作

Agent 將對話、訊息分支和圖片參考保存在本機伺服器。編輯或重新生成訊息會建立分支，原有分支仍保留。你可以搜尋已儲存的對話、將生成圖片用作參考，或從結果返回來源對話。

- **在對話中自然延續任務。** 目前任務、工作提示詞版本與圖片角色由對話背後維護，不必填寫獨立任務表。需要舊圖時會依具體來源取回，不會只因舊問題尚未解決就附上全部歷史圖片；原文、原圖與分支仍保留。
- **從選定的提示詞區塊直接生圖。** 使用該區塊的原文、已確認的參考圖與目前可見的圖片設定。Hybrid 直接進入所選圖片 Provider 佇列，不額外請求文字模型規劃；Native 使用其圖片工具。圖片重試沿用實際執行的提示詞與凍結參考圖；結果未知時應核對原回執，不會自動重播。詳見[確認提示詞與重試邊界](docs/AGENT_CONFIRMED_RECIPES.md)。
- **明確選擇複製圖片或提示詞。** 成功圖片卡片分別提供複製圖片與複製生成提示詞。剪貼簿轉換不會取代原始檔案；需要原始位元組與中繼資料時請使用下載。
- **了解失敗原因後再嘗試。** 詳情區分上傳限制、HTTP 413 請求大小拒絕、供應商錯誤與結果未知。顯示可用的供應商錯誤碼與去除敏感資料後的簡短說明，不猜測未提供的原因。Agent 參考圖支援 PNG、JPEG、WebP，每張不超過 **30 MiB 與 20,000,000 像素**；不支援的格式與無法解碼的檔案會分別提示。
- 選擇相容的 API 設定檔與完整的**文字模型 ID**。Hybrid 模式透過 Responses 處理文字與工具，再使用選定的圖片協定連線建立圖片任務；Native 模式接收 Responses 圖片工具的結果。供應商必須支援所選路徑。
- **持續生圖模式預設關閉。** 你可以只授權某一輪生成圖片，或明確開啟生圖模式，讓目前對話之後送出的訊息也能生成圖片。每次請求仍會固定其圖片數量及模型步數上限。網路搜尋需要另外設定，並逐輪授權。
- 預設為 **Enter 送出**、**Shift+Enter 換行**，輸入法組字時不會送出。伺服器接受請求後會清空文字與參考圖，保留圖片設定；畫廊和 Agent 的輸入偏好可分別調整。
- **使用畫廊圖片設定**會將有效的圖片連線與參數複製至 Agent 草稿，不會啟用生圖，也不會改動兩邊的提示詞。OAuth 與原生 Responses 圖片工具路徑不能以此方式替換。
- 內建的 `image-prompt-reverse` 與 `gpt-image` 指引協助分析圖片、改善提示詞及編輯圖片。這些是從固定來源版本改編、保留出處的文字章節，會在相關任務中載入；不會安裝或自動更新原始 skill 倉庫、執行其腳本，或授權生成圖片。詳見 [Agent 指引與授權](docs/agent-skills/README.md)。

Responses 的進度會串流至瀏覽器，無法串流時改用唯讀輪詢。重新整理或重新連線不會再次送出付費請求。**停止**會阻止新的呼叫；已送至上游的請求仍可能完成或計費。詳見[工作區行為與相容性限制](docs/PLAYGROUND.md)。

[離線預覽](docs/AGENT_PREVIEW.md)使用合成圖片與模擬供應商，驗證應用流程，不代表真實模型品質、供應商延遲或 Prompt Cache 效益已通過驗收。真實系統剪貼簿的圖片複製與貼上仍需依瀏覽器手動驗收，模擬剪貼簿測試不能取代這項驗收。

## 快速開始

需要 **Git、Python 3.10+**（建議 3.11）及 **Node.js 24** / npm。先選擇用途：

| 目標 | 指南 |
| --- | --- |
| 本機完整圖庫、畫廊與 Agent | [詳細快速開始（簡中）](docs/QUICK_START.md) |
| 關閉應用程式後，將 Library 原圖集中複製到新資料夾 | [匯出原圖（簡中）](docs/QUICK_START.md#把-library-原图集中导出到一个文件夹) |
| 隔離開發、除錯與測試 | [Development Guide](docs/DEVELOPMENT.md) |
| Cloudflare Pages / Vercel 公開展示 | [靜態 demo 部署（簡中）](docs/DEPLOYMENT.md#static-demo) |
| 伺服器完整應用 | [持久化伺服器（簡中）](docs/DEPLOYMENT.md#persistent-server)，可選 Tunnel + Access |

**首次取得原始碼**時使用新目錄；既有 checkout 或安裝版不要重新複製覆蓋：

```sh
git clone https://github.com/Daiobs/image-prompt-library.git
cd image-prompt-library
```

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install uv==0.12.16
$env:UV_PROJECT_ENVIRONMENT = Join-Path (Get-Location) '.venv'
.\.venv\Scripts\python.exe -m uv sync --locked --extra dev --inexact --python .\.venv\Scripts\python.exe
npm ci
npm run build
$env:IMAGE_PROMPT_LIBRARY_PATH = Join-Path $HOME 'ImagePromptLibrary'
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1
```

### macOS / Linux

```bash
python3 -m venv .venv
.venv/bin/python -m pip install uv==0.12.16
export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
.venv/bin/python -m uv sync --locked --extra dev --inexact --python .venv/bin/python
npm ci
npm run build
export IMAGE_PROMPT_LIBRARY_PATH="$HOME/ImagePromptLibrary"
.venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1
```

開啟 <http://127.0.0.1:8000/>；健康介面 <http://127.0.0.1:8000/api/health>
應回傳含 `"ok": true` 的 JSON。保持終端機開啟，以 `Ctrl-C` 正常停止。
先確認 8000 未被占用、同一圖庫沒有其他執行個體。直接啟動 `uvicorn`
不會自動載入 checkout 的 `.env`；憑證預設放在圖庫外的 `~/.image-prompt-library`。

新圖庫預設為空；先用**快速收錄**保存圖片與原始提示詞，不必設定 AI。
開發需同時隔離圖庫和憑證，使用 8010 後端、5177 前端；雙終端操作、測試和
備份說明見[快速開始](docs/QUICK_START.md)。

原始碼 clone 不會安裝全域管理指令；`image-prompt-library status`、
`image-prompt-library doctor` 僅管理既有安裝版，不管理上述終端機程序。
本倉庫尚未建立 Releases，維護依[原始碼說明](docs/INDEPENDENT_MAINTENANCE.md)進行。

### Cloudflare / Vercel 設定速查

**唯讀 demo**：專案根目錄為倉庫根目錄，安裝命令 `npm ci`，
建置命令 `npx tsc && npx vite build --mode demo --base /`，輸出 **`frontend/dist`**，
Node 選 24。Vercel Framework 選 **Other**，不要自動部署 FastAPI。
不需要模型 Key，不上傳私人圖庫。

這不是完整後端，不能寫入私人條目、使用 Gallery 生成或 Agent。
原 `npm run build:demo` 帶 `/image-prompt-library/` 子路徑；根網域使用上面的明確命令。
詳見 [Cloudflare](docs/DEPLOYMENT.md#cloudflare-pages) / [Vercel](docs/DEPLOYMENT.md#vercel)。

## API 與圖片設定

開啟**設定 → API → API Key 連線**，先選服務商/協定，再填名稱、Base URL、Key，
可**儲存前辨識模型**，也可手填。支援 `openai_compatible`（含 sub2api 等中轉）、
`gemini_native` 與 `seedream_native`。中轉亦可提供原生協定；不從模型名稱猜測協定，
不在失敗後自動切換路徑重送。保留 **ChatGPT / Codex OAuth**、實驗性的 **Grok OAuth**
及 **Default AI provider** 選擇。

| 設定 | 說明 |
| --- | --- |
| 模型清單 | 未儲存草稿可辨識模型；文字/圖片/待確認標籤依明確資訊。Seedream 是文件參考清單，不是 Key 驗證；手填 ID 仍保留。 |
| 文字與圖片 | Agent Hybrid 可分別選 Responses 文字連線及原生或相容圖片連線。Native Agent 仍使用 Responses 圖片工具，不自動改用 Gemini 文字介面。 |
| 修改連線 | 更換已填類型需要確認，取消保留輸入；舊 Key 不自動轉用到新地址或協定。文字模型不覆蓋預設圖片模型。 |
| 生成參數 | Gallery / Agent 依協定及模型設定尺寸、比例、品質、格式與原生選項。請求解析度不是回傳保證；原圖保留。 |
| 進階設定 | 地址規則、網路、協定傳輸分組，模型清單保留在主要流程。 |
| 授權 | 儲存不執行付費生成；未知結果或既有本機結果不自動重送。真實呼叫可能傳送素材並計費。 |

詳見 [API 連線](docs/API_CONNECTIONS.md)、[原生圖片協定](docs/NATIVE_IMAGE_PROVIDERS.md)
及 [OpenAI 相容設定](docs/OPENAI_COMPATIBLE.md)。讀取清單不代表模型權限、品質或帳單已驗證。

<details>
<summary>歷史截圖：選擇 Grok 帳號供應商</summary>

![生成供應商選單中選擇 Grok](docs/assets/screenshots/generation-grok-provider.png)

這張公開截圖早於目前分組的 API 設定介面。

</details>

## 隱私

- **私人提示詞與圖片圖庫**保存在執行後端的機器（預設是你的電腦，也可以是自己的持久化伺服器），沒有託管使用者資料庫或內建雲端同步；應用程式預設監聽 `127.0.0.1`。
- 生成圖片會將提示詞和選定的參考圖傳送至所選供應商。Agent 也會把選定的對話分支及必要圖片內容傳送至設定的模型；本機圖庫不代表 AI 推論在本機執行。
- **建議標題**只傳送**提示詞文字**。先檢視建議，再選擇 **Use title** 套用。生成結果的建議會標示 **via ChatGPT** 或 **via Grok**；所選供應商無法使用時，不會悄悄改送到其他服務。
- 選用的收錄整理與視覺命名使用另外設定的視覺服務，會**傳送圖片內容**。為已收錄的畫廊結果進行視覺命名，需要開啟命名選項，並已設定且啟用整理服務；手動填寫的標題會保留。此功能與只傳送文字的標題建議不同。
- 供應商、OAuth、配對及整理服務的憑證保存在圖庫之外，**不包含在可攜式備份中**。搬移或還原安裝環境時，請另行備份這些外部設定。

## 常見問題

<details>
<summary>收集參考圖需要 AI 帳號嗎？</summary>

不需要。Explore、Library、快速收錄及瀏覽器收錄都不需要生成服務憑證。只有選用的供應商功能需要相容連線。

</details>

<details>
<summary>為什麼畫廊中找不到失敗或等待中的任務？</summary>

預設顯示全部狀態，但瀏覽器會記住你之後選擇的篩選條件。切換回全部狀態，或開啟工作佇列／歷史記錄查看。篩選不會刪除任務，關鍵字搜尋只涵蓋已載入的頁面；已清理圖片的任務仍保留在歷史中。

</details>

<details>
<summary>是否包含 Playground 原始專案的全部功能？</summary>

沒有。目前改編版本未包含其畫布／註解系統、遮罩繪製編輯器、本機去背或任意非同步／自訂 HTTP 供應商。已實作功能與驗證限制請見[功能對照表](docs/PLAYGROUND.md#source-adaptation-and-capability-status)。

</details>

## 線上唯讀 demo

[上游線上唯讀 demo](https://eddietyp.github.io/image-prompt-library/)可用來瀏覽收藏集、搜尋範例及複製公開提示詞。這是上游的靜態展示，並非本獨立維護版的託管服務，也不是最新 Agent 功能的預覽。

<details>
<summary>公開範例 demo 截圖</summary>

![上游線上唯讀 demo 的 Explore 收藏集](docs/assets/screenshots/public-demo-explore.png)

編輯、私人圖庫管理及生成圖片需要本機或持久化伺服器上的完整應用，不是這個靜態 demo。

</details>

## Sample data 與 attribution

Demo 的參考內容與選用範例包保留來源連結及授權資訊。提示詞與圖片歸各自的來源所有。只需匯入偏好的收藏集語言：

```bash
image-prompt-library sample-data en
image-prompt-library sample-data zh_hans
image-prompt-library sample-data zh_hant
```

另有較大的繁體中文範例包，可使用 `image-prompt-library sample-data zh_hant awesome-gpt-image-2` 匯入。原始標題、提示詞及已有的語言版本會保留。

| 來源 | 授權 | 範例包 |
| --- | --- | --- |
| [wuyoscar/gpt_image_2_skill](https://github.com/wuyoscar/gpt_image_2_skill) | CC BY 4.0 | Starter pack |
| [freestylefly/awesome-gpt-image-2](https://github.com/freestylefly/awesome-gpt-image-2) | MIT | 較大的提示詞／圖片範例庫 |

詳情與校驗碼見 [sample-data/README.md](sample-data/README.md)。範例資料匯入與 Agent 的內建指引是獨立功能。

## 文件

[詳細快速開始（簡中）](docs/QUICK_START.md) · [Cloudflare / Vercel / 伺服器部署（簡中）](docs/DEPLOYMENT.md) · [API 連線](docs/API_CONNECTIONS.md) · [原生圖片協定](docs/NATIVE_IMAGE_PROVIDERS.md) · [獨立維護與原始碼啟動](docs/INDEPENDENT_MAINTENANCE.md) · [工作區與 Agent](docs/PLAYGROUND.md) · [API 設定檔](docs/OPENAI_COMPATIBLE.md) · [生成圖片](docs/GENERATION.md) · [瀏覽器收錄](docs/BROWSER_CAPTURE.md) · [備份與還原](docs/BACKUP_AND_RESTORE.md) · [疑難排解](docs/TROUBLESHOOTING.md) · [開發](docs/DEVELOPMENT.md) · [參與開發](CONTRIBUTING.md)

## 授權與致謝

應用程式保留 **AGPL-3.0-or-later** 授權與原作者聲明，詳見 [LICENSE](LICENSE) 和 [NOTICE](NOTICE)。上游文件提到的商業授權不代表本獨立倉庫提供相同方案或作出授權承諾。

畫廊／Agent 的互動與部分原始碼改編自 [CookSleep/gpt_image_playground](https://github.com/CookSleep/gpt_image_playground)，並保留其 [MIT 聲明](licenses/Playground-MIT.txt)。Agent 指引另有[來源與授權說明](docs/agent-skills/README.md)；公開範例資料及第三方資產也保留各自的授權。
