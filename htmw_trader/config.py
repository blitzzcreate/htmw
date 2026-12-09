from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"


def _date(v: Any) -> dt.date:
    return v if isinstance(v, dt.date) else dt.date.fromisoformat(str(v))


def load_config(path: str | Path | None = None) -> dict:
    path = Path(path) if path else CONFIG_DIR / "config.yaml"
    cfg = yaml.safe_load(path.read_text())
    base = path.parent
    events = yaml.safe_load((base / "events.yaml").read_text()) or {}
    flags = yaml.safe_load((base / "news_flags.yaml").read_text()) or {}
    cfg["events"] = {
        "holidays": [_date(d) for d in events.get("holidays") or []],
        "early_closes": [_date(d) for d in events.get("early_closes") or []],
        "macro": [{"date": _date(e["date"]), "name": e["name"], "time": str(e.get("time", "08:30"))}
                  for e in events.get("macro") or []],
    }
    cfg["events"]["catalysts"] = [
        {**c, "from": _date(c["from"]), "until": _date(c["until"])} for c in events.get("catalysts") or []]
    cfg["news_flags"] = [
        {**f, "from": _date(f.get("from", "1900-01-01")), "until": _date(f.get("until", "2999-12-31"))}
        for f in flags.get("flags") or []
    ]
    for c in cfg["contests"]:
        c["start"], c["end"] = _date(c["start"]), _date(c["end"])
    u = cfg["universe"]
    if u.get("symbols_file"):                  # e.g. the S&P 500 + Nasdaq-100 list, with each stock's sector ETF
        import csv
        listed = set(u["symbols"])
        named = {s for syms in (u.get("sectors") or {}).values() for s in syms}
        u.setdefault("sectors", {})
        with open(base / u["symbols_file"] if not Path(u["symbols_file"]).is_absolute() else u["symbols_file"]) as f:
            for r in csv.DictReader(f):
                sym = r["symbol"].strip()
                if sym and sym not in listed:
                    u["symbols"].append(sym)
                    listed.add(sym)
                if sym and sym not in named and r.get("sector_etf"):
                    u["sectors"].setdefault(r["sector_etf"], []).append(sym)
                    named.add(sym)
    sector_of = {}
    for etf, syms in (cfg["universe"].get("sectors") or {}).items():
        for s in syms:
            sector_of[s] = etf
    cfg["universe"]["sector_of"] = sector_of
    return cfg


def contest(cfg: dict, key: str) -> dict:
    for c in cfg["contests"]:
        if c["key"] == key:
            return c
    raise KeyError(f"unknown contest {key!r}")


def _merge(dst: dict, src: dict):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


def for_contest(cfg: dict, contest: dict) -> dict:
    """The config with a contest's `overrides` applied (e.g. bigger positions where commissions are high)."""
    ov = contest.get("overrides")
    if not ov:
        return cfg
    import copy
    out = copy.deepcopy(cfg)
    _merge(out, ov)
    return out


def scale_in_enabled(cfg: dict, contest: dict) -> bool:
    """Two-half buying: on unless the contest turns it off (e.g. where commissions are high)."""
    return bool(contest.get("scale_in", cfg["sizing"].get("scale_in", {}).get("enabled")))


def reference_symbols(cfg: dict) -> list[str]:
    u = cfg["universe"]
    refs = set(u.get("sectors", {}).keys()) | {u["market_symbol"]}
    return sorted(refs)


def parse_hhmm(s: str) -> dt.time:
    h, m = str(s).split(":")
    return dt.time(int(h), int(m))
