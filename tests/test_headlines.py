import datetime as dt
import io
import json
from types import SimpleNamespace

from htmw_trader import headlines as H
from htmw_trader.headlines import Headline, NewsDesk, keyword_company, keyword_market

NOW = dt.datetime.now(dt.timezone.utc)


def h(t, src="Reuters", hours=2):
    return Headline(t, src, NOW - dt.timedelta(hours=hours))


def test_ceo_scandal_is_company_specific():
    v = keyword_company("NVDA", ["Nvidia", "Jensen Huang"], [
        h("Jensen Huang affair report rattles Nvidia investors"),
        h("Chip stocks slide as Fed signals fewer rate cuts"),
    ])
    assert v.company_negative and v.severity == "major"
    assert "Jensen Huang" in v.key_headline


def test_macro_selloff_is_not_company_news():
    v = keyword_company("NVDA", ["Nvidia", "Jensen Huang"], [
        h("Nvidia falls as chip stocks sell off on tariff fears"),
        h("Wall Street drops after hot CPI print; Fed rate cut bets fade"),
        h("Treasury yields jump, tech stocks slide"),
    ])
    assert not v.company_negative and v.market_driven


def test_positive_catalyst():
    v = keyword_company("AMZN", ["Amazon"], [h("Amazon posts record Cyber Monday sales")])
    assert v.positive_catalyst and not v.company_negative


def test_market_risk_off_needs_real_shock():
    calm = keyword_market([h("Stocks slip as Fed minutes show caution"), h("Tariff worries weigh on Wall Street")])
    assert not calm.risk_off and calm.drivers
    shock = keyword_market([h("Markets crash as war breaks out", "A"), h("Circuit breaker halts trading after crash", "B"),
                            h("Stocks crash at the open", "C")])
    assert shock.risk_off


RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Nvidia CEO Jensen Huang faces affair allegations - Reuters</title><source>Reuters</source>
<pubDate>%s</pubDate><link>https://x/1</link></item>
<item><title>Old story - AP</title><source>AP</source><pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate></item>
</channel></rss>"""


def test_google_news_parsing_and_recency(monkeypatch):
    pub = NOW.strftime("%a, %d %b %Y %H:%M:%S GMT").encode()
    monkeypatch.setattr(H.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(RSS.replace(b"%s", pub)))
    heads = H.google_news("Nvidia")
    assert heads[0].title == "Nvidia CEO Jensen Huang faces affair allegations" and heads[0].source == "Reuters"
    desk = NewsDesk({"news": {"aliases": {"NVDA": ["Nvidia", "Jensen Huang"]}, "use_llm": False}},
                    fetch=lambda q, s=None: heads)
    v = desk.company("NVDA")
    assert v.company_negative and len(v.headlines) == 1     # the 2024 story is dropped as stale


class FakeClient:
    def __init__(self, payload, stop="end_turn"):
        self.payload, self.stop, self.calls = payload, stop, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason=self.stop,
                               content=[SimpleNamespace(type="text", text=json.dumps(self.payload))])


def make_claude(payload, stop="end_turn"):
    import anthropic
    c = H.ClaudeClassifier.__new__(H.ClaudeClassifier)
    c.anthropic, c.client, c.model, c.effort = anthropic, FakeClient(payload, stop), "claude-opus-5-5", "low"
    return c


def test_claude_verdict_and_request_shape():
    clf = make_claude({"company_specific_negative": True, "severity": "major", "positive_catalyst": False,
                       "market_driven": False, "reason": "CEO scandal", "key_headline": "Huang affair"})
    desk = NewsDesk({"news": {"aliases": {"NVDA": ["Nvidia"]}}}, fetch=lambda q, s=None: [h("Huang affair")],
                    classifier=clf)
    v = desk.company("NVDA", {"dip": -4.0})
    assert v.method == "claude" and v.severity == "major"
    kw = clf.client.calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["fallbacks"] == "default"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    # cached: same headlines -> no second API call
    desk.company("NVDA", {"dip": -4.0})
    assert len(clf.client.calls) == 1


def test_claude_refusal_falls_back_to_keywords():
    clf = make_claude({}, stop="refusal")
    desk = NewsDesk({"news": {"aliases": {"NVDA": ["Nvidia"]}}},
                    fetch=lambda q, s=None: [h("Nvidia hit by SEC probe")], classifier=clf)
    v = desk.company("NVDA")
    assert v.method == "keywords" and v.company_negative


def test_cache_persists(tmp_path):
    p = tmp_path / "c.json"
    d = NewsDesk({"news": {"use_llm": False}}, p, fetch=lambda q, s=None: [h("Stocks steady")])
    d.market()
    d.save()
    assert "market" in json.loads(p.read_text())


def test_clickbait_question_is_not_risk_off():
    v = keyword_market([h("Will the Fed Trigger Another Stock Market Crash?", "A"),
                        h("Could a crash be coming? Forecast for 2027", "B"),
                        h("Stocks fall as AI selloff deepens", "C")])
    assert not v.risk_off
    real = keyword_market([h("Stocks crash as war breaks out in Asia", "Reuters"),
                           h("Circuit breaker halts trading", "AP"),
                           h("Markets crash; Treasuries surge", "Bloomberg")])
    assert real.risk_off
