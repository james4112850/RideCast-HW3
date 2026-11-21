# 作業 2 驗收紀錄

| 檔案 | 內容 |
| --- | --- |
| `demo-trace.json` | 固定資料查詢、延後兩個小時、陣風追問。包含完整工具追蹤與逐點原始欄位。 |
| `failure-traces.json` | 缺出發時刻、超出預報以及展示路線不符的實際回應。缺出發時刻的案例也記錄補答後的復原。 |
| `live-trace.json` | 2026/11/22 對 Photon、Valhalla 與 Open-Meteo 送出的即時查詢。查詢結果隨地圖與預報更新。 |
| `ollama-trace.json` | 本機 Qwen2.5 7B 擷取起終點後，Agent 以固定資料繼續跑完。 |
| `tests-windows.txt` | Windows Python 執行的自動測試輸出。 |
| `podman-build-test.txt` | Linux 上的 Podman 建置、無網路測試與瀏覽器啟動驗收。 |
| `podman-demo.json` | 在 `podman run --network=none` 執行 CLI 的完整輸出。 |
| `podman-live-trace.json` | 在 Podman 內以免金鑰的即時模式驗證臺北車站至武嶺的 9 個檢查點。兩小時追問沿用路線，只重新查詢預報。 |
| `podman-ollama.json` | 容器透過測試主機網路呼叫容器外的 Ollama，擷取欄位後完成查詢。 |
| `verification.json` | 測試數量、執行環境與版本摘要。 |

固定展示中的路線與天氣都是合成資料。重試、缺值與重複地名測試以受控回應模擬 API 狀況，讓每次重跑的預期結果一致。
