# AniGamerDownloader

巴哈姆特動畫瘋（[ani.gamer.com.tw](https://ani.gamer.com.tw)）自動下載工具：VIP 1080p、彈幕轉 `.ass`、
排程巡檢、單頁 Web 控制台。提供 **Windows 可攜桌面 App** 與**原始碼**兩種使用方式。

> [miyouzi/aniGamerPlus](https://github.com/miyouzi/aniGamerPlus) 的衍生 fork（GPL-3.0），
> 重構為**共用下載核心 `core/` + 服務層 `app/` + 外殼 `shells/`**，Web 介面改為框架無關的單頁 SPA。

---

## 功能

- **自動巡檢下載**：把作品的 `sn`（網址 `?sn=` 那串）加進清單，daemon 依設定頻率檢查新集數並下載；
  支援 single / latest / all / largest-sn 等模式。
- **VIP 畫質**：登入 VIP 帳號即可下 1080p。桌面版可用「**開啟登入視窗（無痕）**」直接在程式內登入，
  自動擷取 cookie（含 JavaScript 讀不到的 HttpOnly 項目）並對齊 UA；也可手動貼上 `Cookie:` 標頭。
- **畫質下限**：`download_resolution` 是你想要的、`min_resolution` 是最低可接受的。
  老片本來就沒有高畫質時照樣收；但登入失效只拿到 360P 的情況會被擋下並**標記為跳過**，不會靜靜歸檔成已完成。
- **彈幕**：可一併抓彈幕並轉成 `.ass`（樣式由 `data/DanmuTemplate.ass` 控制）。
- **單頁 Web 控制台**（5 個分頁，淺色／深色）：
  - **儀表板** — 帳號狀態、批次控制（暫停／繼續／立即檢查／網站健檢）、進行中任務（可取消）、下載佇列（同一部收合）、最近結果（失敗原因＋重新加入佇列）與即時日誌（輪詢，非 websocket）。
  - **片單** — 用表格（或原始文字）管理 `sn_list`，以及一次性的手動任務（不必加進排程）。
  - **探索** — 瀏覽本季新番／熱門榜／完整目錄並加入追番，只在按下時發出請求；封面預設關閉。
  - **資料庫** — 盤點 `aniGamer.db`、與磁碟比對（檔案存在／大小／選用 ffprobe 深檢）、單集／整部重置與加入佇列。
  - **設定** — 所有設定，分成五組可折疊區塊；含帳號 Cookie（顯示為遮罩，不回傳明碼）與備份資料 (zip)。
- **手動下載佇列**：資料庫／片單裡挑好的項目先進佇列（寫入 `data/download_queue.json`，重開仍在），
  到儀表板確認路徑後按「開始」才真的下載。
- **啟動不主動連線**：開程式時批次是暫停的，**零對外請求**（連版本檢查都不發）。要開始才按「繼續」或「立即檢查」。
- **連續失敗自動暫停**：連續 N 次任務失敗（預設 5，`0` 關閉）就自動停下整批，避免站點改版時整晚全速重試。
- **自我修復**：解析失敗會把當下的站台原始回應存到 `data/logs/diag/`，並記下壞在哪一步。
  按「**網站健檢**」跑一次真實解析鏈定位斷點，再對照 [docs/SITE_API.md](docs/SITE_API.md)（步驟代碼 → 端點 → 解析器位置）修。
- **帳號健檢**：一鍵確認 cookie 是否還被站方接受（有沒有被降成訪客）以及是不是 VIP。
  只發**一次**真實請求，不會被排程自動觸發。
- **磁碟空間檢查與 Windows 通知**：剩餘空間低於下限（預設 5 GB）不開始下載；完成、失敗、自動暫停會跳通知（可關）。
- **備份資料 (zip)**：設定分頁一鍵打包 `config.json`／`cookie.txt`／`sn_list.txt` ＋ 資料庫快照（**含 cookie，請妥善保管**）。
- **可攜**：所有路徑可在介面內設定；打包後 `data/`（設定／cookie／db／logs）放在 exe 旁，整夾帶走即保留。
- **單一實例鎖**（loopback `47763`）避免重複下載。

---

## 兩種使用方式

| | 取得方式 | 適合 |
| --- | --- | --- |
| **Windows 可攜桌面 App** | [Releases](../../releases) 的 `AniGamerDownloader-windows-portable-*.zip` | 一般使用者，免裝 Python，獨立視窗（pywebview / WebView2，非瀏覽器分頁） |
| **原始碼** | `git clone` 本 repo | 開發、自訂、在 Windows 直接跑 |

> 兩種都需要 **ffmpeg**（解密 + 合併分段），桌面包不綑綁。

### 1. Windows 可攜桌面 App

1. 從 [Releases](../../releases) 下載 zip 並**整夾解壓**。
2. 放一份 `ffmpeg.exe` 到 `AniGamerDownloader.exe` 旁（來源：<https://www.gyan.dev/ffmpeg/builds/> 的 essentials build），或確保系統 `PATH` 上有 ffmpeg。
3. 雙擊 `AniGamerDownloader.exe` → 開出獨立視窗 → 「設定」分頁貼上 Cookie 與 UA、設定下載目錄 →「片單」加 sn →「儀表板」按「立即檢查」。

首次啟動會在 exe 旁自動建立 `data/` 並寫入預設 `config.json`。整夾可攜（不依賴系統 Python）。
自行打包見 [docs/DESKTOP_BUILD.md](docs/DESKTOP_BUILD.md)。

### 2. 原始碼直接跑

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-venv.txt
.venv\Scripts\python -m pip install -r shells\requirements-desktop.txt   # 桌面視窗才需要
.venv\Scripts\python shells\desktop.py            # 獨立視窗，內含 http://127.0.0.1:5000
```

需要系統 `PATH` 上有 `ffmpeg`。安裝、cookie、一次性 CLI 下載與追番排程的完整 SOP 見 [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)。

---

## 更新

兩種使用方式各自的更新方式；**你的狀態全在 `data/`**（設定／cookie／清單／下載紀錄），更新程式不會動到它：

- **Windows 可攜桌面 App**：從 [Releases](../../releases) 下載新版 zip、整夾解壓到新資料夾，再把舊的整個 `data\` 覆蓋過去即可。
- **原始碼**：`git pull` → `pip install -r requirements-venv.txt -r shells\requirements-desktop.txt` → 重新啟動。

啟動時若 GitHub 有新版，控制台日誌會提示（僅通知，不自動更新）。換新電腦的完整步驟見 [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)。
搬遷可用「設定」分頁的**備份資料 (zip)**（含 cookie，請妥善保管）一次帶走 4 個狀態檔。

---

## 注意事項

- **Cookie 即帳號**：貼上登入後的 `Cookie:` 標頭，並填入**產生該 cookie 的同一瀏覽器 UA**。
  取得 cookie 的詳細步驟與格式見 [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md)。
  Cookie 解析有帳號風險（見上游 [issue #207](https://github.com/miyouzi/aniGamerPlus/issues/207)），請自負風險。
- 你的 `config.json` / `cookie.txt` / `aniGamer.db` / `logs` 都在 `data/`，已被 `.gitignore` 排除、**不會進版控**；
  Web 介面也只回傳遮罩後的 cookie，不外送明碼。

## 免責聲明

- 本專案僅供**個人技術研究與學習實驗**用途，依 GPL-3.0 不負任何明示或默示之擔保（AS IS）。
- 透過本工具下載之內容，其著作權均屬**巴哈姆特動畫瘋及各該版權方**所有。使用者**不得**將下載內容用於任何**商業或營利**用途，亦**不得公開散布、重製、再上傳**或為其他侵害著作權之行為，僅限個人離線備份。
- 請自行遵守[巴哈姆特動畫瘋服務條款](https://ani.gamer.com.tw/)及所在地法律；使用本工具所生之一切後果（含帳號封鎖風險）概由使用者自行承擔。
- 本工具為非官方之第三方軟體，與官方**並無任何關聯**，亦未獲其授權。

## 授權

本專案以 **[GPL-3.0](LICENSE)** 釋出（衍生自 GPL-3.0 的上游，依條款必須維持同一授權）。

- 原始作品 Copyright © [Miyouzi](https://github.com/miyouzi/aniGamerPlus) 及貢獻者。
- 本 fork 之修改 Copyright © 2026 lilasrepo。

依 GPL-3.0，你可自由使用、修改、再散布，但衍生作品須同樣以 GPL-3.0 開源並保留上述著作權標示。
