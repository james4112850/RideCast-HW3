import json
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock, patch

import requests

from ridecast.agent import RideCast
from ridecast.config import DEMO_NOW, DEMO_QUERY
from ridecast.geo import sample_route
from ridecast.tools import DemoTools, HttpClient, LiveTools, ToolError, build_weather, forecast_targets


def calls(turn):
    return [event["內容"] for event in turn["trace"] if event["階段"] == "Tool Call"]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.agent = RideCast()

    def test_01_happy_path_and_real_sampling(self):
        turn = self.agent.respond(DEMO_QUERY)
        self.assertEqual(turn["status"], "ok")
        self.assertEqual(calls(turn), ["get_route", "get_weather"])
        self.assertEqual(turn["report"].source, "合成天氣／課堂展示")
        points = turn["memory"].route.checkpoints
        self.assertEqual(len(points), 9)
        self.assertEqual(points[0].district, "臺北市中正區")
        self.assertEqual(points[-1].district, "南投縣仁愛鄉")
        self.assertAlmostEqual(points[1].km, 36.6)
        self.assertEqual(turn["report"].rows[-1].eta.strftime("%m/%d %H:%M"), "11/23 16:30")
        self.assertIn("71%", turn["answer"])
        self.assertEqual(turn["trace"][-1]["階段"], "Final")

    def test_02_ask_for_time_preserves_date_and_endpoints(self):
        first = self.agent.respond("明天從臺北車站到武嶺")
        self.assertEqual(first["status"], "clarify")
        self.assertIn("出發時間", first["answer"])
        self.assertEqual(calls(first), [])
        second = self.agent.respond("早上八點", first["memory"])
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["memory"].draft.depart.strftime("%m/%d %H:%M"), "11/23 08:00")

    def test_03_missing_destination_is_filled_next_turn(self):
        first = self.agent.respond("起點：臺北車站；出發時間：明早 08:00")
        self.assertIn("終點", first["answer"])
        self.assertFalse(calls(first))
        second = self.agent.respond("終點：武嶺", first["memory"])
        self.assertEqual(second["status"], "ok")

    def test_04_shift_and_focus_reuse(self):
        first = self.agent.respond(DEMO_QUERY)
        second = self.agent.respond("晚兩個小時出發呢", first["memory"])
        self.assertEqual(second["status"], "ok")
        self.assertIs(first["memory"].route, second["memory"].route)
        self.assertEqual(calls(second), ["get_weather"])
        before = first["report"].rows[0].eta
        self.assertEqual(second["report"].rows[0].eta, before + timedelta(hours=2))
        focus = self.agent.respond("沿途陣風呢", second["memory"])
        self.assertEqual(calls(focus), [])
        self.assertIn("最高陣風", focus["answer"])
        self.assertNotIn("降水機率", focus["answer"])

    def test_05_cross_midnight_uses_next_hour(self):
        trip = self.agent.respond("明天 23:30 從臺北車站到武嶺")
        self.assertEqual(trip["status"], "ok")
        rows = trip["report"].rows
        self.assertEqual(rows[0].hour_end.strftime("%m/%d %H:%M"), "11/24 00:00")
        self.assertEqual(rows[-1].eta.strftime("%m/%d %H:%M"), "11/24 08:00")
        self.assertEqual(rows[-1].hour_end.strftime("%m/%d %H:%M"), "11/24 09:00")

    def test_06_outside_forecast_rejected_before_tools(self):
        turn = self.agent.respond("2026-12-02 08:00 從臺北車站到武嶺")
        self.assertEqual(turn["error_code"], "outside_forecast")
        self.assertEqual(calls(turn), [])

    def test_07_route_covered_but_last_hour_outside_forecast(self):
        turn = self.agent.respond("2026-11-28 15:00 從臺北車站到武嶺")
        self.assertEqual(turn["error_code"], "outside_forecast")
        self.assertIn("11/28 23:00", turn["answer"])
        self.assertIsNone(turn.get("report"))

    def test_08_invalid_demo_route_stops_after_route(self):
        turn = self.agent.respond("明天 08:00 從臺北車站到阿里山")
        self.assertEqual(turn["error_code"], "demo_route")
        self.assertEqual(calls(turn), ["get_route"])
        self.assertIsNone(turn.get("report"))

    def test_09_partial_weather_preserves_missing_values(self):
        class PartialDemo(DemoTools):
            def get_weather(self, route, depart, now):
                complete = super().get_weather(route, depart, now)
                return replace(complete, rows=(replace(complete.rows[0], gust=None), *complete.rows[1:]))

        turn = RideCast(tools=PartialDemo()).respond(DEMO_QUERY)
        self.assertEqual(turn["status"], "partial")
        self.assertIsNone(turn["report"].rows[0].gust)
        self.assertNotIn("最高陣風", turn["answer"])

    def test_10_next_hour_precipitation_and_start_hour_temperature(self):
        route = DemoTools().get_route("臺北車站", "武嶺")
        depart = DEMO_NOW + timedelta(days=1)
        slots = forecast_targets(route, depart, DEMO_NOW)
        payload = [{"hourly": {"time": [start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")],
                               "temperature_2m": [21, 19], "precipitation_probability": [100, 0],
                               "precipitation": [5, 0], "wind_gusts_10m": [70, 14]}}
                   for _, start, end in slots]
        row = build_weather(route, slots, payload, "test", DEMO_NOW).rows[0]
        self.assertEqual((row.temperature, row.probability, row.precipitation, row.gust), (21, 0, 0, 14))

    def test_11_new_trip_does_not_inherit_departure(self):
        first = self.agent.respond(DEMO_QUERY)
        new_trip = self.agent.respond("從桃園車站到大溪老街", first["memory"])
        self.assertEqual(new_trip["status"], "clarify")
        self.assertIsNone(new_trip["memory"].draft.depart)
        self.assertFalse(calls(new_trip))

    def test_12_model_output_only_uses_grounded_spans(self):
        model = Mock()
        model.json.return_value = {"message": {"content": json.dumps({
            "origin": "臺北車站", "destination": "阿里山", "time_text": "明天 08:00",
        }, ensure_ascii=False)}}
        with patch("ridecast.intent.requests.post", return_value=model):
            turn = RideCast(ollama_url="http://localhost:11434").respond("臺北車站出發，目的地是武嶺。明天 08:00")
        self.assertEqual(turn["status"], "clarify")
        self.assertEqual(turn["memory"].draft.origin, "臺北車站")
        self.assertEqual(turn["memory"].draft.destination, "")

    def test_13_short_route_still_samples_both_endpoints(self):
        geometry = [(25.04772, 121.51712), (25.066, 121.523)]
        points = sample_route(geometry, 4.2, 600)
        self.assertEqual(len(points), 2)
        self.assertEqual(points[0].seconds, 0)
        self.assertEqual(points[-1].seconds, 600)


class RetryTests(unittest.TestCase):
    def test_14_timeout_attempt_limit(self):
        client = HttpClient()
        with patch("ridecast.tools.time.sleep"), patch("ridecast.tools.requests.request", side_effect=requests.Timeout) as send:
            with self.assertRaises(ToolError) as caught:
                client.request("Open-Meteo", "GET", "https://example.test")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(caught.exception.code, "network_failure")
        self.assertEqual([row["結果"] for row in client.attempts], ["Timeout", "Timeout"])

    def test_15_retryable_limit_recovers_on_second_attempt(self):
        client = HttpClient()
        throttled = Mock(ok=False, status_code=429, headers={"Retry-After": "1"})
        success = Mock(ok=True, status_code=200)
        success.json.return_value = {"ok": True}
        with patch("ridecast.tools.time.sleep") as sleep, patch(
            "ridecast.tools.requests.request", side_effect=[throttled, success],
        ) as send:
            payload = client.request("Open-Meteo", "GET", "https://example.test")
        self.assertEqual(send.call_count, 2)
        sleep.assert_called_once_with(1)
        self.assertEqual(payload, {"ok": True})

    def test_16_bad_request_is_not_retried(self):
        client = HttpClient()
        response = Mock(ok=False, status_code=400)
        with patch("ridecast.tools.requests.request", return_value=response) as send:
            with self.assertRaises(ToolError) as caught:
                client.request("Valhalla", "POST", "https://example.test")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(caught.exception.code, "no_route")


class GeocoderTests(unittest.TestCase):
    @staticmethod
    def point(name, county, category, lon, lat):
        return {"properties": {"name": name, "county": county, "osm_value": category, "countrycode": "TW"},
                "geometry": {"coordinates": [lon, lat]}}

    def test_17_exact_landmark_beats_partial_match_and_bus_stop(self):
        http = Mock()
        http.request.return_value = {"features": [
            self.point("武嶺街", "高雄市", "residential", 120.33, 22.62),
            self.point("武嶺", "臺南市", "bus_stop", 120.42, 23.30),
            self.point("武嶺", "南投縣", "saddle", 121.27614, 24.13711),
        ]}
        name, coords = LiveTools(http).geocode("武嶺")
        self.assertEqual(name, "武嶺（南投縣）")
        self.assertEqual(coords, (24.13711, 121.27614))

    def test_18_two_distinct_exact_results_require_confirmation(self):
        http = Mock()
        http.request.return_value = {"features": [
            self.point("同名公園", "新北市", "park", 121.51, 25.0),
            self.point("同名公園", "臺中市", "park", 120.69, 24.15),
        ]}
        with self.assertRaises(ToolError) as caught:
            LiveTools(http).geocode("同名公園")
        self.assertEqual(caught.exception.code, "ambiguous_location")


if __name__ == "__main__":
    unittest.main()
