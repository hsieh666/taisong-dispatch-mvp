# 桃園台崧物流｜「先登錄取號、再貼回 LINE」內網派車看板 MVP

專為區域物流車隊日常調度打造的**單機內網派車看板**，免申請固定 IP、免公開伺服器與 LINE Webhook，單台辦公室電腦開機即用。

## 30 秒快速啟動（給組員測試用）

### 1. 下載並安裝套件
```bash
git clone https://github.com/hsieh666/taisong-dispatch-mvp.git
cd taisong-dispatch-mvp
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 啟動網站
- **Linux / macOS**：
  ```bash
  ./start_mvp.sh
  ```
- **Windows (PowerShell)**：
  ```powershell
  .venv\Scripts\uvicorn app.main:app --host 127.0.0.1 --port 8090
  ```

打開瀏覽器前往 `http://127.0.0.1:8090` 即可試用（若要讓同辦公室其他電腦或手機透過 Wi-Fi 連線，改執行 `HOST=0.0.0.0 ./start_mvp.sh`）。

> **正式環境模式**：啟動時加上 `TAISONG_DEMO_MODE=0`（例如 `TAISONG_DEMO_MODE=0 ./start_mvp.sh`），空資料庫將保持空白（不自動建立示範單），並隱藏全部示範與測試按鈕。

---

## 核心功能與內建 5 筆虛構示範單
> 系統內建的 5 筆示範資料皆為 **100% 虛構匿名範例**，不含任何真實客戶或司機個資。

1. **先登錄取號、再貼回 LINE**：點「＋ 新增派單取號」，可貼上 LINE 文字、上傳客戶 `.xlsx`（支援直接下載內建範例檔測試）、或上傳貨單圖片；建單自動編唯一單號（`#MMDD-NNN v1`），並依核對狀態區分 `【已收單・待核對・尚未派車】`、`【已收單・已核對・尚未派車】` 與 `【台崧派單】`。
2. **派車前自動核對（紅黃燈擋錯）**：
   - `#1201-001`（北區電子廠 A）：明細三筆加總 `4,029 kg`，表頭寫 `3,119 kg` ➔ 紅燈阻擋派車，可在抽屜直接編輯貨物明細修正。
   - `#1201-005`（平鎮物流中心 E）：文字寫 `1板`、明細寫 `1板+1箱`，且 `12/04 (週三)` 實為週五 ➔ 雙紅燈攔截。
3. **多車拆分不早關**：`#1201-002`（中壢工業區倉 B）拆為 `26T 大車`＋`17T 中車`，全數車次完工前母單禁止結案。
4. **兩階段換車防撞單**：`#1201-003`（桃園倉 C）在原司機確認取消前鎖定待命新司機，防止兩台車同時空跑。
5. **16:30 收單快照 ＋ 一鍵產生 17:12 大車／17:30 小車總表**：支援跨車隊支援參照（不重複計算）與事後異動追蹤。
6. **多人改單防覆蓋 ＋ 8 秒自動同步 ＋ 離線備援**：內建版本鎖衝突比對、每 8 秒輕量同步（不覆蓋未存草稿），以及一鍵匯出 `.xlsx` / `.csv`。
7. **可選本機 AI 讀圖輔助**：若有本機 `1-bit Bonsai 27B` 模型檔（`LINE_BENCH_ASSETS`，預設 `~/line_bench`），可在網頁頂部一鍵啟動／關閉本機 AI；無顯卡或未安裝模型時自動隱藏按鈕並 100% 以規則解析＋手動建單運作。

---

## 12 月現場試記包（`field_pack/`）
- `field_pack/來源批次表.xlsx`、`field_pack/事件例外表.xlsx`：現場兩週試記用 Excel（含下拉選單與自動統計摘要頁）。
- `field_pack/analyze_field.py`：讀取兩張試記表產出統計檢討報告。
- `field_pack/蕭老闆初次拜訪行動單.md`：1 頁現場互動展示腳本。

## 執行自動化測試
```bash
PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  .venv/bin/python -m pytest -q -p no:cacheprovider
```
