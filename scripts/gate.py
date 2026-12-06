"""Exit early (cheaply) outside market hours so scheduled runs don't install anything.
Prints run=true|false for $GITHUB_OUTPUT. Holidays are checked later by the bot itself."""
import datetime as dt
import os
from zoneinfo import ZoneInfo

now = dt.datetime.now(ZoneInfo("America/New_York"))
manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
in_window = now.weekday() < 5 and dt.time(9, 0) <= now.time() < dt.time(16, 5)
print(f"run={'true' if manual or in_window else 'false'}")
