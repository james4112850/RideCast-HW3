import argparse
import hashlib
import importlib
import importlib.util
import json
import platform
import sys
import tempfile
import time
import zipfile
from dataclasses import asdict
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from statistics import mean, median

from ridecast import agent, geo, tools
from ridecast.config import TAIPEI


ROOT = Path(__file__).parent
BASELINE = ROOT / "hw2-baseline.zip"
BASELINE_COMMIT = "0f93a989faecfc2723870e91ff8a679a8788d5e4"
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def timestamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M")


class Fixture:
    def __init__(self, dataset, case, now):
        self.case = case
        self.route = dataset["route"]
        self.points = self.route["checkpoints"]
        first = now.replace(hour=0, minute=0)
        self.last = first + 167 * HOUR
        hours = [first + offset * HOUR for offset in range(168)]
        self.payload = []
        for index in range(len(self.points)):
            probabilities = [self.probability(index, hour) for hour in hours]
            self.payload.append({"hourly": {
                "time": [timestamp(hour) for hour in hours],
                "precipitation_probability": probabilities,
                "precipitation": [None if value is None else round(value / 40, 2) for value in probabilities],
                "temperature_2m": [22] * len(hours),
                "wind_gusts_10m": [20] * len(hours),
            }})

    def probability(self, index, hour):
        stamp = timestamp(hour)
        shared = self.case.get("hours", {}).get(stamp, self.case["default_probability"])
        return self.case.get("locations", {}).get(str(index), {}).get(stamp, shared)

    def minute_reference(self, departure):
        # The fixture times are integral minutes, so a minute-by-minute reference is independent
        # of the agent's segment splitting. Each minute starts in exactly one hourly interval.
        if departure + self.points[-1]["minutes"] * MINUTE > self.last:
            return None
        total = 0
        for index, (left, right) in enumerate(pairwise(self.points)):
            for minute in range(left["minutes"], right["minutes"]):
                when = departure + minute * MINUTE
                hour_end = when.replace(minute=0) + HOUR
                probability = self.probability(index, hour_end)
                if probability is None:
                    return None
                total += probability
        return total / 100


class ReplayTools:
    mode = "受控合成資料"

    def __init__(self, fixture, tool_module, geo_module):
        self.fixture = fixture
        self.module = tool_module
        self.calls = []
        route = fixture.route
        points = tuple(geo_module.Checkpoint(point["lat"], point["lon"], point["km"],
                                            point["minutes"] * 60, point["district"]) for point in fixture.points)
        self.route = tool_module.Route(route["origin"], route["destination"], route["km"], points[-1].seconds,
                                       points, self.mode)

    def get_route(self, origin, destination):
        self.calls.append("route")
        if (origin, destination) != (self.route.origin, self.route.destination):
            raise self.module.ToolError("unexpected_fixture_route", "輸入地點與實驗路線不符。")
        return self.route

    def get_weather(self, route, depart, now):
        slots = self.module.forecast_targets(route, depart, now)
        self.calls.append("weather")
        return self.module.build_weather(route, slots, self.fixture.payload, self.mode, now)

    def get_forecast(self, route, now, start, end):
        self.calls.append("forecast")
        return self.module.build_forecast(route, self.fixture.payload, self.mode, now)


def load_baseline(directory):
    with zipfile.ZipFile(BASELINE) as archive:
        if archive.comment.decode("ascii") != BASELINE_COMMIT:
            raise ValueError("作業 2 封存檔的 commit 與評估設定不符。")
        archive.extractall(directory)
    init = Path(directory) / "ridecast" / "__init__.py"
    spec = importlib.util.spec_from_file_location("ridecast_hw2", init)
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    return tuple(importlib.import_module(f"ridecast_hw2.{name}") for name in ("agent", "tools", "geo"))


def new_pair(fixture, baseline):
    baseline_agent, baseline_tools, baseline_geo = baseline
    before_tools = ReplayTools(fixture, baseline_tools, baseline_geo)
    after_tools = ReplayTools(fixture, tools, geo)
    return baseline_agent.RideCast(tools=before_tools), agent.RideCast(tools=after_tools)


def run_turns(engine, queries, now):
    memory = None
    records = []
    for query in queries:
        offset = len(engine.tools.calls)
        turn = engine.respond(query, memory, now=now)
        memory = turn["memory"]
        records.append({
            "query": query, "status": turn["status"], "error_code": turn.get("error_code", ""),
            "answer": turn["answer"], "tools": engine.tools.calls[offset:],
            "tool_calls": [item["內容"] for item in turn["trace"] if item["階段"] == "Tool Call"],
            "trace": turn["trace"], "elapsed_ms": turn["elapsed_ms"],
        })
    return turn, records


def single_query(fixture, date):
    return f"{date:%Y-%m-%d %H:%M} 從{fixture.route['origin']}到{fixture.route['destination']}。"


def check_case(dataset, case, now, baseline):
    fixture = Fixture(dataset, case, now)
    before, after = new_pair(fixture, baseline)
    before_turn, before_log = run_turns(before, case["queries"], now)
    after_turn, after_log = run_turns(after, case["queries"], now)
    actual = after_turn.get("comparison")
    expected = case["expected"]
    departures = case.get("departures", dataset["standard_departures"])
    expected_dates = [datetime.fromisoformat(value).replace(tzinfo=TAIPEI) for value in departures]
    expected_best = [departures[index] for index in expected["best"]]
    if [fixture.minute_reference(date) for date in expected_dates] != expected["scores"]:
        raise ValueError(f"{case['id']} 的預設分數與獨立逐分鐘參考值不一致。")
    scores = [item.exposure_minutes for item in actual.candidates] if actual else []
    dates = [timestamp(item.departure) for item in actual.candidates] if actual else []
    best = [timestamp(date) for date in actual.best_departures] if actual else []
    statuses = [item.status for item in actual.candidates] if actual else []
    expected_statuses = expected.get("candidate_statuses", ["ok"] * len(departures))
    expected_calls = expected.get("tool_calls", ["get_route", "compare_departures"])
    checks = {
        "status_and_error": (after_turn["status"], after_turn.get("error_code", "")) ==
                            (expected["status"], expected.get("code", "")),
        "departures": dates == departures,
        "scores": scores == expected["scores"],
        "candidate_statuses": statuses == expected_statuses,
        "best_departures": best == expected_best,
        "last_turn_tools": after_log[-1]["tool_calls"] == expected_calls,
        "batch_count": after_log[-1]["tools"].count("forecast") ==
                       int(any(status != "outside_forecast" for status in expected_statuses)),
    }
    if "first_status" in expected:
        checks["clarify_first_without_tools"] = after_log[0]["status"] == expected["first_status"] and not after_log[0]["tools"]
    decision = {}
    if expected_dates:
        fixed = datetime.fromisoformat(case.get("single_departure", dataset["standard_single_departure"])).replace(tzinfo=TAIPEI)
        fixed_turn, fixed_log = run_turns(before, [single_query(fixture, fixed)], now)
        report = fixed_turn.get("report")
        checks["baseline_single_weather_matches_fixture"] = (
            fixed_turn["status"] == "ok" and report is not None
            and report.rows[0].eta == fixed
            and all(row.probability == fixture.probability(i, row.hour_end) for i, row in enumerate(report.rows))
        )
        fixed_score = fixture.minute_reference(fixed) if checks["baseline_single_weather_matches_fixture"] else None
        decision = {"departure": timestamp(fixed), "exposure_minutes": fixed_score, "turn": fixed_log[0]}
        if fixed_score is not None and actual and actual.best_departures:
            decision["minutes_saved"] = round(fixed_score - min(scores), 2)
    return {
        "id": case["id"], "name": case["name"], "expected": expected, "expected_departures": departures,
        "before_turns": before_log, "before_completed_comparison": bool(before_turn.get("comparison")),
        "after_turns": after_log, "after_comparison": asdict(actual) if actual else None,
        "baseline_single": decision, "checks": checks, "passed": all(checks.values()),
    }


def compare_cost(dataset, now, baseline):
    case = dataset["cases"][0]
    fixture = Fixture(dataset, case, now)
    before, after = new_pair(fixture, baseline)
    grid = [datetime.fromisoformat(value) for value in dataset["standard_departures"]]
    strategies = [
        ("hw2_manual_grid", before, [single_query(fixture, date) for date in grid]),
        ("hw3_planned_grid", after, case["queries"]),
    ]
    report = {}
    for name, engine, queries in strategies:
        elapsed = []
        for repeat in range(8):
            start = time.perf_counter_ns()
            _, turns = run_turns(engine, queries, now)
            duration = (time.perf_counter_ns() - start) / 1e6
            if repeat:
                elapsed.append(duration)
        events = [name for turn in turns for name in turn["tools"]]
        report[name] = {"turns": len(turns), "route_queries": events.count("route"),
                        "weather_batches": events.count("weather") + events.count("forecast"),
                        "median_local_ms": round(median(elapsed), 3), "repetitions": len(elapsed)}
    return report


def main():
    parser = argparse.ArgumentParser(description="重跑 RideCast 作業 3 配對實驗")
    parser.add_argument("--output", type=Path, help="儲存完整 JSON。未指定時印在終端。")
    args = parser.parse_args()
    dataset_path = ROOT / "dataset.json"
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    now = datetime.fromisoformat(dataset["now"]).astimezone(TAIPEI)
    with tempfile.TemporaryDirectory() as directory:
        baseline = load_baseline(directory)
        cases = [check_case(dataset, case, now, baseline) for case in dataset["cases"]]
        cost = compare_cost(dataset, now, baseline)
    feasible = [row for row in cases if row["expected"]["status"] == "ok"]
    guards = [row for row in cases if row["expected"]["status"] != "ok"]
    before_scores = [row["baseline_single"]["exposure_minutes"] for row in feasible]
    savings = [row["baseline_single"].get("minutes_saved") for row in feasible]
    report = {
        "baseline_commit": BASELINE_COMMIT, "baseline_sha256": hashlib.sha256(BASELINE.read_bytes()).hexdigest(),
        "dataset_sha256": hashlib.sha256(dataset_path.read_bytes()).hexdigest(),
        "executed_at": datetime.now(TAIPEI).isoformat(timespec="seconds"),
        "experiment_clock": now.isoformat(), "python": sys.version.split()[0], "platform": platform.system(),
        "summary": {
            "pass": sum(row["passed"] for row in cases), "total": len(cases),
            "feasible_total": len(feasible),
            "before_completed": sum(row["before_completed_comparison"] for row in feasible),
            "after_pass": sum(row["passed"] for row in feasible),
            "guards_total": len(guards), "guards_pass": sum(row["passed"] for row in guards),
            "improved": sum(value is not None and value > 0 for value in savings),
            "mean_before_min": round(mean(before_scores), 2) if None not in before_scores else None,
            "mean_after_min": round(mean(before - saved for before, saved in zip(before_scores, savings)), 2)
            if None not in before_scores + savings else None,
        },
        "cost_p01": cost, "cases": cases,
    }
    output = json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
    if args.output:
        args.output.write_text(output, encoding="utf-8")
        print(json.dumps(report["summary"], ensure_ascii=False))
        for row in cases:
            if not row["passed"]:
                print(row["id"], {key: passed for key, passed in row["checks"].items() if not passed})
    else:
        print(output, end="")
    return 0 if all(row["passed"] for row in cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
