"""
Dip-Buying-Screener
===================

Sucht fundamental solide Aktien (vernünftiges KGV, hohe Marktkapitalisierung),
die kurzfristig stark gefallen sind – z.B. wegen Nachrichten oder einer
Überreaktion des Marktes – und sammelt die passenden Nachrichten dazu.

Ablauf:
  1. Kursdaten aller Ticker der Watchlist in einem Rutsch laden (schnell).
  2. Technischer Dip-Filter (Abstand zum jüngsten Hoch, RSI, Volumen).
  3. Nur für Dip-Kandidaten Fundamentaldaten laden (KGV, Marktkap., ...).
  4. Fundamental-Filter, Nachrichten laden, Score berechnen.

Kann auch ohne Webseite genutzt werden:
    python screener.py            # echte Daten
    python screener.py --demo     # Zufallsdaten (ohne Internet)
"""

from __future__ import annotations

import json
import math
import random
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote_plus

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
WATCHLIST_FILE = BASE_DIR / "watchlist.txt"


# --------------------------------------------------------------------------- #
# Konfiguration
# --------------------------------------------------------------------------- #
@dataclass
class ScreenerConfig:
    # Dip-Kriterien
    min_drop_pct: float = 8.0         # mind. x % unter dem Hoch der letzten 20 Handelstage
    max_rsi: float = 45.0             # RSI(14) höchstens (100 = egal)
    # Fundamental-Kriterien
    max_pe: float = 25.0              # KGV höchstens (trailing oder forward)
    min_market_cap_bn: float = 10.0   # Marktkapitalisierung mind. (Mrd. EUR)
    # Trend: nur "Substanzwerte mit kurzfristigem Einbruch", keine Dauerverlierer
    require_uptrend: bool = True      # vor dem Dip im Aufwärtstrend (siehe technicals())
    max_drop_52w_pct: float = 35.0    # höchstens x % unter dem 52-Wochen-Hoch (100 = egal)
    # Nachrichten
    news_per_stock: int = 8
    use_google_news: bool = True


# --------------------------------------------------------------------------- #
# Ergebnis-Struktur
# --------------------------------------------------------------------------- #
@dataclass
class NewsItem:
    title: str
    url: str
    source: str
    published: str | None          # ISO-Datum
    near_drop: bool = False        # erschien rund um den größten Kurssturz
    flag: str | None = None        # "warnung" | "temporär" | None


@dataclass
class StockResult:
    ticker: str
    name: str
    currency: str
    sector: str | None
    price: float
    chg_1d: float
    chg_5d: float
    chg_20d: float
    drop_from_20d_high: float
    drop_from_52w_high: float
    rsi: float
    volume_ratio: float
    uptrend: bool
    trend_reasons: list[str]
    perf_1y_pre_dip: float
    biggest_drop_pct: float
    biggest_drop_date: str
    pe: float | None
    forward_pe: float | None
    market_cap_eur_bn: float | None
    analyst_target: float | None
    analyst_upside: float | None
    recommendation: str | None
    roe: float | None
    profit_margin: float | None
    dividend_yield: float | None
    score: float
    score_parts: dict
    warnings: list[str]
    sparkline: list[float]
    sparkline_dates: list[str]
    news: list[NewsItem] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Hilfsfunktionen
# --------------------------------------------------------------------------- #
def _watchlist_lines(path: Path):
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            ticker, _, rest = line.partition(" ")
            yield ticker.upper(), [a.strip() for a in rest.split(",") if a.strip()]


def load_watchlist(path: Path = WATCHLIST_FILE) -> list[str]:
    tickers = [t for t, _ in _watchlist_lines(path)]
    return list(dict.fromkeys(tickers))  # Duplikate entfernen, Reihenfolge behalten


def load_aliases(path: Path = WATCHLIST_FILE) -> dict[str, list[str]]:
    """Zusätzliche Namen aus der Watchlist ("MUV2.DE  Munich Re, Münchener Rück")."""
    return {t: a for t, a in _watchlist_lines(path) if a} if path.exists() else {}


def rsi(close: pd.Series, period: int = 14) -> float:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, math.nan)
    val = 100 - 100 / (1 + rs.iloc[-1])
    return 100.0 if math.isnan(val) else float(val)


def _num(x) -> float | None:
    try:
        f = float(x)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def pct(a: float, b: float) -> float:
    return (a / b - 1) * 100 if b else 0.0


# Grobe Stichwort-Klassifizierung von Schlagzeilen.
# "warnung": deutet auf strukturelle Probleme hin -> eher KEINE Überreaktion.
# "temporär": typische Anlässe für (Über-)Reaktionen, die sich oft wieder erholen.
RED_FLAG_WORDS = [
    "fraud", "betrug", "investigation", "ermittlung", "probe", "sec charges",
    "subpoena", "accounting", "bilanz", "restatement", "insolvenz", "bankrupt",
    "chapter 11", "default", "delist", "short seller", "short-seller",
    "leerverkäufer", "razzia", "raid", "indictment", "anklage", "scandal",
    "skandal", "going concern", "dividend cut", "dividendenkürzung",
    "dividende gestrichen", "suspends dividend", "ceo resign", "ceo-rücktritt",
]
TEMPORARY_WORDS = [
    "earnings", "quartal", "quarter", "guidance", "prognose", "outlook",
    "ausblick", "downgrade", "abgestuft", "herabgestuft", "price target",
    "kursziel", "miss", "verfehlt", "tariff", "zoll", "zölle", "sell-off",
    "selloff", "ausverkauf", "rotation", "profit warning", "gewinnwarnung",
    "recall", "rückruf", "strike", "streik", "margin", "marge",
]


def classify_headline(title: str) -> str | None:
    t = title.lower()
    if any(w in t for w in RED_FLAG_WORDS):
        return "warnung"
    if any(w in t for w in TEMPORARY_WORDS):
        return "temporär"
    return None


# Nachrichten-Relevanz: nur Schlagzeilen, die wirklich ÜBER das Unternehmen sind.
LEGAL_SUFFIX = re.compile(
    r"\b(AG|Aktiengesellschaft|SE|Inc\.?|Incorporated|Corporation|Corp\.?|Company|plc|PLC|N\.V\.|S\.A\.|SA|"
    r"Holding[s]?|Group|Co\.?|KGaA|Ltd\.?|Limited|A/S|ASA|AB|S\.p\.A\.|& Co\.?|Class [A-C])\b|[,.&]", re.I)
# Erste Namensteile, die allein zu allgemein sind ("Deutsche" -> Telekom? Bank? Post?)
GENERIC_FIRST = {"deutsche", "general", "american", "bank", "united", "first", "international",
                 "national", "royal", "bayerische", "the", "new", "global", "banco", "credit",
                 "münchener", "muenchener", "dr", "porsche", "hannover", "target", "meta",
                 "air", "home", "eli", "procter", "thermo", "bristol"}
# Analysten-/Rating-Aktionen: "<Bank> hebt Ziel für SAP", "JPMorgan upgrades Apple" ...
RATING_ACTION = re.compile(
    r"\b(upgrades?|downgrades?|initiates?|reiterates?|resumes coverage|raises (its )?(price )?target|"
    r"cuts (its )?(price )?target|lifts (its )?(price )?target|lowers (its )?(price )?target|"
    r"(price )?target (on|for)|rating on|belässt|bestätigt|stuft|hebt (das )?(kurs)?ziel|"
    r"senkt (das )?(kurs)?ziel|(kurs)?ziel für|nimmt .{0,40} auf|startet .{0,30} mit|empfiehlt)\b", re.I)
# Zusätzlich für Banken/Broker: Markt- und Aktien-Einschätzungen ("Goldman says S&P …")
SPEAKER_ACTION = re.compile(
    r"\b(says?|sees?|predicts?|forecasts?|strategists?|analysts?|economists?|"
    r"top picks?|favou?rite|bullish|bearish|calls?|bets?|recommends?|likes?|"
    r"sagt|sieht|rät|prognostiziert|stratege[n]?|analyst(en)?|ökonom(en)?|"
    r"favoriten|diese \d+ aktien|kaufempfehlung)\b", re.I)


def name_aliases(ticker: str, name: str, extra: list[str] | None = None) -> list[str]:
    """Suchbegriffe, an denen man erkennt, dass eine Schlagzeile das Unternehmen meint."""
    clean = re.sub(r"\s+", " ", LEGAL_SUFFIX.sub(" ", name or "")).strip()
    aliases = {clean} if len(clean) >= 3 and clean.lower() not in GENERIC_FIRST else set()
    aliases.update(extra or [])
    words = clean.split()
    if words and len(words[0]) >= 3 and words[0].lower() not in GENERIC_FIRST:
        aliases.add(words[0])
    if len(words) >= 2:
        aliases.add(" ".join(words[:2]))
    base = ticker.split(".")[0].split("-")[0]
    if len(base) >= 3 and not base.isdigit():
        aliases.add(base)            # z.B. NVDA, JPM, SAP
    return sorted(aliases, key=len, reverse=True)


def news_relevance(title: str, aliases: list[str], financial: bool, ticker: str = "") -> str | None:
    """None = relevant, sonst Grund für das Aussortieren."""
    hit = None
    for a in aliases:
        # Tickerkürzel nur in Großschreibung (SAP, nicht "sap"), Namen beliebig
        flags = 0 if a == ticker.split(".")[0].split("-")[0] else re.I
        m = re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", title, flags)
        if m and (hit is None or m.start() < hit.start()):
            hit = m
    if not hit:
        return "Unternehmen nicht in der Schlagzeile"
    # Nur das direkt Folgende bis zum nächsten Doppelpunkt/Gedankenstrich betrachten:
    # "JPMorgan hebt Ziel für SAP" (Absender) vs. "Nvidia-Aktie: Goldman stuft ab" (Thema)
    after = re.split(r":| [-–—|] ", title[hit.end(): hit.end() + 60])[0]
    before = title[max(0, hit.start() - 25): hit.start()]
    # "<Firma> hebt Ziel für X" / "X: JPMorgan stuft ab" – die Firma ist hier nur der Absender
    if RATING_ACTION.search(after) or re.search(r"\b(by|laut|according to)\s*$", before, re.I):
        return "Analystenkommentar des Unternehmens über andere"
    if financial and SPEAKER_ACTION.search(after[:45]):
        return "Markteinschätzung der Bank, nicht über die Bank"
    return None


def relevant_news(items: list[NewsItem], ticker: str, name: str, sector: str | None,
                  extra_aliases: list[str] | None = None) -> list[NewsItem]:
    aliases = name_aliases(ticker, name, extra_aliases)
    financial = (sector or "").lower() in ("financial services", "financial", "financials")
    return [n for n in items if news_relevance(n.title, aliases, financial, ticker) is None]


# --------------------------------------------------------------------------- #
# Datenquelle: Yahoo Finance (yfinance) + Google News RSS
# --------------------------------------------------------------------------- #
class YahooProvider:
    def __init__(self):
        import yfinance as yf  # erst hier importieren, damit --demo ohne yfinance läuft
        self.yf = yf
        self._fx_cache: dict[str, float] = {}

    def history(self, tickers: list[str]) -> dict[str, pd.DataFrame]:
        data = self.yf.download(
            tickers, period="1y", interval="1d", group_by="ticker",
            auto_adjust=True, threads=True, progress=False,
        )
        out = {}
        for t in tickers:
            try:
                df = data[t] if isinstance(data.columns, pd.MultiIndex) else data
                df = df[["Close", "Volume"]].dropna()
                if len(df) >= 60:
                    out[t] = df
            except KeyError:
                pass
        return out

    def info(self, ticker: str) -> dict:
        try:
            return self.yf.Ticker(ticker).info or {}
        except Exception:
            return {}

    def fx_to_eur(self, currency: str) -> float | None:
        if not currency:
            return None
        factor = 1.0
        if currency in ("GBp", "GBX"):        # Londoner Kurse in Pence
            currency, factor = "GBP", 0.01
        if currency == "ILA":
            currency, factor = "ILS", 0.01
        if currency == "EUR":
            return factor
        if currency not in self._fx_cache:
            try:
                h = self.yf.Ticker(f"{currency}EUR=X").history(period="5d")
                self._fx_cache[currency] = float(h["Close"].iloc[-1])
            except Exception:
                return None
        return self._fx_cache[currency] * factor

    def news(self, ticker: str, name: str, limit: int, use_google: bool) -> list[NewsItem]:
        items: list[NewsItem] = []
        try:
            for raw in self.yf.Ticker(ticker).news or []:
                c = raw.get("content", raw)  # neues und altes yfinance-Format
                title = c.get("title")
                if not title:
                    continue
                url = ((c.get("canonicalUrl") or {}).get("url")
                       or (c.get("clickThroughUrl") or {}).get("url")
                       or c.get("link") or "")
                source = ((c.get("provider") or {}).get("displayName")
                          or c.get("publisher") or "Yahoo Finance")
                pub = c.get("pubDate") or c.get("displayTime")
                if not pub and c.get("providerPublishTime"):
                    pub = datetime.fromtimestamp(c["providerPublishTime"], tz=timezone.utc).isoformat()
                items.append(NewsItem(title=title, url=url, source=source, published=pub))
        except Exception:
            pass

        if use_google:
            items += google_news(name or ticker, limit)

        # Duplikate (gleicher Titel) raus, neueste zuerst
        seen, uniq = set(), []
        for it in items:
            key = re.sub(r"\W+", "", it.title.lower())[:60]
            if key not in seen:
                seen.add(key)
                uniq.append(it)
        uniq.sort(key=lambda i: i.published or "", reverse=True)
        return uniq[: limit * 2]


def google_news(query: str, limit: int) -> list[NewsItem]:
    import requests

    # Firmennamen etwas säubern ("SAP SE" -> "SAP"), damit die Suche besser trifft
    q = re.sub(r"\b(AG|Aktiengesellschaft|SE|Inc\.?|Corporation|Corp\.?|plc|N\.V\.|S\.A\.|Holding[s]?|Co\.?|KGaA|& Co)\b", "", query)
    q = re.sub(r"\s+", " ", q).strip(" ,.")
    url = (f"https://news.google.com/rss/search?q={quote_plus(f'"{q}" Aktie')}"
           f"+when:14d&hl=de&gl=DE&ceid=DE:de")
    try:
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        root = ET.fromstring(r.content)
    except Exception:
        return []
    out = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        src = item.findtext("source") or "Google News"
        if title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        pub = item.findtext("pubDate")
        try:
            pub = parsedate_to_datetime(pub).isoformat() if pub else None
        except Exception:
            pub = None
        out.append(NewsItem(title=title, url=item.findtext("link") or "", source=src, published=pub))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- #
# Demo-Datenquelle (Zufallsdaten, ohne Internet – zum Ausprobieren der Webseite)
# --------------------------------------------------------------------------- #
class DemoProvider:
    NAMES = {
        "SAP.DE": "SAP SE", "BAYN.DE": "Bayer AG", "ALV.DE": "Allianz SE",
        "ADS.DE": "adidas AG", "BMW.DE": "BMW AG", "SIE.DE": "Siemens AG",
        "AAPL": "Apple Inc.", "NKE": "Nike Inc.", "UNH": "UnitedHealth Group",
        "PFE": "Pfizer Inc.", "INTC": "Intel Corp.", "PYPL": "PayPal Holdings",
        "NOVO-B.CO": "Novo Nordisk A/S", "ASML.AS": "ASML Holding N.V.",
    }

    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)
        self._crash = {}

    def history(self, tickers):
        out = {}
        dates = pd.bdate_range(end=datetime.now().date(), periods=252)
        for t in tickers:
            r = self.rng
            p, closes, vols = r.uniform(30, 400), [], []
            drift = r.uniform(-0.0003, 0.0012)
            crash = r.random() < 0.35
            crash_day = len(dates) - r.randint(2, 9)
            for i in range(len(dates)):
                ret = r.gauss(drift, 0.014)
                v = r.uniform(0.8, 1.2)
                if crash and i == crash_day:
                    ret, v = -r.uniform(0.07, 0.2), r.uniform(3, 6)
                elif crash and i > crash_day:
                    ret, v = r.gauss(-0.006, 0.02), r.uniform(1.3, 2.5)
                p *= 1 + ret
                closes.append(p)
                vols.append(v * 1e6)
            self._crash[t] = dates[crash_day] if crash else None
            out[t] = pd.DataFrame({"Close": closes, "Volume": vols}, index=dates)
        return out

    def info(self, ticker):
        r = self.rng
        cur = "EUR" if ticker.endswith((".DE", ".AS", ".PA")) else ("DKK" if ticker.endswith(".CO") else "USD")
        return {
            "shortName": self.NAMES.get(ticker, ticker.split(".")[0] + " Demo AG"),
            "currency": cur, "sector": r.choice(["Technology", "Healthcare", "Consumer Cyclical", "Industrials", "Financial Services"]),
            "trailingPE": r.choice([r.uniform(6, 35), None, -5]), "forwardPE": r.uniform(7, 28),
            "marketCap": r.uniform(3e9, 400e9) * (7.45 if cur == "DKK" else 1),
            "targetMeanPrice": None, "recommendationKey": r.choice(["buy", "strong_buy", "hold", None]),
            "returnOnEquity": r.uniform(-0.05, 0.4), "profitMargins": r.uniform(-0.02, 0.3),
            "dividendYield": r.uniform(0, 4),
        }

    def fx_to_eur(self, currency):
        return {"EUR": 1.0, "USD": 0.92, "DKK": 0.134}.get(currency)

    def news(self, ticker, name, limit, use_google):
        crash = self._crash.get(ticker) or pd.Timestamp(datetime.now())
        templates = [
            "{n}: Aktie bricht nach Quartalszahlen ein – Prognose gesenkt",
            "Analyst stuft {n} ab, Kursziel deutlich reduziert",
            "{n} verfehlt Umsatzerwartungen, Marge unter Druck",
            "Zölle belasten: {n} senkt Ausblick",
            "{n}: Behörde leitet Ermittlung ein",
            "Kaufgelegenheit? Warum Experten bei {n} jetzt zugreifen",
            "{n} kündigt Aktienrückkaufprogramm an",
            "Branchen-Ausverkauf erfasst auch {n}",
        ]
        items = []
        for k, tpl in enumerate(self.rng.sample(templates, k=min(limit, 5))):
            d = min(crash + timedelta(days=self.rng.randint(-1, 4), hours=self.rng.randint(6, 18)),
                    pd.Timestamp(datetime.now()) - timedelta(hours=k + 1))
            items.append(NewsItem(title=tpl.format(n=name), url="https://example.com/news",
                                  source=self.rng.choice(["Handelsblatt", "Reuters", "finanzen.net", "Bloomberg"]),
                                  published=d.isoformat()))
        items.sort(key=lambda i: i.published, reverse=True)
        return items


# --------------------------------------------------------------------------- #
# Kernlogik
# --------------------------------------------------------------------------- #
def technicals(df: pd.DataFrame) -> dict:
    close, vol = df["Close"], df["Volume"]
    last = float(close.iloc[-1])
    high20 = float(close.iloc[-20:].max())
    high52 = float(close.max())
    sma200 = close.rolling(200, min_periods=120).mean()

    # Trend VOR dem Einbruch beurteilen – der Dip selbst soll das Bild nicht verfälschen.
    # Bezugspunkt ist das Hoch der letzten 20 Handelstage (= Kurs vor dem Rückgang).
    high20_day = close.iloc[-20:].idxmax()
    sma_at_high = _num(sma200.loc[high20_day])
    sma_now, sma_60 = _num(sma200.iloc[-1]), _num(sma200.iloc[-61]) if len(sma200) > 61 else None
    perf_1y_pre = pct(high20, float(close.iloc[0]))
    trend_reasons = []
    if sma_now is None or sma_60 is None or sma_now <= sma_60:
        trend_reasons.append("200-Tage-Linie fällt")
    if sma_at_high is None or high20 <= sma_at_high:
        trend_reasons.append("schon vor dem Dip unter der 200-Tage-Linie")
    if perf_1y_pre <= 0:
        trend_reasons.append(f"vor dem Dip {perf_1y_pre:.0f} % im Jahresvergleich")
    uptrend = not trend_reasons

    daily = close.pct_change() * 100
    last10 = daily.iloc[-10:]
    worst_day = last10.idxmin()

    avg_vol = float(vol.iloc[-60:-5].mean()) or 1.0
    vol_ratio = float(vol.iloc[-5:].max()) / avg_vol

    spark = close.iloc[-90:]
    return {
        "price": last,
        "chg_1d": pct(last, float(close.iloc[-2])),
        "chg_5d": pct(last, float(close.iloc[-6])),
        "chg_20d": pct(last, float(close.iloc[-21])),
        "drop_from_20d_high": pct(last, high20),
        "drop_from_52w_high": pct(last, high52),
        "rsi": rsi(close),
        "volume_ratio": vol_ratio,
        "uptrend": uptrend,
        "trend_reasons": trend_reasons,
        "perf_1y_pre_dip": perf_1y_pre,
        "biggest_drop_pct": float(last10.min()),
        "biggest_drop_date": worst_day.strftime("%Y-%m-%d"),
        "sparkline": [round(float(x), 2) for x in spark],
        "sparkline_dates": [d.strftime("%Y-%m-%d") for d in spark.index],
    }


def compute_score(t: dict, f: dict, cfg: ScreenerConfig, red_flags: int) -> tuple[float, dict]:
    """Score 0–100: Je höher, desto interessanter als Dip-Kandidat."""
    parts = {}
    drop = -t["drop_from_20d_high"]
    parts["Kursrückgang"] = min(drop / 25, 1) * 25
    parts["Überverkauft (RSI)"] = min(max(50 - t["rsi"], 0) / 25, 1) * 15
    parts["Volumen-Spike"] = min(max(t["volume_ratio"] - 1, 0) / 3, 1) * 5

    pe = f["pe"] if f["pe"] and f["pe"] > 0 else f["forward_pe"]
    parts["Bewertung (KGV)"] = max(0.0, 1 - (pe or cfg.max_pe) / (cfg.max_pe * 1.2)) * 20
    if f["forward_pe"] and f["pe"] and 0 < f["forward_pe"] < f["pe"]:
        parts["Gewinnwachstum erwartet"] = 5
    parts["Qualität (ROE/Marge)"] = (
        (min(max(f["roe"] or 0, 0) / 0.25, 1) * 5) + (min(max(f["profit_margin"] or 0, 0) / 0.2, 1) * 5)
    )
    if f["analyst_upside"] is not None:
        parts["Analysten-Kursziel"] = min(max(f["analyst_upside"], 0) / 40, 1) * 10
    if t["uptrend"]:
        parts["Langfr. Aufwärtstrend"] = 5
    if red_flags:
        parts["Warn-Nachrichten"] = -8 * min(red_flags, 2)

    parts = {k: round(v, 1) for k, v in parts.items()}
    return round(max(0.0, min(100.0, sum(parts.values()))), 1), parts


def run_scan(cfg: ScreenerConfig, demo: bool = False,
             progress: Callable[[str, float], None] | None = None,
             tickers: list[str] | None = None) -> dict:
    progress = progress or (lambda msg, p: print(f"[{p:5.1f}%] {msg}", file=sys.stderr))
    provider = DemoProvider() if demo else YahooProvider()
    tickers = tickers or load_watchlist()
    aliases = load_aliases()

    progress(f"Lade Kursdaten für {len(tickers)} Aktien …", 2)
    hist = provider.history(tickers)

    # 1) Technischer Dip-Filter
    dips = {}
    for t, df in hist.items():
        try:
            tech = technicals(df)
        except Exception:
            continue
        if -tech["drop_from_20d_high"] >= cfg.min_drop_pct and tech["rsi"] <= cfg.max_rsi:
            dips[t] = tech
    progress(f"{len(dips)} Aktien im Dip – prüfe Fundamentaldaten …", 30)

    # 2) Fundamentaldaten + Nachrichten (parallel)
    results: list[StockResult] = []
    rejected: list[dict] = []
    done = 0

    def evaluate(ticker: str):
        tech = dips[ticker]
        info = provider.info(ticker)
        name = info.get("shortName") or info.get("longName") or ticker
        currency = info.get("currency") or ""
        fx = provider.fx_to_eur(currency)
        mcap = _num(info.get("marketCap"))
        mcap_eur = mcap * fx / 1e9 if (mcap and fx) else None
        if currency in ("GBp", "GBX", "ILA") and mcap_eur:
            mcap_eur *= 100  # Marktkap. ist in GBP, nicht in Pence angegeben
        target = _num(info.get("targetMeanPrice"))
        f = {
            "pe": _num(info.get("trailingPE")),
            "forward_pe": _num(info.get("forwardPE")),
            "market_cap_eur_bn": mcap_eur,
            "analyst_target": target,
            "analyst_upside": pct(target, tech["price"]) if target else None,
            "roe": _num(info.get("returnOnEquity")),
            "profit_margin": _num(info.get("profitMargins")),
        }
        if demo and f["analyst_target"] is None:
            f["analyst_target"] = tech["price"] * random.Random(ticker).uniform(0.95, 1.45)
            f["analyst_upside"] = pct(f["analyst_target"], tech["price"])

        # Fundamental-Filter
        pe_used = f["pe"] if (f["pe"] and f["pe"] > 0) else f["forward_pe"]
        reasons = []
        if pe_used is None or pe_used <= 0:
            reasons.append("kein positives KGV")
        elif pe_used > cfg.max_pe:
            reasons.append(f"KGV {pe_used:.1f} > {cfg.max_pe:g}")
        if mcap_eur is None:
            reasons.append("Marktkap. unbekannt")
        elif mcap_eur < cfg.min_market_cap_bn:
            reasons.append(f"Marktkap. {mcap_eur:.1f} Mrd. < {cfg.min_market_cap_bn:g}")
        if cfg.require_uptrend and not tech["uptrend"]:
            reasons.append("kein Aufwärtstrend: " + ", ".join(tech["trend_reasons"]))
        if -tech["drop_from_52w_high"] > cfg.max_drop_52w_pct:
            reasons.append(f"{-tech['drop_from_52w_high']:.0f} % unter 52-W-Hoch (Downtrend)")
        if reasons:
            return None, {"ticker": ticker, "name": name,
                          "drop": round(tech["drop_from_20d_high"], 1), "reasons": reasons}

        # Nachrichten
        news_name = (aliases.get(ticker) or [None])[0] or info.get("longName") or name
        news = provider.news(ticker, news_name, cfg.news_per_stock * 3, cfg.use_google_news)
        news = relevant_news(news, ticker, info.get("longName") or name, info.get("sector"),
                             aliases.get(ticker))[: cfg.news_per_stock]
        drop_day = datetime.fromisoformat(tech["biggest_drop_date"]).date()
        warnings = []
        for n in news:
            n.flag = classify_headline(n.title)
            if n.published:
                try:
                    d = datetime.fromisoformat(n.published.replace("Z", "+00:00")).date()
                    n.near_drop = -2 <= (d - drop_day).days <= 2
                except ValueError:
                    pass
        red = sum(1 for n in news if n.flag == "warnung")
        if red:
            warnings.append(f"{red} Schlagzeile(n) mit Warnsignal (z.B. Ermittlungen, Betrug, Insolvenz)")
        if not tech["uptrend"]:
            warnings.append("Kein langfristiger Aufwärtstrend: " + ", ".join(tech["trend_reasons"]))
        if f["pe"] is not None and f["pe"] <= 0:
            warnings.append("Aktuell Verlust (negatives KGV) – nur Forward-KGV positiv")
        if tech["drop_from_52w_high"] < -40:
            warnings.append("Mehr als 40 % unter dem 52-Wochen-Hoch – evtl. fallendes Messer")

        score, parts = compute_score(tech, f, cfg, red)
        rec = info.get("recommendationKey")
        res = StockResult(
            ticker=ticker, name=name, currency=currency, sector=info.get("sector"),
            **{k: tech[k] for k in (
                "price", "chg_1d", "chg_5d", "chg_20d", "drop_from_20d_high", "drop_from_52w_high",
                "rsi", "volume_ratio", "uptrend", "trend_reasons", "perf_1y_pre_dip", "biggest_drop_pct", "biggest_drop_date",
                "sparkline", "sparkline_dates")},
            pe=f["pe"], forward_pe=f["forward_pe"], market_cap_eur_bn=mcap_eur,
            analyst_target=f["analyst_target"], analyst_upside=f["analyst_upside"],
            recommendation=rec.replace("_", " ") if rec and rec != "none" else None,
            roe=f["roe"], profit_margin=f["profit_margin"],
            dividend_yield=_num(info.get("dividendYield")),
            score=score, score_parts=parts, warnings=warnings, news=news,
        )
        return res, None

    with ThreadPoolExecutor(max_workers=6) as pool:
        for res, rej in pool.map(evaluate, list(dips)):
            done += 1
            progress(f"Analysiere Kandidaten ({done}/{len(dips)}) …", 30 + 68 * done / max(len(dips), 1))
            if res:
                results.append(res)
            elif rej:
                rejected.append(rej)

    results.sort(key=lambda r: r.score, reverse=True)
    progress("Fertig", 100)
    return {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "demo": demo,
        "config": asdict(cfg),
        "universe": len(tickers),
        "with_data": len(hist),
        "dips": len(dips),
        "results": [asdict(r) for r in results],
        "rejected": sorted(rejected, key=lambda r: r["drop"]),
    }


if __name__ == "__main__":
    demo = "--demo" in sys.argv
    data = run_scan(ScreenerConfig(), demo=demo)
    print(f"\n{len(data['results'])} Kandidaten (von {data['universe']} Aktien, {data['dips']} im Dip):\n")
    for r in data["results"]:
        pe = f"{r['pe']:.1f}" if r["pe"] else "–"
        print(f"{r['score']:5.1f}  {r['ticker']:<10} {r['name'][:28]:<28} "
              f"{r['drop_from_20d_high']:6.1f}%  KGV {pe:>5}  RSI {r['rsi']:4.0f}")
    if "--json" in sys.argv:
        print(json.dumps(data, indent=2, ensure_ascii=False))
