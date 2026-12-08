# 📉 Dip-Screener

Findet **fundamental gute Aktien** (niedriges KGV, große Marktkapitalisierung), die
**kurzfristig stark gefallen** sind – z.B. wegen Nachrichten oder einer Überreaktion
des Marktes – und zeigt sie auf einer Webseite **inklusive der passenden Nachrichten**.

![Screenshot (Demo-Daten)](screenshot_demo.png)

## Installation & Start

```bash
git clone https://github.com/Codeschnipsler/dip-screener.git
cd dip-screener
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python app.py                      # echte Daten
# oder: python app.py --demo       # Zufallsdaten zum Ausprobieren, ohne Internet
```

Dann im Browser **http://127.0.0.1:5000** öffnen und auf **„Jetzt scannen“** klicken
(dauert je nach Watchlist 1–3 Minuten). Das Ergebnis wird in `results.json` gespeichert
und beim nächsten Öffnen sofort angezeigt.

Ohne Webseite, nur im Terminal: `python screener.py` (mit `--json` für die Rohdaten).

## Automatisch über GitHub Actions + GitHub Pages

Der Workflow `.github/workflows/scan.yml` führt den Scan **Mo–Fr um 21:17 UTC** (nach
US-Börsenschluss) sowie bei jedem Push auf `main` aus und veröffentlicht das Ergebnis als
statische Seite auf GitHub Pages. Manuell starten: *Actions → „Dip-Scan & Webseite“ → Run workflow*.

Einmalig einrichten: *Settings → Pages → Build and deployment → Source:* **GitHub Actions**.

Auf der statischen Seite gelten die Standard-Filter aus `ScreenerConfig` in `screener.py`;
zum Ändern dort die Werte anpassen und pushen. Lokal testen: `python build_static.py --demo`
(erzeugt `site/index.html`).

## Wie funktioniert es?

1. **Universum** – alle Ticker aus `watchlist.txt` (DAX, große Europäer, US-Large-Caps).
   Beliebig anpassen; es gelten die Ticker-Kürzel von Yahoo Finance (z.B. `SAP.DE`, `AAPL`).
2. **Dip-Filter (Technik)** – Kurs mindestens *x %* unter dem Hoch der letzten 20 Handelstage
   und RSI(14) unter einem Grenzwert (überverkauft).
3. **Trend-Filter** – gesucht ist ein kurzer Einbruch in einem intakten Aufwärtstrend, kein
   Dauerverlierer. *Vor* dem Dip (am 20-Tage-Hoch) muss der Kurs über der 200-Tage-Linie und
   über dem Kurs von vor einem Jahr gelegen haben, und die 200-Tage-Linie muss steigen.
   Außerdem höchstens 35 % unter dem 52-Wochen-Hoch. Aussortierte Aktien stehen mit Grund
   unten auf der Seite.
4. **Fundamental-Filter** – KGV (bzw. Forward-KGV, falls aktuell Verlust) ≤ Grenzwert und
   Marktkapitalisierung ≥ Grenzwert (in Euro umgerechnet).
5. **Nachrichten** – von Yahoo Finance und (deutschsprachig) von Google News. Es bleiben nur
   Schlagzeilen, in denen das Unternehmen vorkommt und die *über* es sind: Analystenkommentare
   („JPMorgan hebt Ziel für SAP“) und bei Banken auch Markteinschätzungen („Goldman sieht
   S&P 500 bei …“) werden aussortiert. Namen, unter denen eine Firma in Schlagzeilen
   auftaucht, stehen in `watchlist.txt` hinter dem Ticker.
   Schlagzeilen werden markiert:
   - **zum Kurssturz** – erschienen ±2 Tage um den größten Tagesverlust der letzten 10 Tage
   - **temporär** – typische Anlässe für Überreaktionen (Quartalszahlen, Prognose, Abstufung, Zölle …)
   - **warnung** – Hinweise auf strukturelle Probleme (Ermittlungen, Betrug, Insolvenz,
     Dividendenkürzung …) → senkt den Score
6. **Score (0–100)** – kombiniert Stärke des Rückgangs, RSI, Volumen-Spike, KGV,
   erwartetes Gewinnwachstum, Eigenkapitalrendite/Marge, Analysten-Kursziel und Trend.
   Auf jeder Karte lässt sich die Zusammensetzung aufklappen.

Alle Filter lassen sich direkt auf der Webseite einstellen; Standardwerte stehen in
`ScreenerConfig` in `screener.py`, die Score-Gewichte in `compute_score()`.

## Dateien

| Datei | Inhalt |
|---|---|
| `screener.py` | Datenabruf, Kennzahlen, Filter, Score, Nachrichten |
| `app.py` | Flask-Webseite (Scan läuft im Hintergrund mit Fortschrittsanzeige) |
| `templates/index.html` | Darstellung |
| `watchlist.txt` | Aktien-Universum |

## Hinweise

- Datenquelle ist Yahoo Finance über die inoffizielle Bibliothek `yfinance` – kostenlos,
  aber gelegentlich lückenhaft oder verzögert. Bei Problemen hilft oft `pip install -U yfinance`.
- Die Nachrichten-Einordnung ist eine einfache Stichwort-Heuristik und ersetzt nicht das
  Lesen der Artikel.
- **Keine Anlageberatung.** Ein starker Kursrückgang kann auch berechtigt sein.
