"""UTC time helpers. Canonical time unit everywhere is integer epoch microseconds."""
import calendar
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

_ISO = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$"
)


def now_us() -> int:
    return time.time_ns() // 1000


def iso_to_us(s):
    """Parse an RFC3339 timestamp to epoch microseconds. '' / None -> None."""
    if not s:
        return None
    m = _ISO.match(s.strip())
    if not m:
        raise ValueError(f"unparseable timestamp: {s!r}")
    y, mo, d, h, mi, se, frac, tz = m.groups()
    secs = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(se), 0, 0, 0))
    if tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        secs -= sign * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    micros = int((frac or "0").ljust(6, "0")[:6])
    return secs * 1_000_000 + micros


def us_to_iso(us):
    if us is None:
        return None
    secs, micros = divmod(int(us), 1_000_000)
    return datetime.fromtimestamp(secs, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{micros:06d}Z"


def http_date_to_us(s):
    """HTTP Date header (1-second resolution) -> epoch micros, or None."""
    if not s:
        return None
    try:
        return int(parsedate_to_datetime(s).timestamp()) * 1_000_000
    except (TypeError, ValueError):
        return None


def us_to_http_date(us):
    from email.utils import formatdate
    return formatdate(us // 1_000_000, usegmt=True)
