# job-ops

每日早上 7:00 自動爬 104 職缺，過濾出 AI PM 相關缺，寄一封 HTML 報告到 Gmail。
另附單一職缺的 8 維評分工具（`scripts/eval.py`）。架構比照 `house-ops`。

## 日報過濾管線

搜尋關鍵字只負責「廣度撈取」，真正決定一筆職缺進不進日報的是三道過濾：

1. **職稱過濾・title 階段**（`role_filter.is_target_role`，search 列表時跑）
   - PM 白名單（產品經理 / Product Manager / Product Builder / 產品負責人 / 獨立 PM 縮寫…）優先豁免
   - 黑名單剔除工程職（工程師 / Engineer / 架構師…）與非 PM 職能（行政 / 行銷 / 業務 / 設計師 / 特效 / 課程 / 講師 / 市場開發…）
   - 明確非 PM 的缺在抓 detail 前就剔掉，減少抓取量
   - 「產品管理」後接組織單位字（處/部/組/室/課/中心）視為部門名，不觸發白名單
2. **職稱過濾・JD 階段**（`role_filter.confirm_target_role`，detail 抓完後跑）
   - title 模糊（非白名單、也沒中黑名單，如 `Asset Manager`、`AI Server AM`）的缺改看 JD 內容
   - JD 須出現產品/專案管理職能訊號詞（產品規劃 / roadmap / PRD / 專案管理…）才保留
3. **領域門檻**（`domain_filter.passes_domain_gate`）
   - 兩條通道擇一即可：JD / title 有 **AI 訊號**（`ai_intent.has_ai`），或有 **軟體/SaaS 領域訊號**
   - 只認 AI 會砍掉「標準的 SaaS 產品經理」這類 JD 通篇沒提 AI 的目標職缺，所以加開軟體通道
   - 軟體詞庫只收「領域詞」（SaaS / 軟體 / API / 前後端 / 電商…），**不收** PM 流程詞
     （roadmap / PRD / user story / 敏捷）——流程詞硬體 PM 也在用，收了等於門檻失效
   - 刻意排除「平台 / platform / 系統整合」：硬體缺同樣大量使用，實測只多帶 3.7%
   - 不用 104 的 `industry` 欄位做白名單：該欄位公司自填且常失真（永悅健康是健康科技
     SaaS，卻報「工商顧問服務業」，而該產業別在歷史日報中無 AI 訊號比例最高）
   - AI 強弱不再決定生死，改由 `ai_intent` 的 tier / score 決定排序，無 AI 訊號的缺沉在最後

調整過濾規則前先讀 `job_ops/role_filter.py`、`job_ops/ai_intent.py` 與
`job_ops/domain_filter.py` 的 docstring——黑白名單與詞庫的取捨（哪些泛詞刻意不放、
為何不收緊 AI 判定）都記在註解裡。每次日跑會在 log 印出
「僅 AI 訊號 / 僅軟體訊號 / 兩者皆有」三個桶的筆數，要調詞庫時先看那組數字。

## 檢索覆蓋率（為什麼會漏掃）

104 的 search API **沒有「更新日排序」**：實測 `order=1`~`16` 回傳結果幾乎相同，
`appearDate` 都不是單調遞減，等於一律吃相關性排序。搭配固定的 `max_pages`，
每個 query 只看得到結果集的前段，冷門公司的缺會永久沉底。三道機制對抗它：

1. **職稱窄詞**——PM 家族裡不叫「產品經理」的職稱（`產品規劃師`、`產品管理師`）
   各自當關鍵字獨立撈。窄詞的母體小、相關性又高，目標缺會排到前兩頁。
2. **`jobcat_recency_days`**——每個 jobcat 掃兩趟：一趟不設時間窗，一趟送 104 的
   `isnew` 參數（合法值只有 0/3/7/14/30）。職類查詢動輒數千筆，加上 3 天窗口後
   母體從 5,623 降到 1,276，同樣的 5 頁覆蓋率從 2.7% 升到 12%。兩趟缺一不可：
   只留時間窗那趟，會失去「久未更新但仍在架」的缺，而那正是 jobcat 通道的用途；
   只留無窗那趟就是退回修正前。兩趟結果會去重，重疊的部分不會重複抓 detail。
3. **keyword 查詢不套時間窗**——保留一份不受 `isnew` 限制的廣度掃描。

因為排序不是按日期，**不可以**用「這頁都是舊職缺就停止翻頁」來提早結束；
`from_date` 只是純客戶端過濾，不會減少翻頁次數。

## 下架判定（避免假下架）

「今天搜尋沒撈到」≠「104 下架」——104 寬詞相關性排序 + `max_pages` 截斷常讓在架職缺
掉出覆蓋窗。因此今天沒撈到的職缺先進 `scan.missing`，再用 `scraper_104.is_listing_alive`
逐筆打 detail API 確認：

- detail 回 **404「職務不存在」** → 真下架 → 標 `Expired`
- detail 回 **200 有資料** → 仍在架（漏掃）→ 標 `ListedNotScanned`，日報「📡 在架未掃到」列出
- **429 / 403 / 5xx**（無法確認）→ 一律當仍在架，寧可漏標也不假下架

每日只驗「新掉出」的職缺；已是 `Expired` / `ListedNotScanned` 的不重驗。歷史假下架用
`scripts/reverify-expired.py` 一次性回填。

## 設定

1. 建立 venv 並安裝依賴：
   ```sh
   cd /Users/charles/job-ops
   python3 -m venv .venv
   .venv/bin/pip install -e ".[dev]"
   ```

2. 複製範例設定：
   ```sh
   cp .env.example .env
   cp config/search.yml.example config/search.yml
   ```

3. 填入 `.env` 的 Gmail 帳號 + App Password（不是登入密碼，去 <https://myaccount.google.com/apppasswords> 申請）。

4. 編輯 `config/search.yml` 設定關鍵字、jobcat 職類、地區、過濾條件。

## 手動測跑

```sh
# 純抓 + 寫報告，不寄信
.venv/bin/python scripts/run-daily.py --no-email

# 用上次的快取資料重新渲染並寄信（不爬）
.venv/bin/python scripts/run-daily.py --email-only

# 完整跑：爬 → 寫報告 → 寄信
.venv/bin/python scripts/run-daily.py

# 跑測試
.venv/bin/pytest
```

## 單一職缺評估（eval）

```sh
# 對一筆 104 職缺跑 8 維評分 + 6 區塊報告（讀 cv.md 做匹配）
.venv/bin/python scripts/eval.py <104職缺URL>

# 印 tracker.tsv 統計
.venv/bin/python scripts/eval.py --stats
```

## 啟用每日 7:00 排程（launchd）

```sh
# 編輯 launchd/com.job-ops.daily.plist.example，填入 GMAIL_USER 等三個值
# 然後跑：
bash scripts/install-launchd.sh

# 立即測跑一次：
launchctl kickstart -k gui/$(id -u)/com.job-ops.daily

# 看 log：
tail -f data/logs/daily.out.log
```

排程執行時會先等網路連上（最多 30 分鐘）才開始爬；失敗時寄一封「職缺日報失敗」通知信，內含原因與補跑指令（Gmail 等 30 分鐘仍連不上就只寫 log）。Mac 在 07:00 睡眠時，launchd 會在喚醒後補跑。

## 檔案結構

### 日報 pipeline

- `scripts/run-daily.py` — 入口（被 launchd 觸發）
- `job_ops/scraper_104.py` — 104 search + detail API 爬蟲
- `job_ops/anti_detect.py` — RateLimiter + UA 輪替
- `job_ops/network.py` — 等待網路可用（Mac 剛喚醒時）
- `job_ops/role_filter.py` — 兩階段職稱過濾（title 黑白名單 + JD 職能訊號）
- `job_ops/ai_intent.py` — AI 訊號偵測（門檻通道之一）+ 加權 lexicon 排序
- `job_ops/domain_filter.py` — 納入門檻：AI 訊號 或 軟體/SaaS 領域訊號
- `job_ops/history.py` — TSV 持久化 + lifecycle 計算（新上架/更新/下架/在架未掃到）
- `scripts/reverify-expired.py` — 一次性回填：複驗歷史 Expired，把假下架改標 ListedNotScanned
- `job_ops/report.py` — markdown + inline-styled HTML 報告
- `job_ops/email_sender.py` — Gmail SMTP 寄信
- `job_ops/config.py` — YAML + .env 載入、`passes_filters` 過濾入口

### 單缺評估 pipeline

- `scripts/eval.py` — 入口（8 維評分 + 6 區塊報告）
- `job_ops/evaluator.py` — 8 維評分 + 報告組裝
- `job_ops/cv_reader.py` — 讀 `cv.md` 萃取結構化資料
- `job_ops/archetypes.py` — 4 個 PM archetypes 對 JD 做 keyword match
- `job_ops/forum_lookup.py` / `forum_cache.py` — 台灣論壇情報查詢 + 30 天 cache
- `job_ops/tracker.py` — 評估結果 TSV tracker

### 資料與產出（git ignore）

- `data/scan-history.tsv` — 主要狀態檔（持久化）
- `data/last-scan.json` — 上次掃描快取（`--dry-run` / `--email-only` 用）
- `reports/daily/YYYY-MM-DD.{md,html}` — 日報
- `reports/eval/` — 單缺評估報告
