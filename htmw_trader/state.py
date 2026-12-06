"""Bot memory per contest (positions it opened, their plans, order count), stored as JSON."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path


class State:
    def __init__(self, path: Path, data: dict):
        self.path, self.data = path, data

    @classmethod
    def load(cls, state_dir: str | Path, key: str) -> "State":
        p = Path(state_dir) / f"{key}.json"
        data = json.loads(p.read_text()) if p.exists() else {}
        data.setdefault("positions", {})
        data.setdefault("orders_placed", 0)
        data.setdefault("history", [])
        return cls(p, data)

    @property
    def positions(self) -> dict:
        return self.data["positions"]

    def count_order(self, n: int = 1):
        self.data["orders_placed"] += n

    def close(self, sym: str, reason: str, exit_price: float | None, when: dt.datetime):
        p = self.positions.pop(sym, None)
        if p:
            p.update(closed=when.isoformat(), exit_reason=reason, exit_price=exit_price)
            self.data["history"].append(p)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, default=str))
