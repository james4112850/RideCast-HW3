import json
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

from .config import FORECAST_DAYS, TAIPEI, USER_AGENT
from .geo import DATA, Checkpoint, Coordinate, decode_shape, distance, sample_route


TEMPERATURE = "temperature_2m"
PROBABILITY = "precipitation_probability"
PRECIPITATION = "precipitation"
GUST = "wind_gusts_10m"
METRICS = (TEMPERATURE, PROBABILITY, PRECIPITATION, GUST)
TAIWAN_BOX = (118.0, 21.8, 122.2, 26.5)
COORDINATES = re.compile(r"\(?\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*\)?")
RETRYABLE = {408, 429, 500, 502, 503, 504}
ATTEMPT_LIMIT = 2


class ToolError(Exception):
    def __init__(self, code: str, message: str, attempts: int = 0):
        super().__init__(message)
        self.code = code
        self.attempts = attempts


@dataclass(frozen=True)
class Route:
    origin: str
    destination: str
    km: float
    seconds: float
    checkpoints: tuple[Checkpoint, ...]
    source: str


@dataclass(frozen=True)
class WeatherRow:
    checkpoint: Checkpoint
    eta: datetime
    hour_start: datetime
    hour_end: datetime
    temperature: float | None
    probability: float | None
    precipitation: float | None
    gust: float | None

    @property
    def incomplete(self) -> bool:
        return None in (self.temperature, self.probability, self.precipitation, self.gust)


@dataclass(frozen=True)
class Weather:
    rows: tuple[WeatherRow, ...]
    source: str
    retrieved: datetime


class HttpClient:
    def __init__(self):
        self.attempts: list[dict] = []

    def request(self, service: str, method: str, url: str, **kwargs):
        for attempt in range(1, ATTEMPT_LIMIT + 1):
            try:
                response = requests.request(method, url, timeout=(4, 12), headers={
                    "User-Agent": USER_AGENT, "X-Client-Id": "ridecast-hw3",
                    "Accept-Language": "zh-TW,zh;q=0.9",
                }, **kwargs)
            except requests.exceptions.SSLError:
                self.attempts.append({"服務": service, "嘗試": attempt, "結果": "TLS 驗證失敗"})
                raise ToolError("tls_failure", f"{service} 的安全連線驗證失敗。", attempt) from None
            except (requests.Timeout, requests.ConnectionError) as error:
                self.attempts.append({"服務": service, "嘗試": attempt, "結果": type(error).__name__})
                if attempt == ATTEMPT_LIMIT:
                    raise ToolError("network_failure", f"{service} 連線失敗或逾時，已嘗試 {attempt} 次。請檢查網路後再試。", attempt) from None
                time.sleep(0.5)
                continue
            except requests.RequestException:
                self.attempts.append({"服務": service, "嘗試": attempt, "結果": "請求失敗"})
                raise ToolError("request_failure", f"{service} 查詢失敗。請檢查服務設定。", attempt) from None
            code = response.status_code
            self.attempts.append({"服務": service, "嘗試": attempt, "結果": code})
            if response.ok:
                try:
                    return response.json()
                except ValueError:
                    raise ToolError("invalid_response", f"{service} 未回傳可讀取的資料。", attempt) from None
            if code in RETRYABLE and attempt < ATTEMPT_LIMIT:
                # Respect explicit rate limits without keeping an interactive request open indefinitely.
                retry_after = response.headers.get("Retry-After", "")
                if retry_after and (not retry_after.isdigit() or int(retry_after) > 2):
                    raise ToolError("retry_later", f"{service} 要求稍後重試（HTTP {code}）。", attempt)
                time.sleep(max(0.5, int(retry_after) if retry_after.isdigit() else 0))
                continue
            if service == "Valhalla" and code in (400, 404, 422):
                raise ToolError("no_route", "路線服務未找到適用的機車路線。請換用可行車的起終點。", attempt)
            raise ToolError("http_failure", f"{service} 查詢失敗（HTTP {code}，嘗試 {attempt} 次）。", attempt)


def check_coordinate(lat: float, lon: float) -> bool:
    west, south, east, north = TAIWAN_BOX
    return south <= lat <= north and west <= lon <= east


def final_forecast_hour(now: datetime) -> datetime:
    return now.replace(hour=23, minute=0, second=0, microsecond=0) + timedelta(days=FORECAST_DAYS - 1)


def forecast_targets(route: Route, depart: datetime, now: datetime) -> list[tuple[datetime, datetime, datetime]]:
    final_hour = final_forecast_hour(now)
    slots = []
    for point in route.checkpoints:
        eta = depart + timedelta(seconds=round(point.seconds))
        hour = eta.replace(minute=0, second=0, microsecond=0)
        slots.append((eta, hour, hour + timedelta(hours=1)))
    if slots[-1][2] > final_hour:
        raise ToolError("outside_forecast", f"全程有檢查點超出預報範圍。逐時區間最後結束於 {final_hour:%m/%d %H:%M}。請選較早的出發時間。")
    return slots


def read_metric(hourly: dict, key: str, index: int | None) -> float | None:
    values = hourly.get(key)
    if index is None or not isinstance(values, list) or index >= len(values):
        return None
    value = values[index]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if key != TEMPERATURE and value < 0 or key == PROBABILITY and value > 100:
        return None
    return value


class HourlySeries:
    def __init__(self, entry: dict):
        hourly = entry.get("hourly", {}) if isinstance(entry, dict) else {}
        self.hourly = hourly if isinstance(hourly, dict) else {}
        times = self.hourly.get("time", [])
        self.positions = {stamp: index for index, stamp in enumerate(times) if isinstance(stamp, str)} if isinstance(times, list) else {}

    def value(self, key: str, time: datetime) -> float | None:
        return read_metric(self.hourly, key, self.positions.get(time.strftime("%Y-%m-%dT%H:%M")))


@dataclass(frozen=True)
class Forecast:
    locations: tuple[HourlySeries, ...]
    source: str
    retrieved: datetime


def build_forecast(route: Route, payload: list[dict], source: str, retrieved: datetime) -> Forecast:
    if len(payload) != len(route.checkpoints):
        raise ToolError("invalid_response", "天氣服務回傳的地點數量不符。請稍後重新查詢。")
    return Forecast(tuple(HourlySeries(entry) for entry in payload), source, retrieved)


def build_weather(route: Route, slots: list, payload: list[dict], source: str, retrieved: datetime) -> Weather:
    forecast = build_forecast(route, payload, source, retrieved)
    rows = []
    for point, (eta, start, end), series in zip(route.checkpoints, slots, forecast.locations, strict=True):
        values = [series.value(key, start if key == TEMPERATURE else end) for key in METRICS]
        rows.append(WeatherRow(point, eta, start, end, *values))
    return Weather(tuple(rows), source, retrieved)


class LiveTools:
    mode = "即時查詢"

    def __init__(self, http: HttpClient):
        self.http = http
        self.geocoder = os.getenv("RIDECAST_PHOTON_URL", "https://photon.komoot.io").rstrip("/")
        self.router = os.getenv("RIDECAST_VALHALLA_URL", "https://valhalla1.openstreetmap.de").rstrip("/")
        self.forecast = os.getenv("RIDECAST_WEATHER_URL", "https://api.open-meteo.com/v1/forecast")

    def geocode(self, query: str) -> tuple[str, Coordinate]:
        coordinate = COORDINATES.fullmatch(query)
        if coordinate:
            lat, lon = (float(value) for value in coordinate.groups())
            if not check_coordinate(lat, lon):
                raise ToolError("invalid_location", "座標超出查詢區域。請輸入臺灣地點，座標順序為緯度、經度。")
            return f"{lat:.5f}, {lon:.5f}", (lat, lon)
        payload = self.http.request("Photon", "GET", f"{self.geocoder}/api/", params={
            "q": query, "limit": 5, "bbox": ",".join(map(str, TAIWAN_BOX)),
        })
        try:
            candidates = []
            for feature in payload["features"]:
                props = feature["properties"]
                lon, lat = feature["geometry"]["coordinates"]
                if props.get("countrycode") != "TW" or not check_coordinate(lat, lon):
                    continue
                name = props.get("name") or props.get("street") or query
                area = "".join(dict.fromkeys(filter(None, (props.get("county"), props.get("city"))))) or props.get("state") or ""
                label = f"{name}（{area}）" if area and area != name else name
                address = "".join(str(props.get(key, "")) for key in ("county", "city", "district", "street", "housenumber"))
                comparable = (address + name).replace("台", "臺")
                normalized = re.sub(r"[\s,，]", "", query).replace("台", "臺").removesuffix("號")
                parts = [part for part in re.split(r"[\s,，]+", query.replace("台", "臺")) if part]
                exact_name = normalized == name.replace("台", "臺")
                contains = normalized in comparable or all(part.removesuffix("號") in comparable for part in parts)
                if exact_name:
                    rank = 2 if props.get("osm_value") == "bus_stop" else 3
                else:
                    rank = 1 if contains else 0
                candidates.append((rank, label, (lat, lon)))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ToolError("invalid_response", "Photon 地點資料格式異常。請稍後再試或直接輸入座標。") from None
        best_rank = max((rank for rank, _, _ in candidates), default=0)
        precise = [candidate for candidate in candidates if candidate[0] and candidate[0] == best_rank]
        if not precise:
            hint = " 可確認的搜尋結果包括「" + "」、「".join(dict.fromkeys(item[1] for item in candidates[:3])) + "」。" if candidates else ""
            raise ToolError("unknown_location", f"查不到可確認的地點「{query}」。請加上縣市或改填緯度、經度。{hint}")
        _, name, point = precise[0]
        if any(distance(point, item[2]) > 0.7 for item in precise[1:]):
            hint = "、".join(dict.fromkeys(item[1] for item in precise[:3]))
            raise ToolError("ambiguous_location", f"「{query}」有多個結果（{hint}）。請補上縣市或輸入座標。")
        return name, point

    def get_route(self, origin: str, destination: str) -> Route:
        first, start = self.geocode(origin)
        last, end = self.geocode(destination)
        if distance(start, end) < 0.03:
            raise ToolError("same_location", "起點與終點距離過近。請確認兩個地點。")
        payload = self.http.request("Valhalla", "POST", f"{self.router}/route", json={
            "locations": [{"lat": lat, "lon": lon} for lat, lon in (start, end)],
            "costing": "motor_scooter", "units": "kilometers", "shape_format": "polyline6",
            "costing_options": {"motor_scooter": {"use_ferry": 0}},
        })
        try:
            trip = payload["trip"]
            summary = trip["summary"]
            if summary.get("has_ferry"):
                raise ToolError("no_route", "找到的路線包含渡輪。請改用可全程騎乘的起終點。")
            points = [point for leg in trip["legs"] for point in decode_shape(leg["shape"])]
            km, seconds = float(summary["length"]), float(summary["time"])
            checkpoints = sample_route(points, km, seconds)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ToolError("invalid_route", "路線服務缺少可用的道路、距離或行車時間。請調整起終點。") from None
        return Route(first, last, km, seconds, checkpoints, "Valhalla／OpenStreetMap（一般機車）")

    def request_forecast(self, route: Route, **dates) -> list[dict]:
        payload = self.http.request("Open-Meteo", "GET", self.forecast, params={
            "latitude": ",".join(f"{point.lat:.5f}" for point in route.checkpoints),
            "longitude": ",".join(f"{point.lon:.5f}" for point in route.checkpoints),
            "hourly": ",".join(METRICS), "timezone": "Asia/Taipei", **dates,
            "wind_speed_unit": "kmh", "precipitation_unit": "mm", "temperature_unit": "celsius",
        })
        if not isinstance(payload, list):
            raise ToolError("invalid_response", "Open-Meteo 未回傳多地點預報。請稍後再試。")
        return payload

    def get_weather(self, route: Route, depart: datetime, now: datetime) -> Weather:
        slots = forecast_targets(route, depart, now)
        payload = self.request_forecast(route, forecast_days=FORECAST_DAYS)
        return build_weather(route, slots, payload, "Open-Meteo 逐時預報", datetime.now(TAIPEI))

    def get_forecast(self, route: Route, now: datetime, start: datetime, end: datetime) -> Forecast:
        payload = self.request_forecast(route, start_date=start.date().isoformat(), end_date=end.date().isoformat())
        return build_forecast(route, payload, "Open-Meteo 逐時預報", datetime.now(TAIPEI))


class DemoTools:
    mode = "固定展示資料"

    def __init__(self):
        self.fixture = json.loads((DATA / "demo.json").read_text(encoding="utf-8"))

    def get_route(self, origin: str, destination: str) -> Route:
        route = self.fixture["route"]
        if (origin.replace("台", "臺"), destination) != (route["origin"], route["destination"]):
            raise ToolError("demo_route", "固定資料的路線是臺北車站到武嶺。可修正起終點，或切到即時查詢。")
        points = [tuple(point) for point in route["points"]]
        checkpoints = sample_route(points, route["km"], route["seconds"])
        return Route(route["origin"], route["destination"], route["km"], route["seconds"],
                     checkpoints, "合成路線／課堂展示")

    def get_weather(self, route: Route, depart: datetime, now: datetime) -> Weather:
        slots = forecast_targets(route, depart, now)
        payload = []
        for index, (_, start, end) in enumerate(slots):
            hourly = {"time": [start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")]}
            hourly.update({key: [value, value] for key, value in zip(METRICS, self.sample(index, end), strict=True)})
            payload.append({"hourly": hourly})
        return build_weather(route, slots, payload, "合成天氣／課堂展示", now)

    def sample(self, index: int, hour_end: datetime) -> list[float]:
        pattern = self.fixture["weather"][index % len(self.fixture["weather"])]
        return pattern["early" if 0 < hour_end.hour <= 12 else "late"]

    def get_forecast(self, route: Route, now: datetime, start: datetime, end: datetime) -> Forecast:
        first = start.replace(minute=0, second=0, microsecond=0)
        stamps = [first + timedelta(hours=hour) for hour in range((end - first) // timedelta(hours=1) + 1)]
        payload = []
        for index in range(len(route.checkpoints)):
            hourly = {"time": [stamp.strftime("%Y-%m-%dT%H:%M") for stamp in stamps]}
            for metric, values in zip(METRICS, zip(*(self.sample(index, stamp) for stamp in stamps)), strict=True):
                hourly[metric] = list(values)
            payload.append({"hourly": hourly})
        return build_forecast(route, payload, "合成天氣／課堂展示", now)
