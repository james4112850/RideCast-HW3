import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from ridecast.agent import RideCast
from ridecast.cli import serialize
from ridecast.config import DEMO_COMPARE_QUERY, DEMO_NOW, DEMO_QUERY
from ridecast.tools import DemoTools, LiveTools


def calls(turn):
    return [event["內容"] for event in turn["trace"] if event["階段"] == "Tool Call"]


class PlanningTests(unittest.TestCase):
    def test_compare_reuses_route_without_overwriting_active_departure(self):
        planner = RideCast()
        first = planner.respond(DEMO_QUERY)
        comparison = planner.respond("07:00 到 11:00 何時出發？", first["memory"])
        self.assertEqual(calls(comparison), ["compare_departures"])
        self.assertIs(comparison["memory"].route, first["memory"].route)
        self.assertEqual(comparison["memory"].draft.depart, first["memory"].draft.depart)
        self.assertEqual(len(serialize(comparison)["comparison"]["candidates"]), 5)
        shifted = planner.respond("晚兩個小時出發呢", comparison["memory"])
        self.assertEqual(calls(shifted), ["get_weather"])
        self.assertEqual(shifted["memory"].draft.depart, first["memory"].draft.depart + timedelta(hours=2))

    def test_saves_date_when_asking_for_time_window(self):
        planner = RideCast()
        first = planner.respond("後天從臺北車站到武嶺，何時出發較少遇雨？")
        self.assertEqual(first["error_code"], "missing_fields")
        self.assertEqual(calls(first), [])
        second = planner.respond("07:00 到 08:00", first["memory"])
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["comparison"].candidates[0].departure.strftime("%m/%d %H:%M"), "11/24 07:00")

    def test_honors_afternoon_shorthand_and_explicit_end(self):
        planner = RideCast()
        report = planner.respond("從臺北車站到武嶺，明天下午一點到三點，每 45 分鐘比較出發時間。")
        self.assertEqual(report["status"], "ok")
        self.assertEqual([row.departure.strftime("%H:%M") for row in report["comparison"].candidates],
                         ["13:00", "13:45", "14:30", "15:00"])

    def test_invalid_window_stops_before_any_tool(self):
        planner = RideCast()
        for query in (
            "明天從臺北車站到武嶺，11:00 到 10:00 比較出發時間。",
            "明天從臺北車站到武嶺，07:00 到 11:00 每 15 分鐘比較出發時間。",
            "明天從臺北車站到武嶺，07:00 到 11:00 每 5 分鐘比較出發時間。",
        ):
            with self.subTest(query=query):
                turn = planner.respond(query)
                self.assertEqual(turn["error_code"], "invalid_window")
                self.assertEqual(calls(turn), [])

    def test_all_late_candidates_skip_weather_service(self):
        tools = DemoTools()
        planner = RideCast(tools=tools)
        with patch.object(tools, "get_forecast", wraps=tools.get_forecast) as forecast:
            turn = planner.respond("2026-11-28 從臺北車站到武嶺，16:00 到 18:00 何時出發？")
        forecast.assert_not_called()
        self.assertEqual(turn["error_code"], "outside_forecast")
        self.assertFalse(turn["comparison"].best_departures)
        self.assertEqual({row.status for row in turn["comparison"].candidates}, {"outside_forecast"})

    def test_missing_rain_amount_does_not_change_probability_score(self):
        class DemoWithoutRainAmount(DemoTools):
            def sample(self, index, hour_end):
                temperature, probability, _, wind = super().sample(index, hour_end)
                return [temperature, probability, None, wind]

        actual = RideCast(tools=DemoWithoutRainAmount()).respond(DEMO_COMPARE_QUERY)["comparison"]
        complete = RideCast().respond(DEMO_COMPARE_QUERY)["comparison"]
        self.assertEqual(actual.best_departures, complete.best_departures)
        self.assertEqual([row.exposure_minutes for row in actual.candidates],
                         [row.exposure_minutes for row in complete.candidates])
        self.assertTrue(all(row.peak_precipitation_mm is None for row in actual.candidates))

    def test_live_comparison_requests_one_batch_across_midnight(self):
        route = DemoTools().get_route("臺北車站", "武嶺")
        http = Mock()
        http.request.return_value = [{"hourly": {}} for _ in route.checkpoints]
        live = LiveTools(http)
        with patch.object(live, "get_route", return_value=route):
            turn = RideCast(mode="live", tools=live).respond(
                "明天從臺北車站到武嶺，14:45 到 15:15 比較出發時間。", now=DEMO_NOW
            )
        self.assertEqual(calls(turn), ["get_route", "compare_departures"])
        http.request.assert_called_once()
        params = http.request.call_args.kwargs["params"]
        self.assertEqual((params["start_date"], params["end_date"]), ("2026-11-23", "2026-11-24"))
        self.assertEqual(len(params["latitude"].split(",")), 9)
        self.assertEqual(turn["error_code"], "comparison_incomplete")
        self.assertTrue(all(row.exposure_minutes is None for row in turn["comparison"].candidates))


if __name__ == "__main__":
    unittest.main()
