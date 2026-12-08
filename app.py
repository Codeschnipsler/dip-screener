"""
Webseite für den Dip-Buying-Screener.

Start:
    python app.py           # echte Daten von Yahoo Finance + Google News
    python app.py --demo    # Zufallsdaten zum Ausprobieren
Dann im Browser öffnen: http://127.0.0.1:5000
"""

import json
import sys
import threading
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, url_for

from screener import ScreenerConfig, run_scan

DEMO = "--demo" in sys.argv
CACHE_FILE = Path(__file__).resolve().parent / ("results_demo.json" if DEMO else "results.json")

app = Flask(__name__)
state = {"running": False, "message": "", "progress": 0.0, "error": None}
lock = threading.Lock()


def load_results():
    if CACHE_FILE.exists():
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    return None


def config_from_form(form) -> ScreenerConfig:
    cfg = ScreenerConfig()
    for f in fields(ScreenerConfig):
        if f.type in (bool, "bool"):
            setattr(cfg, f.name, form.get(f.name) == "on")
        elif f.name in form and form[f.name].strip():
            caster = int if f.type in (int, "int") else float
            setattr(cfg, f.name, caster(form[f.name].replace(",", ".")))
    return cfg


def scan_worker(cfg: ScreenerConfig):
    def progress(msg, p):
        state.update(message=msg, progress=round(p, 1))

    try:
        data = run_scan(cfg, demo=DEMO, progress=progress)
        CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        state["error"] = None
    except Exception as e:  # Fehler auf der Seite anzeigen statt still zu sterben
        state["error"] = f"{type(e).__name__}: {e}"
    finally:
        state["running"] = False


@app.template_filter("fmt")
def fmt(value, digits=1, suffix=""):
    if value is None:
        return "–"
    return f"{value:,.{digits}f}".replace(",", "X").replace(".", ",").replace("X", ".") + suffix


@app.template_filter("datum")
def datum(value):
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return value


@app.route("/")
def index():
    data = load_results()
    cfg = ScreenerConfig(**data["config"]) if data else ScreenerConfig()
    return render_template("index.html", data=data, cfg=asdict(cfg), state=state, demo=DEMO)


@app.post("/scan")
def scan():
    with lock:
        if not state["running"]:
            state.update(running=True, message="Starte …", progress=0, error=None)
            threading.Thread(target=scan_worker, args=(config_from_form(request.form),), daemon=True).start()
    return redirect(url_for("index"))


@app.get("/status")
def status():
    return jsonify(state)


if __name__ == "__main__":
    print(f"Dip-Screener läuft auf http://127.0.0.1:5000  {'(DEMO-Modus)' if DEMO else ''}")
    app.run(host="127.0.0.1", port=5000, debug=False)
