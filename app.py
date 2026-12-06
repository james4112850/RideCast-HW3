import json
import os

import streamlit as st

from ridecast.agent import Memory, RideCast
from ridecast.cli import comparison_table, serialize, weather_table
from ridecast.config import DEMO_COMPARE_QUERY, DEMO_QUERY


st.set_page_config(page_title="RideCast｜沿途天氣", page_icon="🌦️", layout="wide")
st.html("""<style>
.block-container {max-width: 1120px; padding-top: 2.2rem;}
@media (max-width: 640px) {.block-container {padding-top: 1.6rem;}}
[data-testid=stMetric] {background: #f0f5f4; border-radius: .75rem; padding: .85rem 1rem;}
[data-testid=stMetricValue] {font-size: clamp(1rem, 2.5vw, 1.45rem);}
</style>""")
st.title("RideCast 沿途天氣")
st.caption("查詢機車沿途的逐時天氣，或比較不同出發時刻的降雨暴露。時間皆為臺灣時間。")

with st.sidebar:
    st.header("查詢設定")
    mode_label = st.radio("資料來源", ("固定展示資料", "即時查詢"))
    mode = "demo" if mode_label == "固定展示資料" else "live"
    if mode == "demo":
        st.info("展示日期固定為 2026/11/22。路線與天氣使用合成資料。")
    else:
        st.caption("即時模式需要網路，地點、路線與天氣會向外部服務查詢。")
    if os.getenv("OLLAMA_URL", "").strip():
        st.caption(f"語言模型已設定 · {os.getenv('OLLAMA_MODEL', 'qwen2.5:7b')}")
    st.caption("地圖資料 © OpenStreetMap contributors。行政區資料來自內政部國土測繪中心。")
    clear = st.button("清除對話", width="stretch")

if clear or st.session_state.get("mode") != mode:
    st.session_state.update(mode=mode, memory=Memory(), history=[])


def show_turn(turn, index):
    with st.chat_message("user"):
        st.text(turn["text"])
    with st.chat_message("assistant"):
        if turn["status"] == "error":
            st.error(turn["answer"])
        elif turn["status"] == "partial":
            st.warning(turn["answer"])
        else:
            st.write(turn["answer"])
        report = turn.get("report")
        comparison = turn.get("comparison")
        if report:
            memory = turn["memory"]
            route = memory.route
            st.text(f"{route.origin} → {route.destination}")
            departure, length, duration = st.columns(3)
            departure.metric("出發", memory.draft.depart.strftime("%m/%d %H:%M"))
            length.metric("總里程", f"{route.km:.1f} km")
            minutes = round(route.seconds / 60)
            duration.metric("預估行車時間", f"{minutes // 60} 小時 {minutes % 60} 分")
            st.dataframe(weather_table(report), width="stretch", hide_index=True, placeholder="—", column_config={
                "里程 (km)": st.column_config.NumberColumn(format="%.1f"),
                "降水量 (mm)": st.column_config.NumberColumn(format="%.1f"),
                "氣溫 (°C)": st.column_config.NumberColumn(format="%.1f"),
                "陣風 (km/h)": st.column_config.NumberColumn(format="%.1f"),
            })
            st.caption(f"路線 {route.source} · 天氣 {report.source} · 資料時間 {report.retrieved:%Y/%m/%d %H:%M:%S}")
            st.caption("ETA 依路線累積里程比例估算，未計入停留。氣溫取時段起始值，降水與陣風取表列區間。")
        if comparison:
            route = turn["memory"].route
            st.text(f"{route.origin} → {route.destination} · {route.km:.1f} km")
            st.dataframe(comparison_table(comparison), width="stretch", hide_index=True, placeholder="—", column_config={
                "降雨暴露（分）": st.column_config.NumberColumn(format="%.2f"),
                "最高逐時降水量（mm）": st.column_config.NumberColumn(format="%.1f"),
            })
            if comparison.retrieved:
                st.caption(f"路線 {route.source} · 天氣 {comparison.source} · 資料時間 {comparison.retrieved:%Y/%m/%d %H:%M:%S}")
            st.caption("分數按行車分鐘與逐時降水機率加權，分數越低代表預估暴露越少。最高逐時降水量單獨列供參考。")
        with st.expander("查看 Agent 執行追蹤"):
            st.caption(f"這一輪耗時 {turn['elapsed_ms']} ms")
            for entry in turn["trace"]:
                st.text(f"{entry['階段']} · {entry['內容']}")
                details = {key: value for key, value in entry.items() if key not in ("階段", "內容")}
                if details:
                    st.json(details, expanded=False)
            st.download_button("下載這一輪紀錄", json.dumps(serialize(turn), ensure_ascii=False, indent=2, default=str),
                               file_name="ridecast-trace.json", mime="application/json", key=f"trace_{index}")


for index, item in enumerate(st.session_state.history):
    show_turn(item, index)

example = None
if not st.session_state.history:
    st.markdown("**輸入起點、終點和出發時間，或指定比較時間窗**")
    st.text(DEMO_COMPARE_QUERY)
    single, planning = st.columns(2)
    if single.button("查詢範例行程", width="stretch"):
        example = DEMO_QUERY
    if planning.button("比較範例時段", type="primary", width="stretch"):
        example = DEMO_COMPARE_QUERY
elif st.session_state.memory.route and st.session_state.memory.draft.key == st.session_state.memory.route_key:
    departure = st.session_state.memory.draft.depart
    planning, later, wind = st.columns(3)
    if planning.button("比較 07:00 到 11:00", width="stretch"):
        day = departure.strftime("%Y-%m-%d") if departure else "明天"
        example = f"{day} 07:00 到 11:00 何時出發較少遇雨？"
    if departure and later.button("晚兩小時出發", width="stretch"):
        example = "晚兩個小時出發呢"
    if departure and wind.button("沿途陣風", width="stretch"):
        example = "沿途陣風呢"
    latest = st.session_state.history[-1].get("comparison")
    if latest and len(latest.best_departures) == 1:
        if later.button("查詢最低分時刻的天氣", width="stretch"):
            example = latest.best_departures[0].strftime("%Y-%m-%d %H:%M")

user_query = st.chat_input("例如：明天 08:00 從臺北車站到武嶺", max_chars=500) or example
if user_query:
    with st.spinner("正在處理行程…"):
        current = RideCast.from_environment(mode).respond(user_query, st.session_state.memory)
    st.session_state.memory = current["memory"]
    st.session_state.history = [*st.session_state.history, current][-16:]
    st.rerun()
