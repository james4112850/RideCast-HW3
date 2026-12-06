import json
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

import requests

from .planning import DepartureWindow


NUMBER = r"[0-9零一二兩三四五六七八九十]{1,3}"
PERIOD = r"凌晨|早上|上午|中午|下午|傍晚|晚上"
DAY_TEXT = r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|(?:\d{4}年\s*)?\d{1,2}月\s*\d{1,2}[日號]|今天|今晚|明天|後天"
CLOCK_TEXT = rf"(?:(?:{PERIOD})\s*)?(?:\d{{1,2}}:\d{{2}}|{NUMBER}\s*[點時](?:半|\s*{NUMBER}\s*分)?)"
ISO = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
CALENDAR = re.compile(r"(?<!\d)(?:(\d{4})年\s*)?(\d{1,2})月\s*(\d{1,2})[日號]")
COLON_CLOCK = re.compile(rf"({PERIOD})?\s*(?<!\d)(\d{{1,2}}):(\d{{2}})(?!\d)")
WORD_CLOCK = re.compile(
    rf"({PERIOD})?\s*({NUMBER})\s*[點時](?:(半)|\s*({NUMBER})\s*分)?"
)
SHIFT = re.compile(rf"(延後|延遲|推遲|晚|提早|提前|早)\s*({NUMBER})\s*(?:個\s*)?(小時|分鐘|分)")
ROUTE = re.compile(
    r"(?:從|自)\s*(.+?)(?:\s*(?:騎機車|騎摩托車|騎車|出發))?\s*(?:到|前往|去)\s*(.*?)"
    rf"(?=\s*(?:[，。！？；;]|,(?!\s*\d)|\d{{4}}[-/]|今天|明天|後天|今晚|早上|上午|中午|下午|傍晚|晚上|凌晨|想看看|幫我|沿途|(?:請)?比較|何時出發|\d{{1,2}}:|{NUMBER}\s*[點時])|$)"
)
FIELDS = re.compile(r"(起點|終點|出發時間)\s*:\s*(.*?)(?=\s*(?:[，;；\n]|(?:起點|終點|出發時間)\s*:)|$)")
COMPARE = re.compile(r"比較.{0,24}(?:出發|時段|時間)|(?:何時|哪時|什麼時候)出發|幾點出發.{0,7}(?:最好|比較|較好|較不)|(?:哪個|哪段).{0,4}(?:時間|時段)")
DEPARTURE_RANGE = re.compile(
    rf"(?<![\d:])(?P<start>{CLOCK_TEXT})\s*(?:到|至|~|–|—|-)\s*"
    rf"(?:(?P<end_day>{DAY_TEXT})\s*)?(?P<end>{CLOCK_TEXT})(?![\d:])"
)
INTERVAL = re.compile(rf"(?:每(?:隔)?|間隔)\s*(?:({NUMBER})\s*(?:個\s*)?(小時|分鐘|分)|半(?:個\s*)?小時)")
UNSUPPORTED_DATE = re.compile(r"下週|下周|大後天|週[一二三四五六日天]|星期[一二三四五六日天]")
OTHER_MODE = re.compile(r"(?:我想|要|改|改成|打算|計畫|準備)?(?:開車|開汽車|搭火車|搭高鐵|搭公車|坐車|搭車|步行|走路|騎自行車|騎腳踏車)")


@dataclass(frozen=True)
class Trip:
    origin: str = ""
    destination: str = ""
    depart: datetime | None = None
    focus: str = "全部"
    date_hint: date | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.origin, self.destination


@dataclass(frozen=True)
class Intent:
    origin: str = ""
    destination: str = ""
    depart: datetime | None = None
    date_given: bool = False
    date_hint: date | None = None
    clock_given: bool = False
    offset_minutes: int | None = None
    focus: str = ""
    error: str = ""
    comparison: bool = False
    window: DepartureWindow | None = None


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def number(value: str) -> int:
    if value.isdecimal():
        return int(value)
    digits = dict(zip("零一二三四五六七八九", range(10))) | {"兩": 2}
    if "十" in value:
        tens, units = value.split("十", 1)
        return 10 * (digits[tens] if tens else 1) + (digits[units] if units else 0)
    return digits[value]


def calendar_day(text: str, now: datetime, previous: datetime | None) -> tuple[date, bool, str]:
    iso = ISO.search(text)
    calendar = CALENDAR.search(text)
    relative = re.search(r"今天|今晚|明天|後天", text)
    day = (previous or now).date()
    date_given = bool(iso or calendar or relative)
    if iso:
        day = datetime(*(int(part) for part in iso.groups())).date()
    elif calendar:
        year, month, date = calendar.groups()
        day = datetime(int(year or now.year), int(month), int(date)).date()
    elif relative:
        offset = {"今天": 0, "今晚": 0, "明天": 1, "後天": 2}[relative[0]]
        day = now.date() + timedelta(days=offset)
    return day, date_given, relative[0] if relative else ""


def timing(text: str, now: datetime, previous: datetime | None) -> dict:
    day, date_given, relative = calendar_day(text, now, previous)
    clock = COLON_CLOCK.search(text) or WORD_CLOCK.search(text)
    if not clock:
        return {
            "depart": datetime.combine(day, previous.timetz()) if date_given and previous else None,
            "date_given": date_given,
            "date_hint": day if date_given else None,
        }
    if clock.re == COLON_CLOCK:
        period, hour_str, minute_str = clock.groups()
        minute = int(minute_str)
    else:
        period, hour_str, half, minute_str = clock.groups()
        minute = 30 if half else number(minute_str) if minute_str else 0
    if relative == "今晚" and not period:
        period = "晚上"
    hour = number(hour_str)
    if period and hour > 12:
        raise ValueError("混用 12 與 24 小時制")
    if period in ("下午", "傍晚", "晚上", "中午") and 1 <= hour < 12:
        hour += 12
    if period in ("凌晨", "早上", "上午") and hour == 12:
        hour = 0
    departure = datetime.combine(day, now.timetz()).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return {"depart": departure, "clock_given": True, "date_given": date_given,
            "date_hint": day if date_given else None}


def comparison_timing(text: str, window: re.Match | None, now: datetime, previous: datetime | None) -> dict:
    outside_window = text[:window.start()] + " " + text[window.end():] if window else text
    if UNSUPPORTED_DATE.search(text):
        raise ValueError("請把日期寫成 YYYY-MM-DD 或使用今天、明天、後天。")
    day, date_given, relative = calendar_day(outside_window, now, previous)
    details = {"date_given": date_given, "date_hint": day if date_given else None}
    if not window:
        return details
    end_date = window["end_day"]
    if end_date and not date_given:
        raise ValueError("請寫明時間窗的起始日期，例如「明天 23:30 到後天 01:00」。")
    start_clock, end_clock = window["start"], window["end"]
    start_period = re.match(PERIOD, start_clock)
    end_period = re.match(PERIOD, end_clock)
    start_hour = (COLON_CLOCK.fullmatch(start_clock) or WORD_CLOCK.fullmatch(start_clock))[2]
    end_hour = (COLON_CLOCK.fullmatch(end_clock) or WORD_CLOCK.fullmatch(end_clock))[2]
    if relative == "今晚" and not start_period and 1 <= number(start_hour) <= 12:
        start_clock = "晚上" + start_clock
    if not end_period and not end_date and 1 <= number(end_hour) <= 12:
        shorthand = start_period[0] if start_period else "晚上" if relative == "今晚" else ""
        end_clock = shorthand + end_clock
    start = timing(start_clock, now, datetime.combine(day, now.timetz()))["depart"]
    last_day = calendar_day(end_date or "", now, start)[0]
    end = timing(end_clock, now, datetime.combine(last_day, now.timetz()))["depart"]
    every = INTERVAL.search(text)
    interval = 60
    if every:
        interval = number(every[1]) * (60 if every[2] == "小時" else 1) if every[1] else 30
    details["window"] = DepartureWindow(start, end, interval)
    return details


def parse(text: str, now: datetime, previous: datetime | None) -> Intent:
    text = normalized(text).replace("明早", "明天早上").replace("明晚", "明天晚上")
    if OTHER_MODE.search(text):
        return Intent(error="目前提供一般機車行程。請輸入要騎機車的起點、終點與出發時間。")
    window = DEPARTURE_RANGE.search(text)
    location_text = text
    if window:
        prefix = re.sub(rf"(?:從|自)\s*(?:(?:{DAY_TEXT})\s*)?$", "", text[:window.start()])
        location_text = prefix + "，" + text[window.end():]
    fields = {match[1]: match[2].strip() for match in FIELDS.finditer(location_text)}
    route = ROUTE.search(location_text)
    origin = fields.get("起點", route[1].strip() if route else "")
    destination = fields.get("終點", route[2].strip() if route else "")
    if window or COMPARE.search(text):
        try:
            details = comparison_timing(text, window, now, previous)
        except (ValueError, KeyError, OverflowError):
            return Intent(comparison=True, error="日期或時間窗無效。可輸入「明天 07:00 到 11:00」，跨日請寫明兩個日期。")
        return Intent(origin=origin, destination=destination, comparison=True, **details)
    shift = SHIFT.search(text)
    try:
        offset = None
        if shift:
            offset = number(shift[2]) * (60 if shift[3] == "小時" else 1)
            if shift[1] in ("提早", "提前", "早"):
                offset *= -1
        date_input = fields.get("出發時間", SHIFT.sub("", text))
        details = timing(date_input, now, previous)
        if UNSUPPORTED_DATE.search(date_input) and not details["date_given"]:
            return Intent(error="請把日期寫成 YYYY-MM-DD 或使用今天、明天、後天。")
        if re.search(r"半(?:個)?小時", text) and any(word in text for word in ("晚", "早", "延後", "提前")):
            offset = -30 if any(word in text for word in ("早", "提前")) else 30
        if offset is not None and (details.get("clock_given") or details["date_given"]):
            return Intent(error="請指定一個出發時間，或單獨告訴我要提前或延後多久。")
    except (ValueError, KeyError):
        return Intent(error="日期或時間無效。請用例如「明天 08:00」的格式。")
    wind = bool(re.search(r"風|gust|wind", text, re.I))
    rain = bool(re.search(r"雨|降水|rain", text, re.I))
    temp = bool(re.search(r"溫度|氣溫|冷|熱", text))
    focus = ""
    if any(word in text for word in ("全部", "所有天氣")) or sum((wind, rain, temp)) > 1:
        focus = "全部"
    elif wind:
        focus = "陣風"
    elif rain:
        focus = "降水"
    elif temp:
        focus = "氣溫"
    return Intent(origin=origin, destination=destination, offset_minutes=offset, focus=focus, **details)


def model_entities(text: str, intent: Intent, now: datetime, previous: datetime | None,
                   url: str, model: str) -> Intent:
    """Extract only literal spans. Dates still go through the same Python checks."""
    fields = ("origin", "destination", "time_text")
    schema = {
        "type": "object", "properties": {name: {"type": "string"} for name in fields},
        "required": list(fields), "additionalProperties": False,
    }
    response = requests.post(f"{url.rstrip('/')}/api/chat", timeout=(3, 90), json={
        "model": model,
        "stream": False,
        "format": schema,
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 180},
        "messages": [
            {"role": "system", "content": (
                "你是機車行程欄位擷取器。只輸出 JSON origin（起點）、destination（終點）、time_text（出發日期及時刻）。"
                "每個值必須是使用者原文中的連續片段。省略的欄位填空字串。不要猜測、翻譯或改寫。"
                "地點只取名稱，時間可取「明天早上八點」等原文，保持繁體中文。"
            )},
            {"role": "user", "content": text},
        ],
    })
    response.raise_for_status()
    output = json.loads(response.json()["message"]["content"])
    if not isinstance(output, dict):
        raise ValueError("模型未回傳 JSON 物件")
    literal = {}
    for field in fields:
        value = output.get(field, "")
        if isinstance(value, str) and value.strip() and len(value.strip()) <= 100 and value.strip() in text:
            literal[field] = value.strip()
    details = {}
    if not intent.comparison and not intent.depart and "time_text" in literal and intent.offset_minutes is None:
        details = timing(literal["time_text"], now, previous)
    return replace(intent, origin=intent.origin or literal.get("origin", ""),
                   destination=intent.destination or literal.get("destination", ""), **details)
