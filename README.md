# RideCast Agent｜作業 2

RideCast 接收機車行程的起點、終點與出發時間。它沿道路抽出檢查點，估算每一點的經過時間，查出對應的逐時降水機率、降水量、氣溫與陣風。對話支援補填缺少的欄位、改出發時間，以及單獨追問陣風、降水或氣溫。作業 2 的每輪分析採用一個出發時間。

## 用 Podman 啟動

Linux 可直接使用 Podman。Windows 或 macOS 初次使用時，安裝 Podman 後建立並啟動 `podman machine`。若已有機器，執行 `podman machine list` 檢查名稱與狀態，再啟動即可。第一次建置需要網路下載基礎映像與套件。

```bash
podman machine init
podman machine start
```

解壓縮繳交包或取得 repository 後，在有 `Containerfile` 的目錄執行：

```bash
podman build -t ridecast-hw2 .
podman run --rm -p 127.0.0.1:8501:8501 ridecast-hw2
```

打開 [http://localhost:8501](http://localhost:8501)。第一次請點 **查詢範例行程**，接著點 **晚兩小時出發**。展開 **查看 Agent 執行追蹤**，即可看到每一步的決策與工具輸出摘要。回合紀錄可下載為 JSON。

| 資料模式 | 用法 |
| --- | --- |
| 固定展示資料 | 預設模式。模擬日期為 2026/11/22 12:00，範例路線為臺北車站到武嶺，路線與天氣皆是合成資料。已建好的映像可離線跑範例。 |
| 即時查詢 | 在左欄切換。使用 Photon、Valhalla 與 Open-Meteo，需要網路，不需金鑰。可輸入地點或 `緯度, 經度`。請勿在公開服務查詢中輸入私人地址或敏感地點。 |

### 測試與 CLI

```bash
podman run --rm --network=none ridecast-hw2 python -m unittest discover -s tests -v
podman run --rm --network=none ridecast-hw2 python -m ridecast.cli --json
podman run --rm ridecast-hw2 python -m ridecast.cli --mode live --json
```

指定 `--query` 可自行輸入行程。同一個指令可重複使用 `--query`，後一輪會接續前一輪。GUI 和 CLI 都走同一個 LangGraph。開發時也可在 Python 3.12 環境安裝 `requirements.txt`，執行 `python -m streamlit run app.py`。

### 接上 Ollama

Ollama 運行於主機或獨立伺服器。下載作業 1 規劃的模型 `ollama pull qwen2.5:7b`，並讓容器可以連到 Ollama 的 API。下列為從容器連回主機的範例，若使用其他主機或容器網路，請設定實際位址。Ollama 要在可從容器到達的介面上監聽，`OLLAMA_HOST` 需在啟動 Ollama 前設定。請限制服務存取於自己的主機與容器網路。

```bash
podman run --rm -p 127.0.0.1:8501:8501 -e OLLAMA_URL=http://host.containers.internal:11434 -e OLLAMA_MODEL=qwen2.5:7b ridecast-hw2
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
    R -->|路線可用| W
    R -->|查詢失敗| F
    W -->|回傳資料或缺值| S
    W -->|逾時或範圍不足| F
```

本階段採用有界的狀態決策與工具工作流。取得路線後依工具觀察決定是否繼續查天氣，同一路線改時間時直接重算 ETA。路線依起終點保存在單次對話中。只換關注項目時，若出發時間相同且預報取得未逾 15 分鐘，沿用該預報。工具順序由 LangGraph 的條件邊控制，讓每個成功或失敗分支都能重現。完整 ReAct 迴圈留待需要動態重排工具時評估。各次呼叫上限由有向無環圖限制為一輪最多一次路線工具和一次天氣工具，框架另設 `recursion_limit=8`。Ollama 欄位擷取每輪最多一次。

## Tool 定義

| Tool | 目的與輸入 | 輸出 | Error handling |
| --- | --- | --- | --- |
| `get_route(origin, destination)` | 兩個地點字串或座標。即時模式由 Photon 查地點，Valhalla 以 `motor_scooter` 取得道路與行車估計。 | 地點解析結果、總距離與總秒數，以及檢查點的座標、里程、累積秒數與鄉鎮市區。 | 起終點太近、查無地點、同名多處、無道路或格式異常時回報並停止。行政區無法辨識時以檢查點編號呈現。 |
| `get_weather(route, depart, now)` | 路線檢查點、臺灣時區出發時間、查詢基準時間。計算 ETA 後，向 Open-Meteo 批次查詢。 | 每點 ETA、逐時區間、降水機率（%）、降水量（mm）、氣溫（°C）與 10 公尺陣風（km/h），附來源與資料取得時間。 | 先攔截超出七天預報的出發或抵達時段。缺值保留空值並顯示 `—`。全部缺值時回報無資料，部分缺值時只提供檢查點表與缺值說明。 |

### 取樣、ETA 與預報對齊

1. 以路線總距離除以 30 km 後向上取整，決定分段數，分段上限為 8。沿道路折線的累積球面距離等分取樣，保留起點和終點，因此共有 2 至 9 個檢查點。碰到上限時，間距可能超過 30 km。
2. 把每點所在的累積距離比例乘上路線總行車秒數，加入出發時間得到 ETA。這是平均速率估算，未計入休息或即時路況。將取樣座標與本機鄉鎮市區邊界套疊，邊界附近可能因簡化產生誤差。
3. 以 `Asia/Taipei` 對齊。若 ETA 為 10:07，氣溫取 API 的 10:00 瞬時值，降水機率、降水量和陣風取 11:00 欄位，因為 API 這些欄位描述前一小時，即 10:00 至 11:00。跨午夜會使用次日期。
4. 每個外部 HTTP 請求最多送 2 次，連線逾時 4 秒、讀取逾時 12 秒。逾時、連線中斷與 HTTP 408／429／500／502／503／504 可重試 1 次，通常等待 0.5 秒。`Retry-After` 如果要求等超過 2 秒或指定日期，會直接請使用者稍後再試。一般 4xx、TLS 與資料格式異常直接回報。

## 執行追蹤與失敗情境

範例輸入為「我明天早上 8 點想從臺北車站騎機車到武嶺，幫我看看沿途天氣」。固定資料中，Agent 判斷行程欄位完整後叫用 `get_route`，觀察到 292.8 km 與 9 個檢查點，再叫用 `get_weather`。收到完整預報後，回覆第一點時間為 11/23 08:00，末點為 16:30。接著輸入「晚兩個小時出發呢」，原路線保留，工具紀錄只有 `get_weather`。完整紀錄與測試輸出在 `evidence/`。

| 失敗／中斷狀況 | 原因 | 系統處理與復原方式 |
| --- | --- | --- |
| 只輸入「明天從臺北車站到武嶺」。 | 只有日期，缺少出發時刻。 | 暫存日期和起終點，先補問。回答「早上八點」即可繼續。 |
| 查 2026/11/28 15:00 的範例路線。 | 出發仍在預報日期內，但末段時窗超出可取得範圍。 | 取得路線後停止下載天氣，回報最後可用時段。改成較早時間可沿用同一路線。 |
| Open-Meteo 兩次都逾時。 | 即時服務或網路無回應。 | 只重試一次，輸出次數及錯誤，停止產生天氣結果。恢復網路後可在同一對話指定原出發時間重查。 |
| 預報部分檢查點缺陣風。 | 上游該時段未回傳欄位值。 | 仍保留已取得的欄位，缺值標為 `—`，停止產生全程峰值摘要。 |

## 與作業 1 的實作差異

保留 Python、LangGraph、Streamlit、Podman、Open-Meteo 與主機端 Ollama。路線與地點改採免金鑰的 Valhalla 和 Photon，行政區改用國土測繪中心圖資在本地完成。如此可在未設定 Google Cloud 帳務的環境直接驗收。Valhalla 的行車時間與道路限制依地圖資料估算，實際上路以現場標示、交通規則及最新路況為準。

## 資料來源

- 路線使用 Valhalla 公開展示服務，地點使用 Photon 公開展示服務，供低頻率課堂驗收。道路與地點資料 © OpenStreetMap contributors。 [Valhalla](https://valhalla.github.io/valhalla/start/introduction/) · [Photon](https://github.com/komoot/photon#demo-server) · [OpenStreetMap](https://www.openstreetmap.org/copyright)
- 天氣使用 Open-Meteo Forecast API，單位與逐時欄位以服務文件為準。 [Open-Meteo 文件](https://open-meteo.com/en/docs)
- 行政區圖資是內政部國土測繪中心「鄉鎮市區界線（TWD97 經緯度）」1140318 版，政府資料開放授權條款第 1 版。專案將 `TOWN_MOI_1140318.shp` 的 368 筆多邊形簡化容差設定為 0.00012 度，座標取至 0.00001 度，保留縣市與鄉鎮市區名稱，另存為 gzip 壓縮的地理 JSON。 [原始資料集](https://data.gov.tw/dataset/7441) · [授權條款](https://data.gov.tw/license)
