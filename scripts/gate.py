"""Exit early (cheaply) when there is nothing to do, so scheduled runs don't install anything.
Prints run=true|false for $GITHUB_OUTPUT. Holidays are checked later by the bot itself.

Regular hours only (default): 9:00-16:20 New York time on weekdays. The 16:05 run comes after the
close: it records the last fills of the day (stops and targets hit after the 15:45 run) for the 7 pm email.
If config.yaml has `htmw_night_fills: true`: the whole 23/5 week, Sunday 21:00 to Friday 20:05,
except the daily 20:05-21:00 break."""
import datetime as dt
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo


def night_enabled(path: Path = Path(__file__).resolve().parent.parent / "config" / "config.yaml") -> bool:
    try:
        return bool(re.search(r"^\s*htmw_night_fills:\s*true\b", path.read_text(), re.M | re.I))
    except OSError:
        return False


def in_window(now: dt.datetime, night: bool) -> bool:
    t, wd = now.time(), now.weekday()          # Mon=0 .. Sun=6
    if not night:
        return wd < 5 and dt.time(9, 0) <= t < dt.time(16, 20)
    if wd == 5:                                # Saturday
        return False
    if wd == 6:                                # Sunday: from the 9pm open
        return t >= dt.time(21, 0)
    if dt.time(20, 5) <= t < dt.time(21, 0):  # daily break
        return False
    return not (wd == 4 and t >= dt.time(20, 5))   # Friday ends at 8pm


if __name__ == "__main__":
    now = dt.datetime.now(ZoneInfo("America/New_York"))
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    print(f"run={'true' if manual or in_window(now, night_enabled()) else 'false'}")
