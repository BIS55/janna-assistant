"""Date boundary used by all task views."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def today_moscow():
    try:
        zone = ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(hours=3))
    return datetime.now(zone).date().isoformat()


