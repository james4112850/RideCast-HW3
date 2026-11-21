import gzip
import json
import math
from bisect import bisect_left
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from shapely.geometry import Point, shape
from shapely.strtree import STRtree


DATA = Path(__file__).parent / "data"
Coordinate = tuple[float, float]


@dataclass(frozen=True)
class Checkpoint:
    lat: float
    lon: float
    km: float
    seconds: float
    district: str


def distance(a: Coordinate, b: Coordinate) -> float:
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    delta = math.radians(b[1] - a[1])
    hav = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1, hav)))


def decode_shape(encoded: str) -> list[Coordinate]:
    numbers = []
    value = shift = 0
    for char in encoded:
        code = ord(char) - 63
        if not 0 <= code <= 63 or shift > 30:
            raise ValueError("路線座標格式錯誤")
        value |= (code & 31) << shift
        if code & 32:
            shift += 5
        else:
            numbers.append(~(value >> 1) if value & 1 else value >> 1)
            value = shift = 0
    if not numbers or len(numbers) % 2 or shift:
        raise ValueError("路線座標不完整")
    points = []
    lat = lon = 0
    for dy, dx in zip(numbers[::2], numbers[1::2]):
        lat += dy
        lon += dx
        points.append((lat / 1_000_000, lon / 1_000_000))
    return points


@lru_cache(maxsize=1)
def boundaries() -> tuple[STRtree, list[str]]:
    with gzip.open(DATA / "districts.geojson.gz", "rt", encoding="utf-8") as source:
        features = json.load(source)["features"]
    return STRtree([shape(item["geometry"]) for item in features]), [item["name"] for item in features]


def district_name(lat: float, lon: float) -> str:
    tree, names = boundaries()
    matches = tree.query(Point(lon, lat), predicate="covered_by")
    return names[matches[0]] if len(matches) else ""


def sample_route(points: list[Coordinate], km: float, seconds: float) -> tuple[Checkpoint, ...]:
    """Keep both endpoints and space interior points along the road geometry."""
    if len(points) < 2 or not math.isfinite(km) or not math.isfinite(seconds) or min(km, seconds) <= 0:
        raise ValueError("路線距離或時間無效")
    cumulative = [0.0]
    for left, right in zip(points, points[1:]):
        cumulative.append(cumulative[-1] + distance(left, right))
    total = cumulative[-1]
    if total <= 0:
        raise ValueError("起點和終點重疊")
    segments = min(8, max(1, math.ceil(km / 30)))
    checkpoints = []
    for index in range(segments + 1):
        progress = index / segments
        target = total * progress
        if index == 0:
            lat, lon = points[0]
        elif index == segments:
            lat, lon = points[-1]
        else:
            right = bisect_left(cumulative, target)
            left = right - 1
            fraction = (target - cumulative[left]) / (cumulative[right] - cumulative[left])
            lat, lon = (a + (b - a) * fraction for a, b in zip(points[left], points[right]))
        name = district_name(lat, lon) or f"檢查點 {index + 1}（行政區未辨識）"
        checkpoints.append(Checkpoint(lat, lon, km * progress, seconds * progress, name))
    return tuple(checkpoints)
