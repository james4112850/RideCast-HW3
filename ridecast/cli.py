import argparse
import json
from dataclasses import asdict

from .agent import RideCast
from .config import DEMO_QUERY
from .planning import Comparison


CANDIDATE_STATUS = {
    "ok": "可評分",
    "missing_probability": "缺少降水機率",
    "outside_forecast": "超出預報範圍",
}


def weather_table(report) -> list[dict]:
    if not report:
        return []
    return [{
        "檢查點": index,
        "鄉鎮市區": row.checkpoint.district,
        "里程 (km)": round(row.checkpoint.km, 1),
        "ETA": row.eta.strftime("%m/%d %H:%M"),
        "預報時段": f"{row.hour_start:%m/%d %H:%M} ~ {row.hour_end:%H:%M}",
        "降水機率 (%)": row.probability,
        "降水量 (mm)": row.precipitation,
        "氣溫 (°C)": row.temperature,
        "陣風 (km/h)": row.gust,
    } for index, row in enumerate(report.rows, start=1)]


def comparison_table(comparison: Comparison) -> list[dict]:
    return [{
        "出發": candidate.departure.strftime("%m/%d %H:%M"),
        "預估抵達": candidate.arrival.strftime("%m/%d %H:%M"),
        "降雨暴露（分）": candidate.exposure_minutes,
        "最高逐時降水量（mm）": candidate.peak_precipitation_mm,
        "狀態": ("最低分" if candidate.departure in comparison.best_departures else
               CANDIDATE_STATUS[candidate.status]),
    } for candidate in comparison.candidates]


def serialize(turn):
    memory = turn["memory"]
    route, report = memory.route, turn.get("report")
    current_route = route and memory.draft.key == memory.route_key
    data = {
        "clock": turn["now"].isoformat(), "status": turn["status"], "error_code": turn.get("error_code", ""),
        "answer": turn["answer"], "trip": asdict(memory.draft), "elapsed_ms": turn["elapsed_ms"],
        "route": {"origin": route.origin, "destination": route.destination, "km": route.km,
                  "seconds": route.seconds, "source": route.source} if current_route else None,
        "weather": asdict(report) if report else None, "trace": turn["trace"],
    }
    if "comparison" in turn:
        data["comparison"] = asdict(turn["comparison"])
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description="RideCast Agent CLI")
    parser.add_argument("--mode", choices=("demo", "live"), default="demo")
    parser.add_argument("--query", action="append", help="重複 --query 可在同一行程中追問")
    parser.add_argument("--json", action="store_true", help="輸出完整結構化資料與執行紀錄")
    parser.add_argument("--no-model", action="store_true", help="只用規則解析，忽略 Ollama 設定")
    args = parser.parse_args()
    agent = RideCast.from_environment(args.mode, use_model=not args.no_model)
    memory = None
    records = []
    for text in args.query or [DEMO_QUERY]:
        turn = agent.respond(text, memory)
        memory = turn["memory"]
        records.append(serialize(turn))
        if not args.json:
            print(f"{agent.tools.mode} | {turn['status']} | {turn['elapsed_ms']} ms")
            print(turn["answer"])
            for row in weather_table(turn.get("report")):
                print(" | ".join("—" if value is None else str(value) for value in row.values()))
            if comparison := turn.get("comparison"):
                rows = comparison_table(comparison)
                print(" | ".join(rows[0]))
                for row in rows:
                    print(" | ".join("—" if value is None else str(value) for value in row.values()))
    if args.json:
        print(json.dumps({"mode": agent.tools.mode, "turns": records}, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
