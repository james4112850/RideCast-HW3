from datetime import datetime
from zoneinfo import ZoneInfo


TAIPEI = ZoneInfo("Asia/Taipei")
DEMO_NOW = datetime(2026, 11, 22, 12, tzinfo=TAIPEI)
FORECAST_DAYS = 7
DEMO_QUERY = "我明天早上 8 點想從臺北車站騎機車到武嶺，幫我看看沿途天氣"
DEMO_COMPARE_QUERY = "明天從臺北車站到武嶺，比較 07:00 到 11:00 哪時出發較少遇雨"
USER_AGENT = "RideCast-HW3/1.0 (course project)"
