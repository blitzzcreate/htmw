"""Online news: fetch headlines and decide whether a stock is moving on its own news or on
external, market-wide factors (Fed, tariffs, an AI selloff, a CEO scandal...).

Sources (no API key needed): Google News RSS and Yahoo Finance headlines (via yfinance).
Classification: a keyword lexicon always runs; if ANTHROPIC_API_KEY is set and news.use_llm is true,
Claude reads the headlines and gives a structured verdict (keywords remain the fallback).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path

log = logging.getLogger(__name__)
UTC = dt.timezone.utc


@dataclass
class Headline:
    title: str
    source: str = ""
    published: dt.datetime | None = None
    link: str = ""

    def age_hours(self, now: dt.datetime) -> float | None:
        return None if self.published is None else (now - self.published).total_seconds() / 3600


@dataclass
class CompanyVerdict:
    symbol: str
    company_negative: bool = False
    severity: str = "none"          # none | minor | major
    positive_catalyst: bool = False
    market_driven: bool = False
    reason: str = ""
    key_headline: str = ""
    method: str = "keywords"
    headlines: list[str] = field(default_factory=list)


@dataclass
class MarketVerdict:
    risk_off: bool = False
    drivers: list[str] = field(default_factory=list)
    summary: str = ""
    method: str = "keywords"
    headlines: list[str] = field(default_factory=list)


# --- sources ----------------------------------------------------------------------------------------
def google_news(query: str, days: int = 2, limit: int = 20, timeout: float = 10) -> list[Headline]:
    q = urllib.parse.quote(f"{query} when:{days}d")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; htmw-trader)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        root = ET.fromstring(r.read())
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        src = (item.findtext("source") or "").strip()
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        pub = item.findtext("pubDate")
        try:
            when = parsedate_to_datetime(pub).astimezone(UTC) if pub else None
        except (TypeError, ValueError):
            when = None
        out.append(Headline(title, src, when, item.findtext("link") or ""))
        if len(out) >= limit:
            break
    return out


def yahoo_news(symbol: str, limit: int = 20) -> list[Headline]:
    import yfinance as yf
    out = []
    for n in (yf.Ticker(symbol).news or [])[:limit]:
        c = n.get("content", n)
        title = c.get("title") or ""
        src = (c.get("provider") or {}).get("displayName", "") if isinstance(c.get("provider"), dict) else c.get("publisher", "")
        when = None
        if c.get("pubDate"):
            try:
                when = dt.datetime.fromisoformat(c["pubDate"].replace("Z", "+00:00")).astimezone(UTC)
            except ValueError:
                pass
        elif c.get("providerPublishTime"):
            when = dt.datetime.fromtimestamp(c["providerPublishTime"], UTC)
        link = ((c.get("canonicalUrl") or {}).get("url") if isinstance(c.get("canonicalUrl"), dict) else c.get("link")) or ""
        if title:
            out.append(Headline(title, src, when, link))
    return out


# --- keyword lexicon --------------------------------------------------------------------------------
MAJOR_NEG = r"affair|scandal|misconduct|resign|steps down|ousted|fired|departure|arrest|indict|fraud|accounting|restat|" \
            r"probe|investigation|subpoena|\bsec\b|\bdoj\b|\bftc\b|antitrust|lawsuit|sued|class action|recall|" \
            r"breach|hack|outage|short seller|short report|bankrupt|delist|halted|export ban|banned|sanction|" \
            r"cuts guidance|lowers guidance|slashes forecast|warns|profit warning|guidance cut"
MINOR_NEG = r"downgrade|price target cut|misses|miss estimates|weak demand|disappoint|delay|layoff"
POSITIVE = r"upgrade|beats|tops estimates|raises guidance|record|partnership|contract|buyback|approval|wins|" \
           r"cyber monday|black friday|holiday sales|surge|rall(y|ies)|soars|jumps"
MACRO = r"\bfed\b|federal reserve|powell|rate (cut|hike)|interest rate|inflation|\bcpi\b|\bpce\b|jobs report|payrolls|" \
        r"tariff|trade war|recession|treasury yields|yields|shutdown|debt ceiling|geopolitic|oil prices|" \
        r"ai (stocks|selloff|bubble|trade)|chip stocks|tech (selloff|stocks)|sell-?off|market rout|wall street"
SHOCK = r"crash|circuit breaker|war\b|invasion|missile|attack|default|bank (run|failure|collapse)|pandemic|" \
        r"flash crash|emergency rate|black monday"


def _hits(rx: str, text: str) -> list[str]:
    return sorted({m.group(0) for m in re.finditer(rx, text, re.I)})


def keyword_company(symbol: str, aliases: list[str], heads: list[Headline]) -> CompanyVerdict:
    v = CompanyVerdict(symbol, headlines=[h.title for h in heads])
    names = [symbol] + aliases
    own = [h for h in heads if any(re.search(rf"\b{re.escape(a)}\b", h.title, re.I) for a in names)]
    major = [(h, _hits(MAJOR_NEG, h.title)) for h in own]
    major = [(h, k) for h, k in major if k]
    minor = [(h, _hits(MINOR_NEG, h.title)) for h in own]
    minor = [(h, k) for h, k in minor if k]
    macro = [h for h in heads if _hits(MACRO, h.title)]
    pos = [h for h in own if _hits(POSITIVE, h.title)]
    v.market_driven = len(macro) >= max(2, len(major))
    if major:
        v.company_negative, v.severity = True, "major"
        v.key_headline, v.reason = major[0][0].title, f"company-specific: {', '.join(major[0][1])}"
    elif len(minor) >= 2 and not v.market_driven:
        v.company_negative, v.severity = True, "minor"
        v.key_headline, v.reason = minor[0][0].title, f"negative coverage: {', '.join(minor[0][1])}"
    if pos and not v.company_negative:
        v.positive_catalyst, v.key_headline = True, pos[0].title
        v.reason = "positive catalyst in the news"
    if not v.reason:
        v.reason = "market/sector-driven headlines" if v.market_driven else "no notable company news"
    return v


def keyword_market(heads: list[Headline]) -> MarketVerdict:
    v = MarketVerdict(headlines=[h.title for h in heads])
    # speculative / clickbait headlines ("Will the Fed trigger a crash?", "forecast") are not news of a shock
    speculative = re.compile(r"\?|\b(forecast|could|might|may|will|fears?|risk of|prediction|warns? of)\b", re.I)
    shocks = [h for h in heads if _hits(SHOCK, h.title) and not speculative.search(h.title)]
    drivers: dict[str, int] = {}
    for h in heads:
        for k in _hits(MACRO, h.title):
            drivers[k.lower()] = drivers.get(k.lower(), 0) + 1
    v.drivers = [k for k, _ in sorted(drivers.items(), key=lambda kv: -kv[1])[:5]]
    v.risk_off = len(shocks) >= 3 and len({h.source for h in shocks}) >= 2
    v.summary = (f"risk-off: {shocks[0].title}" if v.risk_off else
                 f"top drivers: {', '.join(v.drivers)}" if v.drivers else "no dominant macro theme")
    return v


# --- Claude classifier (optional) -------------------------------------------------------------------
COMPANY_SCHEMA = {
    "type": "object",
    "properties": {
        "company_specific_negative": {"type": "boolean"},
        "severity": {"type": "string", "enum": ["none", "minor", "major"]},
        "positive_catalyst": {"type": "boolean"},
        "market_driven": {"type": "boolean"},
        "reason": {"type": "string"},
        "key_headline": {"type": "string"},
    },
    "required": ["company_specific_negative", "severity", "positive_catalyst", "market_driven", "reason",
                 "key_headline"],
    "additionalProperties": False,
}
MARKET_SCHEMA = {
    "type": "object",
    "properties": {
        "risk_off": {"type": "boolean"},
        "drivers": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["risk_off", "drivers", "summary"],
    "additionalProperties": False,
}

COMPANY_PROMPT = """You screen dip-buying candidates for a short-term (minutes to 5 trading days) stock strategy.
Decide from the headlines whether {symbol} ({aliases}) is down because of its OWN news, or because of
external, market-wide factors.

Price context: {symbol} is {dip:+.2f}% vs the last close; its sector ETF is {sector}; the S&P 500 ETF is {market}.

Rules:
- company_specific_negative = true when a headline is about this company specifically and is bad: executive
  scandal or departure (e.g. a CEO affair), fraud/accounting issues, regulatory probe, lawsuit, recall,
  breach/outage, guidance cut, big earnings miss, downgrade wave, export ban hitting this company.
- severity "major" for news that can keep pushing the stock down for days; "minor" for a single downgrade
  or a small miss; "none" otherwise.
- market_driven = true when the move is mostly explained by macro/sector headlines (Fed, inflation, tariffs,
  AI/chip selloff, rates) rather than this company.
- positive_catalyst = true for clearly good company news (upgrade, beat, big contract, seasonal sales event).
- Ignore stale headlines older than 3 days. If headlines are unrelated or empty, say so and use "none".
- reason: one short sentence. key_headline: the single most decisive headline, verbatim, or "".

Headlines (newest first):
{headlines}"""

MARKET_PROMPT = """Summarize what is driving the US stock market right now for a short-term trader.
risk_off = true only for a genuine shock where buying dips is dangerous today (war outbreak, crash,
emergency Fed action, bank failure). Ordinary down days are not risk-off. drivers: up to 5 short labels
(e.g. "Fed rate path", "AI capex worries", "tariffs"). summary: one sentence.

Headlines (newest first):
{headlines}"""


class ClaudeClassifier:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "low"):
        import anthropic
        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.model, self.effort = model, effort

    def _ask(self, prompt: str, schema: dict) -> dict | None:
        a = self.anthropic
        try:
            resp = self.client.beta.messages.create(
                model=self.model,
                max_tokens=8000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
                messages=[{"role": "user", "content": prompt}],
            )
        except a.RateLimitError:
            log.warning("Claude rate-limited; using keyword classifier")
            return None
        except a.APIStatusError as e:
            log.warning("Claude API error %s; using keyword classifier", e.status_code)
            return None
        except a.APIConnectionError:
            log.warning("Claude unreachable; using keyword classifier")
            return None
        if resp.stop_reason in ("refusal", "max_tokens"):
            log.warning("Claude stop_reason=%s; using keyword classifier", resp.stop_reason)
            return None
        text = next((b.text for b in resp.content if b.type == "text"), None)
        return json.loads(text) if text else None

    def company(self, symbol, aliases, heads, ctx) -> CompanyVerdict | None:
        lines = "\n".join(f"- [{h.source}] {h.title}" for h in heads[:25]) or "(none)"
        d = self._ask(COMPANY_PROMPT.format(symbol=symbol, aliases=", ".join(aliases) or symbol,
                                            dip=ctx.get("dip", 0.0), sector=_fmt(ctx.get("sector_dip")),
                                            market=_fmt(ctx.get("market_dip")), headlines=lines), COMPANY_SCHEMA)
        if d is None:
            return None
        return CompanyVerdict(symbol, d["company_specific_negative"], d["severity"], d["positive_catalyst"],
                              d["market_driven"], d["reason"], d["key_headline"], "claude",
                              [h.title for h in heads])

    def market(self, heads) -> MarketVerdict | None:
        lines = "\n".join(f"- [{h.source}] {h.title}" for h in heads[:40]) or "(none)"
        d = self._ask(MARKET_PROMPT.format(headlines=lines), MARKET_SCHEMA)
        if d is None:
            return None
        return MarketVerdict(d["risk_off"], d["drivers"], d["summary"], "claude", [h.title for h in heads])


def _fmt(x):
    return "n/a" if x is None else f"{x:+.2f}%"


# --- the news desk ------------------------------------------------------------------------------------
class NewsDesk:
    """Fetches and classifies news, caching verdicts on disk so repeated runs don't re-ask Claude
    about the same headlines."""

    def __init__(self, cfg: dict, cache_path: str | Path | None = None, fetch=None, classifier=None):
        self.ncfg = cfg.get("news", {})
        self.aliases = self.ncfg.get("aliases", {})
        self.now = dt.datetime.now(UTC)
        self.cache_path = Path(cache_path) if cache_path else None
        self.cache = {}
        if self.cache_path and self.cache_path.exists():
            try:
                self.cache = json.loads(self.cache_path.read_text())
            except ValueError:
                self.cache = {}
        self._fetch = fetch or self._default_fetch
        self.classifier = classifier
        if classifier is None and self.ncfg.get("use_llm", True) and os.environ.get("ANTHROPIC_API_KEY"):
            try:
                self.classifier = ClaudeClassifier(self.ncfg.get("llm_model", "claude-opus-5-5"),
                                                   self.ncfg.get("llm_effort", "low"))
            except Exception as e:  # noqa: BLE001
                log.warning("Claude classifier unavailable: %s", e)
        self._market: MarketVerdict | None = None

    @property
    def enabled(self) -> bool:
        return self.ncfg.get("enabled", True)

    def _default_fetch(self, query: str, symbol: str | None = None) -> list[Headline]:
        heads: list[Headline] = []
        try:
            heads += google_news(query, days=self.ncfg.get("lookback_days", 2))
        except Exception as e:  # noqa: BLE001
            log.warning("Google News failed for %r: %s", query, e)
        if symbol:
            try:
                heads += yahoo_news(symbol)
            except Exception as e:  # noqa: BLE001
                log.warning("Yahoo news failed for %s: %s", symbol, e)
        return heads

    def _recent(self, heads: list[Headline]) -> list[Headline]:
        max_h = self.ncfg.get("lookback_days", 2) * 24 + 12
        seen, out = set(), []
        for h in sorted(heads, key=lambda h: h.published or dt.datetime.min.replace(tzinfo=UTC), reverse=True):
            key = re.sub(r"\W+", " ", h.title.lower()).strip()
            age = h.age_hours(self.now)
            if key in seen or (age is not None and age > max_h):
                continue
            seen.add(key)
            out.append(h)
        return out

    def _cached(self, key: str, heads: list[Headline]):
        digest = hashlib.sha1("\n".join(h.title for h in heads).encode()).hexdigest()
        hit = self.cache.get(key)
        return digest, (hit["verdict"] if hit and hit.get("digest") == digest else None)

    def _store(self, key, digest, verdict):
        self.cache[key] = {"digest": digest, "at": self.now.isoformat(), "verdict": asdict(verdict)}

    def save(self):
        if self.cache_path:
            cutoff = (self.now - dt.timedelta(days=3)).isoformat()
            self.cache = {k: v for k, v in self.cache.items() if v.get("at", "") >= cutoff}
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self.cache, indent=1, default=str))

    def company(self, symbol: str, ctx: dict | None = None) -> CompanyVerdict:
        aliases = self.aliases.get(symbol, [])
        query = " OR ".join(f'"{a}"' for a in [*aliases, symbol]) + " stock"
        heads = self._recent(self._fetch(query, symbol))
        digest, hit = self._cached(f"co:{symbol}", heads)
        if hit:
            return CompanyVerdict(**hit)
        v = None
        if self.classifier and heads:
            v = self.classifier.company(symbol, aliases, heads, ctx or {})
        v = v or keyword_company(symbol, aliases, heads)
        self._store(f"co:{symbol}", digest, v)
        return v

    def market(self) -> MarketVerdict:
        if self._market:
            return self._market
        heads = []
        for q in self.ncfg.get("market_queries", ["stock market today"]):
            heads += self._fetch(q)
        heads = self._recent(heads)
        digest, hit = self._cached("market", heads)
        if hit:
            self._market = MarketVerdict(**hit)
            return self._market
        v = (self.classifier.market(heads) if self.classifier and heads else None) or keyword_market(heads)
        self._store("market", digest, v)
        self._market = v
        return v
