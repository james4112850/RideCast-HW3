from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from math import fsum

from .tools import PRECIPITATION, PROBABILITY, Forecast, Route, ToolError, final_forecast_hour


MAX_CANDIDATES = 9


@dataclass(frozen=True)
class DepartureWindow:
    start: datetime
    end: datetime
    interval: int = 60

    def candidates(self) -> tuple[datetime, ...]:
        if self.end <= self.start:
            raise ValueError("時間窗的結束須晚於起始。跨日請寫明第二個日期，例如「明天 23:30 到後天 01:00」。")
        if not 15 <= self.interval <= 180:
            raise ValueError("候選間隔須為 15 到 180 分鐘。")
        step = timedelta(minutes=self.interval)
        steps, remainder = divmod(self.end - self.start, step)
        if steps + 1 + bool(remainder) > MAX_CANDIDATES:
            raise ValueError(f"每輪最多比較 {MAX_CANDIDATES} 個出發時間。請縮短時間窗或加大間隔。")
        departures = tuple(self.start + i * step for i in range(steps + 1))
        return departures + (self.end,) if remainder else departures


@dataclass(frozen=True)
class Candidate:
    departure: datetime
    arrival: datetime
    exposure_minutes: float | None = None
    peak_precipitation_mm: float | None = None
    missing_minutes: float = 0
    status: str = "ok"


@dataclass(frozen=True)
class Comparison:
    candidates: tuple[Candidate, ...]
    best_departures: tuple[datetime, ...]
    source: str
    retrieved: datetime | None


def score_departure(route: Route, departure: datetime, arrival: datetime, forecast: Forecast) -> Candidate:
    exposure, rainfall, missing = [], [], []
    for index, (left, right) in enumerate(pairwise(route.checkpoints)):
        cursor = departure + timedelta(seconds=round(left.seconds))
        segment_end = departure + timedelta(seconds=round(right.seconds))
        while cursor < segment_end:
            hour_end = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            boundary = min(hour_end, segment_end)
            minutes = (boundary - cursor).total_seconds() / 60
            station = forecast.locations[index]
            probability = station.value(PROBABILITY, hour_end)
            if probability is None:
                missing.append(minutes)
            else:
                exposure.append(minutes * probability / 100)
            rainfall.append(station.value(PRECIPITATION, hour_end))
            cursor = boundary
    peak = max(rainfall) if rainfall and None not in rainfall else None
    if missing:
        return Candidate(departure, arrival, peak_precipitation_mm=peak,
                         missing_minutes=round(fsum(missing), 2), status="missing_probability")
    return Candidate(departure, arrival, round(fsum(exposure), 2), peak)


def compare_departures(route: Route, window: DepartureWindow, now: datetime, tools) -> Comparison:
    departures = window.candidates()
    duration = timedelta(seconds=round(route.checkpoints[-1].seconds))
    if duration <= timedelta(0):
        raise ToolError("invalid_route", "路線缺少有效的行車時間，無法評估出發方案。")
    last_hour = final_forecast_hour(now)
    covered = [departure for departure in departures if departure + duration <= last_hour]
    forecast = None
    if covered:
        latest_arrival = covered[-1] + duration
        last_needed_hour = latest_arrival.replace(minute=0, second=0, microsecond=0)
        if last_needed_hour < latest_arrival:
            last_needed_hour += timedelta(hours=1)
        forecast = tools.get_forecast(route, now, covered[0], last_needed_hour)
    candidates = tuple(
        score_departure(route, departure, departure + duration, forecast)
        if departure in covered
        else Candidate(departure, departure + duration, status="outside_forecast")
        for departure in departures
    )
    best = ()
    if all(candidate.status == "ok" for candidate in candidates):
        minimum = min(candidate.exposure_minutes for candidate in candidates)
        best = tuple(candidate.departure for candidate in candidates if candidate.exposure_minutes == minimum)
    return Comparison(candidates, best, forecast.source if forecast else "", forecast.retrieved if forecast else None)
