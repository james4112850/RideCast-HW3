# RideCast Agent｜作業 3

RideCast 沿機車路線取樣，依每一點的預估經過時間查詢逐時天氣。作業 3 延續作業 2 的單一時間查詢，加入出發時間規劃。Agent 接收時間窗、產生候選、用一批逐時預報估算各方案的降雨暴露，並列出最低分時刻。

## 用 Podman 啟動

Linux 可直接使用 Podman。Windows 或 macOS 初次使用時，安裝 Podman 後建立並啟動 `podman machine`。若已有機器，執行 `podman machine list` 檢查名稱與狀態，再啟動即可。第一次建置需要網路下載基礎映像與套件。

```bash
podman machine init
podman machine start
```

解壓縮繳交包或取得 repository 後，在有 `Containerfile` 的目錄執行：

```bash
podman build -t ridecast-hw3 .
podman run --rm -p 127.0.0.1:8501:8501 ridecast-hw3
```

打開 [RideCast](http://localhost:8501) 後，點 **比較範例時段**，可看到臺北車站至武嶺五個出發時刻的分數與預估抵達時間。點 **查詢範例行程** 可選用單一時刻查詢，接著追問 **晚兩小時出發** 或 **沿途陣風**。各輪的 **查看 Agent 執行追蹤** 可展開工具紀錄並下載 JSON。

| 查詢 | 範例 |
| --- | --- |
| 單一出發時刻 | 明天 08:00 從臺北車站到武嶺 |
| 比較時間窗 | 明天從臺北車站到武嶺，07:00 到 11:00 何時出發較少遇雨？ |
| 改候選間隔 | 明天從臺北車站到武嶺，07:00 到 09:00，每 30 分鐘比較出發時間 |
| 跨日時間窗 | 明天 23:30 到後天 01:00，從臺北車站到武嶺比較出發時間 |

| 資料模式 | 用法 |
| --- | --- |
| 固定展示資料 | 預設模式。模擬日期為 2026/11/22 12:00，範例路線為臺北車站到武嶺，路線與天氣皆是合成資料。已建好的映像可離線跑範例。 |
| 即時查詢 | 在左欄切換。使用 Photon、Valhalla 與 Open-Meteo，需要網路，不需金鑰。可輸入地點或 `緯度, 經度`。請勿在公開服務查詢中輸入私人地址或敏感地點。 |

### 測試與 CLI

```bash
podman run --rm --network=none ridecast-hw3 python -m unittest discover -s tests -v
podman run --rm --network=none ridecast-hw3 python -m experiment.run > results.local.json
podman run --rm --network=none ridecast-hw3 python -m ridecast.cli --no-model --json --query "明天從臺北車站到武嶺，07:00 到 11:00 比較出發時間"
podman run --rm ridecast-hw3 python -m ridecast.cli --mode live --no-model --json --query "明天從臺北車站到武嶺，07:00 到 11:00 比較出發時間"
```

指定 `--query` 可自行輸入行程。同一個指令可重複使用 `--query`，後一輪會接續前一輪。GUI 和 CLI 共用 LangGraph。固定範例回傳 5 個候選，最低分方案為 11/23 11:00。開發時也可用 Python 3.12 安裝 `requirements.txt`，執行 `python -m streamlit run app.py`。Windows 終端若顯示亂碼，可加上 `python -X utf8`。

### 接上 Ollama

Ollama 運行於主機或獨立伺服器。下載作業 1 規劃的模型 `ollama pull qwen2.5:7b`，並讓容器可以連到 Ollama 的 API。下列為從容器連回主機的範例，若使用其他主機或容器網路，請設定實際位址。Ollama 要在可從容器到達的介面上監聽，`OLLAMA_HOST` 需在啟動 Ollama 前設定。請限制服務存取於自己的主機與容器網路。

```bash
podman run --rm -p 127.0.0.1:8501:8501 -e OLLAMA_URL=http://host.containers.internal:11434 -e OLLAMA_MODEL=qwen2.5:7b ridecast-hw3
```

設定 `OLLAMA_URL` 後，規則解析缺少起點或終點時會向本機模型請求結構化欄位。程式只接受可在原文找到的片段，日期仍經程式驗證。模型第一次載入可能較久，Ollama 呼叫的連線逾時為 3 秒，讀取逾時為 90 秒。Ollama 未啟動、超時或格式異常時，保留規則解析並補問。`OLLAMA_MODEL` 預設為 `qwen2.5:7b`。`RIDECAST_PHOTON_URL`、`RIDECAST_VALHALLA_URL` 與 `RIDECAST_WEATHER_URL` 可改接其他相容端點，請見 `.env.example`。

## Agent 流程

```mermaid
flowchart LR
    U[使用者輸入] --> I[解讀與核對行程欄位]
    I -->|缺欄或日期無效| F[追問或說明錯誤]
    I -->|新路線| R[get_route]
    I -->|沿用路線且變更時間| W[get_weather]
    I -->|只改關注項目且預報仍新鮮| S[由既有預報整理重點]
    I -->|比較時間窗且已有路線| P[compare_departures]
    R -->|單一時刻| W
    R -->|比較時間窗| P
    R -->|查詢失敗| F
    W -->|回傳資料或缺值| S
    W -->|逾時或範圍不足| F
    P -->|列出全部候選與資料狀態| S
    P -->|工具失敗| F
```

LangGraph 依輸入與行程狀態選擇單一時刻或 Planning 分支。起終點相同時沿用路線。比較結果保留已選定的出發時間，讓相對時間的追問仍以使用者原先選的時間為基準。只換查詢重點時，出發時間相同且預報取得未逾 15 分鐘可沿用原表。每輪至多一次路線工具，後續執行一次天氣查詢或一次比較工具。框架的 `recursion_limit` 為 8，Ollama 欄位擷取每輪至多一次。

## Tool 定義

| Tool | 目的與輸入 | 輸出 | Error handling |
| --- | --- | --- | --- |
| `get_route(origin, destination)` | 兩個地點字串或座標。即時模式由 Photon 查地點，Valhalla 以 `motor_scooter` 取得道路與行車估計。 | 地點解析結果、總距離與總秒數，以及檢查點的座標、里程、累積秒數與鄉鎮市區。 | 起終點太近、查無地點、同名多處、無道路或格式異常時回報並停止。行政區無法辨識時以檢查點編號呈現。 |
| `get_weather(route, depart, now)` | 路線檢查點、臺灣時區出發時間、查詢基準時間。計算 ETA 後，向 Open-Meteo 批次查詢。 | 每點 ETA、逐時區間、降水機率（%）、降水量（mm）、氣溫（°C）與 10 公尺陣風（km/h），附來源與資料取得時間。 | 先攔截超出七天預報的出發或抵達時段。缺值保留空值並顯示 `—`。全部缺值時回報無資料，部分缺值時只提供檢查點表與缺值說明。 |
| `compare_departures(route, window, now, tools)` | 路線、開始與結束、間隔、基準時間、資料工具。用一個批次取得可涵蓋候選自出發至抵達所需的日期。 | 候選出發與抵達、降雨暴露分鐘、最高逐時降水量、資料狀態與所有最低分候選。 | 有候選機率缺值或超出範圍時，仍列可核對的分數，暫停推薦。全部超出範圍時跳過預報服務。 |

### 取樣、ETA 與預報對齊

1. 以路線總距離除以 30 km 後向上取整，決定分段數，分段上限為 8。沿道路折線的累積球面距離等分取樣，保留起點和終點，因此共有 2 至 9 個檢查點。碰到上限時，間距可能超過 30 km。
2. 把每點所在的累積距離比例乘上路線總行車秒數，加入出發時間得到 ETA。這是平均速率估算，未計入休息或即時路況。將取樣座標與本機鄉鎮市區邊界套疊，邊界附近可能因簡化產生誤差。
3. 以 `Asia/Taipei` 對齊。若 ETA 為 10:07，氣溫取 API 的 10:00 瞬時值，降水機率、降水量和陣風取 11:00 欄位。這些時段欄位代表 10:00 至 11:00，跨午夜使用次日資料。
4. 每個外部 HTTP 請求最多送 2 次，連線逾時 4 秒、讀取逾時 12 秒。逾時、連線中斷與 HTTP 408／429／500／502／503／504 可重試 1 次，通常等待 0.5 秒。`Retry-After` 如果要求等超過 2 秒或指定日期，會直接請使用者稍後再試。一般 4xx、TLS 與資料格式異常直接回報。

## 執行追蹤與失敗情境

範例輸入為「我明天早上 8 點想從臺北車站騎機車到武嶺，幫我看看沿途天氣」。固定資料中，Agent 判斷行程欄位完整後叫用 `get_route`，觀察到 292.8 km 與 9 個檢查點，再叫用 `get_weather`。收到完整預報後，回覆第一點時間為 11/23 08:00，末點為 16:30。接著輸入「晚兩個小時出發呢」，原路線保留，工具紀錄只有 `get_weather`。完整紀錄與測試輸出在 `evidence/`。

| 失敗／中斷狀況 | 原因 | 系統處理與復原方式 |
| --- | --- | --- |
| 只輸入「明天從臺北車站到武嶺」。 | 只有日期，缺少出發時刻。 | 暫存日期和起終點，先補問。回答「早上八點」即可繼續。 |
| 查 2026/11/28 15:00 的範例路線。 | 出發仍在預報日期內，但末段時窗超出可取得範圍。 | 取得路線後停止下載天氣，回報最後可用時段。改成較早時間可沿用同一路線。 |
| Open-Meteo 兩次都逾時。 | 即時服務或網路無回應。 | 只重試一次，輸出次數及錯誤，停止產生天氣結果。恢復網路後可在同一對話指定原出發時間重查。 |
| 預報部分檢查點缺陣風。 | 上游該時段未回傳欄位值。 | 仍保留已取得的欄位，缺值標為 `—`，停止產生全程峰值摘要。 |
| 比較 07:00 到 11:00、每 15 分鐘一次。 | 這組時間窗共有 17 個候選。 | 查路前請使用者縮短時間窗或加大間隔。 |

## Planning 評分

預設每 60 分鐘產生候選，支援 15 到 180 分鐘的整分鐘間隔。起始與結束時刻都會納入，每輪最多 9 個候選。跨日輸入要寫明前後兩個日期。

每個檢查點到下一檢查點視為一段。程式在途經整點時切開路段，以該段起始檢查點的逐時降水機率近似各時間片。每片行車分鐘乘以降水機率除以 100，再加總成暴露分數。評分四捨五入至小數第二位，最低分同分時列出所有時刻。最高逐時降水量另外呈現供參考。分數適合比較同一路線的候選，無法表示整趟旅程的遇雨機率。

## 作業 3 實驗與重現

| 檔案 | 內容 |
| --- | --- |
| [dataset.json](experiment/dataset.json) | 15 個固定合成案例、測試輸入、逐時資料與事先計算的預期分數。測試路線為 90 分鐘的合成路線。 |
| [hw2-baseline.zip](experiment/hw2-baseline.zip) | 作業 2 提交版 `0f93a98` 的原始 Python 套件，由 `git archive` 建立。 |
| [run.py](experiment/run.py) | 以兩版原始 Agent 執行相同的自然語言題目，另比對逐分鐘參考解與固定出發時刻。兩版用相同路線、天氣、臺灣時間與模型設定。 |
| [results.json](experiment/results.json) | 實際輸出、每案判定、前後追蹤、天氣批次數、快照與資料雜湊。 |
| [驗收紀錄](evidence/hw3/README.md) | Podman 建置、離線測試、固定展示、即時 API 與瀏覽器操作的紀錄。 |

11 個資料完整的規劃題，作業 2 直接完成 0 個，作業 3 完成 11 個。另有 4 個預報不足或輸入異常案例，皆得到預期的部分結果或補問。固定出發時刻與規劃最低分相比，有 6 個案例分數下降。這組實驗驗證了時間規劃、分數和錯誤分支，預報品質與路上天氣仍會受模型、地形及路線取樣影響。

工具成本另以 P01 比較兩種完成同一個五時刻清單的方法。作業 2 逐時刻手動查 5 次，兩版都沿用同一路線。作業 3 以 1 個批次取得逐時預報再評分。本機延遲為固定資料重播的耗時，線上請求延遲另受服務影響。

## 路線服務與部署

保留 Python、LangGraph、Streamlit、Podman、Open-Meteo 與主機端 Ollama。路線與地點改採免金鑰的 Valhalla 和 Photon，行政區改用國土測繪中心圖資在本地完成。如此可在未設定 Google Cloud 帳務的環境直接驗收。Valhalla 的行車時間與道路限制依地圖資料估算，實際上路以現場標示、交通規則及最新路況為準。

## 資料來源

- 路線使用 Valhalla 公開展示服務，地點使用 Photon 公開展示服務，供低頻率課堂驗收。道路與地點資料 © OpenStreetMap contributors。 [Valhalla](https://valhalla.github.io/valhalla/start/introduction/) · [Photon](https://github.com/komoot/photon#demo-server) · [OpenStreetMap](https://www.openstreetmap.org/copyright)
- 天氣使用 Open-Meteo Forecast API，單位與逐時欄位以服務文件為準。 [Open-Meteo 文件](https://open-meteo.com/en/docs)
- 行政區圖資是內政部國土測繪中心「鄉鎮市區界線（TWD97 經緯度）」1140318 版，政府資料開放授權條款第 1 版。專案將 `TOWN_MOI_1140318.shp` 的 368 筆多邊形簡化容差設定為 0.00012 度，座標取至 0.00001 度，保留縣市與鄉鎮市區名稱，另存為 gzip 壓縮的地理 JSON。 [原始資料集](https://data.gov.tw/dataset/7441) · [授權條款](https://data.gov.tw/license)
