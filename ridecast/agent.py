import os
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TypedDict

import requests
from langgraph.graph import END, START, StateGraph

from .config import DEMO_NOW, FORECAST_DAYS, TAIPEI
from .intent import Trip, model_entities, normalized, parse
from .planning import Comparison, DepartureWindow, compare_departures
from .tools import DemoTools, HttpClient, LiveTools, Route, ToolError, Weather, final_forecast_hour


@dataclass(frozen=True)
class Memory:
    draft: Trip = field(default_factory=Trip)
    route_key: tuple[str, str] | None = None
    route: Route | None = None
    weather: Weather | None = None
    weather_depart: datetime | None = None
    comparison_pending: bool = False
    pending_window: DepartureWindow | None = None


class Turn(TypedDict, total=False):
    text: str
    now: datetime
    memory: Memory
    trace: list[dict]
    next_step: str
    status: str
    answer: str
    error_code: str
    report: Weather | None
    window: DepartureWindow
    comparison: Comparison
    elapsed_ms: int


def event(state: Turn, kind: str, detail: str, **fields) -> list[dict]:
    return [*state["trace"], {"階段": kind, "內容": detail, **fields}]


def result(state: Turn, status: str, answer: str, code: str = "") -> dict:
    return {"status": status, "answer": answer, "error_code": code, "next_step": "finish",
            "trace": event(state, "Decision", answer)}


def summary(weather: Weather, focus: str) -> tuple[str, str]:
    if all(row.incomplete and all(value is None for value in (
        row.temperature, row.probability, row.precipitation, row.gust
    )) for row in weather.rows):
        return "error", "所有檢查點都缺少可用的逐時數值。請稍後重新查詢。"
    missing = sum(row.incomplete for row in weather.rows)
    if missing:
        return "partial", f"{missing}/{len(weather.rows)} 個檢查點有缺值。表格用「—」標示缺值，請補查這些路段。"
    findings = []
    if focus in ("全部", "降水"):
        peak = max(weather.rows, key=lambda row: row.probability)
        findings.append(f"取樣點最高逐時降水機率為 {peak.probability:g}%（{peak.checkpoint.district}）。")
    if focus in ("全部", "陣風"):
        peak = max(weather.rows, key=lambda row: row.gust)
        findings.append(f"取樣點最高陣風為 {peak.gust:g} km/h（{peak.checkpoint.district}）。")
    if focus in ("全部", "氣溫"):
        values = [row.temperature for row in weather.rows]
        findings.append(f"取樣點氣溫約 {min(values):g}–{max(values):g} °C。")
    return "ok", " ".join(findings)


class RideCast:
    def __init__(self, mode: str = "demo", ollama_url: str = "", model: str = "qwen2.5:7b", tools=None):
        if mode not in ("demo", "live"):
            raise ValueError("mode must be demo or live")
        self.mode = mode
        self.ollama_url = ollama_url
        self.model = model
        self.http = HttpClient()
        self.tools = tools if tools is not None else DemoTools() if mode == "demo" else LiveTools(self.http)
        graph = StateGraph(Turn)
        graph.add_node("understand", self.understand)
        graph.add_node("get_route", self.get_route)
        graph.add_node("get_weather", self.get_weather)
        graph.add_node("compare_departures", self.compare_departures)
        graph.add_node("finish", self.finish)
        graph.add_edge(START, "understand")
        graph.add_conditional_edges("understand", lambda turn: turn["next_step"],
                                    ["get_route", "get_weather", "compare_departures", "finish"])
        graph.add_conditional_edges("get_route", lambda turn: turn["next_step"], ["get_weather", "compare_departures", "finish"])
        graph.add_edge("get_weather", "finish")
        graph.add_edge("compare_departures", "finish")
        graph.add_edge("finish", END)
        self.graph = graph.compile()

    @classmethod
    def from_environment(cls, mode: str, use_model: bool = True):
        url = os.getenv("OLLAMA_URL", "").strip() if use_model else ""
        return cls(mode, url, os.getenv("OLLAMA_MODEL", "qwen2.5:7b"))

    def respond(self, text: str, memory: Memory | None = None, now: datetime | None = None) -> Turn:
        started = time.perf_counter()
        clock = (now.astimezone(TAIPEI) if now else DEMO_NOW if self.mode == "demo" else datetime.now(TAIPEI))
        self.http.attempts.clear()
        turn = self.graph.invoke({"text": text, "now": clock, "memory": memory or Memory(),
                                  "trace": [{"階段": "User Input", "內容": text}]},
                                 config={"recursion_limit": 8})
        turn["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
        return turn

    def understand(self, turn: Turn) -> dict:
        text = normalized(turn["text"])
        if not text or len(text) > 500:
            return result(turn, "clarify", "請輸入 1 到 500 字的機車行程問題。", "invalid_input")
        memory = turn["memory"]
        base, now = memory.draft, turn["now"]
        intent = parse(text, now, base.depart)
        if intent.error:
            return result(turn, "clarify", intent.error, "invalid_window" if intent.comparison else "invalid_input")
        incomplete_route = not (intent.origin or base.origin) or not (intent.destination or base.destination)
        if self.ollama_url and incomplete_route:
            trace = event(turn, "Tool Call", f"Ollama／{self.model} 擷取地點與出發時間")
            try:
                intent = model_entities(text, intent, now, base.depart, self.ollama_url, self.model)
                observed = "完成結構化欄位擷取並檢查原文。"
            except (requests.RequestException, KeyError, TypeError, ValueError):
                observed = "模型服務無法使用或格式異常。沿用規則解析。"
            turn = {**turn, "trace": event({**turn, "trace": trace}, "Observation", observed)}
        changed_route = bool(intent.origin and intent.destination and (intent.origin, intent.destination) != base.key)
        route_replaced = changed_route and all(base.key)
        prior = None if route_replaced else base.depart
        date_hint = intent.date_hint or (None if route_replaced else base.date_hint)
        planning = intent.comparison or (
            memory.comparison_pending and not route_replaced and not intent.clock_given and intent.offset_minutes is None
        )
        depart = intent.depart if intent.clock_given or prior else None
        if depart and not intent.date_given and not prior:
            depart = datetime.combine(date_hint or now.date(), depart.timetz())
        if intent.offset_minutes is not None:
            if not prior:
                return result(turn, "clarify", "請先提供原本的出發日期與時間，才能調整出發時間。", "no_prior_departure")
            if abs(intent.offset_minutes) > FORECAST_DAYS * 24 * 60:
                return result(turn, "clarify", "時間調整超出七天查詢範圍。請直接指定出發時間。", "outside_forecast")
            depart = prior + timedelta(minutes=intent.offset_minutes)
        origin, destination = intent.origin or base.origin, intent.destination or base.destination
        recognized = any((intent.origin, intent.destination, intent.date_given, intent.clock_given,
                          intent.offset_minutes is not None, intent.focus, intent.comparison))
        if not recognized and bool(origin) != bool(destination) and len(text) <= 75 and not re.search(r"[！？?，。]", text):
            origin, destination = origin or text, destination or text
            recognized = True
        if not recognized:
            return result(turn, "clarify", "請輸入起點、終點與出發時間，例如「明天 08:00 從臺北車站到武嶺」。", "missing_input")
        trip = Trip(origin, destination, depart or prior, intent.focus or ("全部" if route_replaced else base.focus), date_hint)
        saved = Memory(trip, memory.route_key, memory.route, memory.weather, memory.weather_depart)
        if planning:
            window = intent.window
            if window and not intent.date_given:
                day = date_hint or (prior or now).date()
                shift = day - window.start.date()
                window = replace(window, start=window.start + shift, end=window.end + shift)
            if not window and not route_replaced and not intent.date_given:
                window = memory.pending_window
            return self.prepare_comparison(turn, saved, window)
        missing = [label for label, value in (("起點", trip.origin), ("終點", trip.destination), ("出發時間", trip.depart)) if not value]
        if missing:
            return {**result(turn, "clarify", "還需要「" + "、".join(missing) + "」。可用「終點：武嶺」或「明天 08:00」補上。", "missing_fields"),
                    "memory": saved}
        if trip.depart < now.replace(second=0, microsecond=0) or trip.depart.date() >= now.date() + timedelta(days=FORECAST_DAYS):
            return {**result(turn, "clarify", f"出發時間須介於現在與 {(now + timedelta(days=FORECAST_DAYS - 1)):%m/%d} 的預報期間。請指定新時間。", "outside_forecast"),
                    "memory": saved}
        if trip.key != memory.route_key or memory.route is None:
            return {"memory": saved, "next_step": "get_route",
                    "trace": event(turn, "Decision", "欄位完整。需要取得一般機車道路與沿途取樣點。")}
        only_focus = intent.focus and not any((intent.origin, intent.destination, depart))
        if only_focus and memory.weather and memory.weather_depart == trip.depart and now - memory.weather.retrieved <= timedelta(minutes=15):
            status, answer = summary(memory.weather, trip.focus)
            return {**result(turn, status, "沿用剛才的預報。" + answer), "memory": saved, "report": memory.weather}
        return {"memory": saved, "next_step": "get_weather",
                "trace": event(turn, "Decision", "沿用本次對話的路線。依出發時間重算 ETA 並查詢預報。")}

    @staticmethod
    def prepare_comparison(turn: Turn, saved: Memory, window: DepartureWindow | None) -> dict:
        trip, now = saved.draft, turn["now"]
        pending = replace(saved, comparison_pending=True, pending_window=window)
        if window:
            try:
                window.candidates()
            except ValueError as error:
                return {**result(turn, "clarify", str(error), "invalid_window"),
                        "memory": replace(pending, pending_window=None)}
            if not now.replace(second=0, microsecond=0) <= window.start < final_forecast_hour(now):
                return {**result(turn, "clarify", f"時間窗請從現在到 {final_forecast_hour(now):%m/%d %H:%M} 之前開始。", "outside_forecast"),
                        "memory": replace(pending, pending_window=None)}
        missing = [label for label, value in (("起點", trip.origin), ("終點", trip.destination), ("出發時間窗", window)) if not value]
        if missing:
            answer = "還需要「" + "、".join(missing) + "」。可用「終點：武嶺」或「明天 07:00 到 11:00」補上。"
            return {**result(turn, "clarify", answer, "missing_fields"), "memory": pending}
        reuse = trip.key == saved.route_key and saved.route is not None
        return {"memory": saved, "window": window, "next_step": "compare_departures" if reuse else "get_route",
                "trace": event(turn, "Decision", "沿用路線，依時間窗規劃候選。" if reuse
                               else "已取得比較條件，先查路線再規劃候選。")}

    def get_route(self, turn: Turn) -> dict:
        trip = turn["memory"].draft
        trace = event(turn, "Tool Call", "get_route", 起點=trip.origin, 終點=trip.destination)
        view = {**turn, "trace": trace}
        try:
            route = self.tools.get_route(*trip.key)
        except ToolError as error:
            return self.failed(view, error, self.http.attempts[:])
        observed = event(view, "Observation", f"{route.source}，{route.km:.1f} km，{len(route.checkpoints)} 個檢查點。",
                         HTTP=self.http.attempts[:])
        next_step = "compare_departures" if "window" in turn else "get_weather"
        decision = ("已取得路線，為各候選時刻使用同一批逐時預報。"
                    if next_step == "compare_departures" else "已取得道路幾何與總行車時間，接著查各點 ETA 對應的時段。")
        return {"memory": Memory(trip, trip.key, route), "next_step": next_step,
                "trace": event({**turn, "trace": observed}, "Decision", decision)}

    def get_weather(self, turn: Turn) -> dict:
        memory = turn["memory"]
        trip = memory.draft
        trace = event(turn, "Tool Call", "get_weather", 出發時間=trip.depart.isoformat(), 檢查點=len(memory.route.checkpoints))
        view = {**turn, "trace": trace}
        offset = len(self.http.attempts)
        try:
            report = self.tools.get_weather(memory.route, trip.depart, turn["now"])
        except ToolError as error:
            return self.failed(view, error, self.http.attempts[offset:])
        observed = event(view, "Observation", f"{report.source}回傳 {len(report.rows)} 個檢查點。",
                         缺值點=sum(row.incomplete for row in report.rows), HTTP=self.http.attempts[offset:])
        status, answer = summary(report, trip.focus)
        saved = Memory(trip, memory.route_key, memory.route, report if status != "error" else None, trip.depart)
        code = {"error": "no_weather", "partial": "partial_weather"}.get(status, "")
        return {**result({**turn, "trace": observed}, status, answer, code), "memory": saved, "report": report}

    def compare_departures(self, turn: Turn) -> dict:
        window = turn["window"]
        trace = event(turn, "Tool Call", "compare_departures", 開始=window.start.isoformat(),
                      結束=window.end.isoformat(), 間隔分鐘=window.interval)
        view = {**turn, "trace": trace}
        offset = len(self.http.attempts)
        try:
            comparison = compare_departures(turn["memory"].route, window, turn["now"], self.tools)
        except ToolError as error:
            return self.failed(view, error, self.http.attempts[offset:])
        candidates = comparison.candidates
        scored = sum(candidate.exposure_minutes is not None for candidate in candidates)
        observed = event(view, "Observation", f"{len(candidates)} 個候選，可評分 {scored} 個。",
                         來源=comparison.source, HTTP=self.http.attempts[offset:])
        if comparison.best_departures:
            times = "、".join(f"{time:%m/%d %H:%M}" for time in comparison.best_departures)
            best_score = min(candidate.exposure_minutes for candidate in candidates)
            status, code = "ok", ""
            label = "預估降雨暴露最低的出發時間" if len(comparison.best_departures) == 1 else "預估降雨暴露最低，同分時刻"
            answer = f"{label}為 {times}。暴露分數為 {best_score:.2f} 分鐘。"
        elif all(candidate.status == "outside_forecast" for candidate in candidates):
            status, code = "error", "outside_forecast"
            answer = f"各方案的抵達時間均超出預報範圍（最後可用時段結束於 {final_forecast_hour(turn['now']):%m/%d %H:%M}）。請將時間窗提前。"
        else:
            status, code = ("partial", "comparison_incomplete") if scored else ("error", "comparison_incomplete")
            answer = f"有 {len(candidates) - scored} 個候選缺少降水機率或超出預報範圍。表格列出可核對的分數，待全數可評分時才推薦。"
        return {**result({**turn, "trace": observed}, status, answer, code), "comparison": comparison}

    @staticmethod
    def failed(turn: Turn, error: ToolError, attempts: list[dict]) -> dict:
        trace = event(turn, "Observation", str(error), code=error.code, attempts=error.attempts, HTTP=attempts)
        return result({**turn, "trace": trace}, "error", str(error), error.code)

    @staticmethod
    def finish(turn: Turn) -> dict:
        return {"trace": event(turn, "Final", turn["answer"], 狀態=turn["status"])}
