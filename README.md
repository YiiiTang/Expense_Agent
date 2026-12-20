# Expense ReAct Agent
### 個人記帳與預算超支診斷智慧代理系統（v3.0 期末正式版）

以自然語言與本地離線語音完成記帳、消費查詢、跨輪修正與預算超支診斷的本地 AI 財務助理。

---

## 專案簡介

**Expense ReAct Agent** 是一套以 **ReAct（Reasoning + Acting）** 架構設計的個人財務智慧代理系統，同時支援 **FastAPI Web 圖形介面（含本地離線語音記帳與即時儀表板）** 與 **命令列（CLI）** 兩種操作模式。使用者只需透過口語文字或麥克風語音輸入消費內容，系統即會由本地大型語言模型（LLM）解析意圖，並透過 Function Calling 呼叫白名單內的 7 個 Python 財務工具，完成帳務讀寫與精確預算運算。

本專案預設串接本機 **Ollama** 執行 `qwen2.5:7b` 模型，語音辨識採用 **faster-whisper（int8 量化）** 離線轉錄，資料儲存採用啟用 **WAL 模式與雙索引** 的 **SQLite 3** 資料庫，所有個人財務資料全程留存於本機，兼顧操作效率與隱私安全。

### 核心特色與功能

- **自然語言與離線語音記帳**：支援文字輸入與瀏覽器麥克風錄音（本地 `faster-whisper` 轉繁體中文）。
- **單句多筆拆分與跨輪指代修正**：可於一句話內拆解多筆跨類別消費，並透過 Session Memory 追蹤交易編號，支援「把剛剛那筆改成 90 元／生活類」修改及精準刪除單筆紀錄。
- **多維度與關鍵字歷史查詢**：依日期區間、消費類別與品項關鍵字（`keyword` SQL 模糊搜尋）查詢歷史明細與總金額。
- **主動預算預警與跨類別調撥建議**：每次入帳與修改後自動檢查預算水位；達 **80% 黃燈** 或 **100% 紅燈** 時主動發出預警、列出 Top 3 高額消費根因、試算月底前日均可用額度，並提出跨類別安全調撥建議。
- **跨月消費趨勢分析（MoM）**：自動比較指定月份與上月的總支出變化、月增減率（MoM）與各類別佔比。
- **多層安全防護與自我稽核（v3.0）**：內建 **Input Guardrails**（0.0 秒攔截負數、零元、缺額、非法日期與惡意刪庫）、**Clean-Context Retry**（防多輪對話漏叫或誤選工具）、**Loop Control**（5 步上限、唯讀去重、連錯 2 次熔斷）與 **Self-Reflection**（數值稽核與異常降級附加明細）。
- **即時視覺化儀表板與 CSV 匯出**：Web 介面即時顯示六大類別預算進度條、可摺疊 ReAct 執行追蹤面板，並支援一鍵匯出含 UTF-8 BOM 的 CSV 檔案。

---

## 系統架構與運作流程

系統採用「宿主機 Ollama 推論服務 ＋ Podman 容器應用核心」的五層解耦架構，所有金額加總、使用率百分比與日均試算均委派給確定性 Python 工具與 SQLite 執行，消除 LLM 算術幻覺。

```text
使用者文字 / 語音輸入 (Web UI + faster-whisper / CLI)
                    │
                    ▼
   1. Input Guardrails & Session State (agent.py)
      • 0.0 秒攔截負數 / 零元 / 缺額 / 非法日期 / 惡意刪庫
      • 保留近 5 輪對話與交易 ID 清單 (last_expense_ids)
                    │
                    ▼
   2. ReAct 核心推理引擎 (Ollama / qwen2.5:7b, temp=0.0)
      • Thought → Action → Observation (max_steps=5)
      • Clean-Context Retry 防多輪錨定漏叫或誤選工具
      • 唯讀工具去重 / 連續失敗 2 次熔斷
                    │
         ┌──────────┴──────────┐
         ▼                     ▼
  3. 7 個財務工具         4. Self-Reflection 稽核
     (src/tools.py)          • 核對金額 / 使用率 / 分類 / Top 3
         │                   • 異常自動降級附加【系統數據稽核明細】
         ▼                     │
  SQLite WAL 資料庫            ▼
  (data/finance.db)    回覆使用者 + 寫入 logs/trace.jsonl
```

---

## 專案目錄與檔案說明

```text
Expense_Agent/
│
├── src/
│   ├── __init__.py       # Python 套件初始化宣告
│   ├── web_app.py        # FastAPI 後端 API、語音接收、CSV 匯出與 agent_lock 併發控制
│   ├── stt.py            # LocalWhisperSTT 本地離線語音辨識模組（faster-whisper）
│   ├── main.py           # CLI 互動式 REPL 主程式進入點
│   ├── agent.py          # ExpenseReActAgent 核心（Guardrails / ReAct / Clean-Context Retry / Reflection）
│   ├── tools.py          # 7 個財務工具函式、TOOLS_SCHEMA 與白名單 TOOL_DISPATCHER
│   ├── database.py       # SQLite WAL 連線管理、雙索引建置、init_db() 與測試用 reset_db()
│   ├── demo.py           # 作業二自動化展示腳本
│   └── evaluate.py       # 作業三功能強化對照測試腳本
│
├── static/
│   └── index.html        # 雙欄式 Web 前端介面（對話、麥克風錄音、ReAct 追蹤、預算儀表板）
│
├── tests/
│   ├── test_unit.py      # pytest 單元測試（6 大測試函式，隔離 tmp_path DB）
│   ├── eval_agent.py     # 20 題端對端自動化評測與 Markdown 報告生成器
│   └── test_cases.json   # 20 題標準化測試集（TC-01～TC-20）
│
├── documents/            # 正式版專案規劃文件、期末技術報告與 evaluation_report.md
├── data/                 # SQLite 資料庫 Volume 掛載目錄（finance.db、eval_test.db）
├── logs/                 # Agent 執行軌跡紀錄（trace.jsonl）
├── models/               # faster-whisper 本地模型快取目錄
│
├── .env / .env.example   # 環境變數設定檔與範本
├── requirements.txt      # Python 相依套件清單
├── Containerfile         # Podman／Docker 映像檔建置設定
└── README.md             # 專案說明文件
```

### 財務工具一覽（共 7 個）

`src/tools.py` 透過白名單 `TOOL_DISPATCHER` 提供以下 7 個工具（`reset_db()` 僅供開發與自動化測試使用，絕不暴露給 LLM）：

| 工具名稱 | 用途 |
|---|---|
| `record_expense` | 驗證參數並寫入單筆消費，自動回傳即時預算水位（主動預警觸發器）。 |
| `update_expense` | 依交易 ID 修改既有消費的金額、品項、類別或日期，並重算預算水位。 |
| `delete_expense` | 依交易 ID 精準刪除單筆誤記消費（批次刪庫仍由 Guardrails 攔截）。 |
| `query_expenses` | 依日期區間、類別與品項關鍵字（`keyword`）查詢消費明細、筆數與總金額。 |
| `diagnose_budget_status` | 計算單類別或全類別使用率、紅黃綠燈號、Top 3 高額消費、日均額度與跨類別調撥建議。 |
| `analyze_spending_trends` | 比較指定月份與上月消費趨勢（MoM 增減率、各類別變化與佔比）。 |
| `set_category_budget` | 新增或更新指定消費類別的每月預算上限（UPSERT）。 |

---

## 預算分類與診斷規則

### 六大消費分類與預設基準月預算

初始化時透過 `INSERT OR IGNORE` 建立六類基準預算（使用者可隨時透過 `set_category_budget` 調整覆寫）：

| 消費類別 | 預設月預算 |
|---|---:|
| 餐飲 | NT$6,000 |
| 交通 | NT$2,000 |
| 娛樂 | NT$3,000 |
| 學習 | NT$2,000 |
| 生活 | NT$3,000 |
| 其他 | NT$2,000 |
| **合計** | **NT$18,000** |

### 三級預算預警機制

| 狀態 | 判斷條件 | 系統意義 |
|---|---:|---|
| `GREEN_OK` | 使用率 < 80% | 預算使用正常。 |
| `WARNING_80%` | 80% ≤ 使用率 < 100% | 進入預算警戒區，主動列出 Top 3、剩餘日均額度與調撥建議。 |
| `RED_ALERT` | 使用率 ≥ 100% | 已達或超過預算上限，觸發超支警示與跨類別調撥建議。 |

---

## 環境需求與環境變數（`.env`）

開始執行前，請先確認已準備 **Python 3.11**、**Ollama**（已下載 `qwen2.5:7b`）以及 **Podman 或 Docker**（容器模式）：

```powershell
ollama pull qwen2.5:7b
ollama serve
```

> 若 Ollama 已在背景執行，無須重複執行 `ollama serve`。容器內連線宿主機 Ollama 時，請確認設定 `OLLAMA_HOST=0.0.0.0:11434` 並放行防火牆 TCP Port 11434。

| 環境變數 | 本機執行設定（PowerShell） | Podman 容器設定 | 說明 |
|---|---|---|---|
| `LLM_BASE_URL` | `http://localhost:11434/v1` | `http://host.containers.internal:11434/v1` | Ollama OpenAI 相容 API 位址（本機執行時會自動轉換） |
| `LLM_API_KEY` | `ollama` | `ollama` | API 金鑰（本機填佔位值即可） |
| `LLM_MODEL` | `qwen2.5:7b` | `qwen2.5:7b` | 預設推理與 Tool Calling 模型 |
| `DB_PATH` | `./data/finance.db` | `/app/data/finance.db` | SQLite 資料庫檔案路徑 |
| `AGENT_MAX_STEPS` | `5`（選填） | `5`（選填） | ReAct 最大推理步數上限 |
| `WHISPER_MODEL` | `small`（選填） | `small`（選填） | `faster-whisper` 離線模型尺寸 |

---

## 快速啟動指南

### 方法一：本機虛擬環境啟動（Web 介面與語音記帳）

在專案根目錄開啟 **Windows PowerShell**，依序執行：

```powershell
# 1. 建立並啟動虛擬環境
python -m venv .venv
.venv\Scripts\Activate.ps1

# 2. 安裝相依套件並鎖定 av 版本（避免 PyAV 19.x 移除 metadata_errors 造成語音失敗）
python -m pip install -r requirements.txt
python -m pip install --force-reinstall "av==18.1.0"

# 3. 驗證執行環境與 av 版本
python -c "import sys, av; print(sys.executable); print('av:', av.__version__)"

# 4. 啟動 Web 伺服器（使用 python -m uvicorn 確保鎖定虛擬環境）
python -m uvicorn src.web_app:app --host 127.0.0.1 --port 8000
```

啟動後於瀏覽器開啟：
- **主操作介面**：`http://localhost:8000`
- **API 文件介面**：`http://127.0.0.1:8000/docs`

> **麥克風權限提醒：** 瀏覽器規定麥克風 API 僅能在 `localhost`、`127.0.0.1` 或 HTTPS 下使用，請勿開啟 `http://0.0.0.0:8000`。首次使用語音記帳會自動下載 Whisper `small` 模型至 `models/` 目錄。若想改用純文字 CLI 模式，請執行 `python src/main.py`。

### 方法二：使用 Podman 容器建置與啟動

確認 `requirements.txt` 已鎖定 `av>=11,<19`（或 `av==18.1.0`），並於 PowerShell 執行：

```powershell
# 1. 建置容器映像檔（Docker 使用者可改用 docker build）
podman build -t expense-agent -f Containerfile .

# 2. 建立掛載目錄並啟動容器（Windows PowerShell 單行指令）
mkdir data, logs, models -Force
podman run -d --name expense-agent -p 8000:8000 --env-file .env -v "${PWD}\data:/app/data" -v "${PWD}\logs:/app/logs" -v "${PWD}\models:/app/models" -v "${PWD}\static:/app/static" expense-agent

# 3. 檢視日誌並開啟 http://localhost:8000
podman logs -f expense-agent
```

- **啟動 CLI 互動模式（務必加 `-it` 避免 `EOFError`）**：
  ```powershell
  podman run --rm -it --env-file .env -v "${PWD}\data:/app/data" -v "${PWD}\logs:/app/logs" expense-agent python src/main.py
  ```
- **修改程式碼後重新建置**：
  ```powershell
  podman rm -f expense-agent
  podman build -t expense-agent -f Containerfile .
  ```

---

## 自動化測試與評測結果（v3.0）

本專案提供「隔離單元測試」與「20 題端對端自動化評測」兩組驗證腳本（評測時將 `DB_PATH` 指向獨立測試檔，避免覆蓋日常帳本）：

```powershell
# 1. 執行單元測試（不需啟動 Ollama，使用 pytest 暫存資料庫）
$env:PYTHONPATH="."; python -m pytest tests/test_unit.py -v

# 2. 執行 20 題端對端評測（自動產出 documents/evaluation_report.md）
$env:PYTHONPATH="."; $env:DB_PATH="./data/eval_test.db"; python tests/eval_agent.py
```

### 三階段迭代量化比較（測試模型：`qwen2.5:7b`）

| 驗證指標 (Metric) | v1 初測基準 | v2 強制工具檢核 | v3 Clean-Context Retry | 改善幅度（v1 → v3） |
| --- | --- | --- | --- | --- |
| 整體通過率 (Accuracy) | 18/20 (90.0%) | 19/20 (95.0%) | **20/20 (100.0%)** | **+10.0%** |
| Tool 執行成功率 | 18/18 (100.0%) | 19/19 (100.0%) | **19/19 (100.0%)** | 維持 100.0% |
| 平均 LLM 呼叫次數 | 1.50 次/題 | 1.80 次/題 | **1.80 次/題** | +0.30 次/題 |
| 平均反應延遲 (Avg Latency) | 10.54 秒/題 | 12.33 秒/題 | **11.34 秒/題** | +0.80 秒（較 v2 降 0.99 秒） |
| Self-Reflection 修正觸發 | 2 次 | 4 次 | **3 次** | 穩定數據稽核兜底 |
| 失敗案例 | TC-06、TC-08 | TC-06 | **無（0 筆）** | 全數修復 |

> 完整 20 題測試明細、失敗根因分析與系統限制請參閱 `documents/evaluation_report.md` 與 `documents/個人記帳與預算超支診斷智慧代理系統_期末技術報告.docx`。

---

## 常見問題與排解方式

1. **語音辨識報錯：`open() got an unexpected keyword argument 'metadata_errors'`**
   `PyAV (av)` 19.x 版本移除了 `metadata_errors` 參數，或終端機抓到系統全域 Python。請於 `.venv` 執行：
   ```powershell
   python -m pip install --force-reinstall "av==18.1.0"
   python -m uvicorn src.web_app:app --host 127.0.0.1 --port 8000
   ```
2. **首頁 404 或找不到 `index.html`**
   確認 `static/index.html` 路徑與 `src/web_app.py` 內的 `STATIC_DIR` 一致（若使用 Podman，啟動指令已透過 `-v "${PWD}\static:/app/static"` 掛載）。
3. **瀏覽器無法錄音或麥克風權限被封鎖**
   請改用 **`http://localhost:8000`** 或 **`http://127.0.0.1:8000`** 開啟網頁，勿使用 `0.0.0.0`。
4. **Agent 無法連線 Ollama（`Connection refused`）**
   確認 `ollama serve` 正在執行且 `ollama list` 包含 `qwen2.5:7b`；容器內確認 `.env` 使用 `http://host.containers.internal:11434/v1`（Docker 用 `host.docker.internal`）。
5. **CLI 容器出現 `EOFError`**
   執行 `podman run` / `docker run` 啟動 `src/main.py` 時，請務必加上 `-it` 參數。
6. **Windows PowerShell 多行 `podman run` 報錯**
   PowerShell 不支援 Linux 的 `\` 換行符號，請直接複製上方單行指令或改用反引號 `` ` ``。

---

## 技術組成

| 類別 | 使用技術 | 用途 |
|---|---|---|
| 程式語言 | Python 3.11 | 系統主要開發語言 |
| Web 框架 | FastAPI + Uvicorn | 提供 Web 儀表板與 REST API 服務 |
| 語音辨識 | `faster-whisper` + `av==18.1.0` | 本地離線語音轉繁體中文文字 |
| Agent 架構 | ReAct + Guardrails + Self-Reflection | 多步推理、工具呼叫、防呆與數值稽核 |
| 語言模型服務 | Ollama (`qwen2.5:7b`) | 本機大型語言模型與 Function Calling |
| 資料庫 | SQLite 3 (WAL 模式 + 雙索引) | 儲存歷史消費紀錄與月度預算設定 |
| 容器與測試 | Podman + `pytest` + `eval_agent.py` | 可重現容器部署與自動化評測驗證 |