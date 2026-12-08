"""
Erzeugt eine statische Version der Webseite (für GitHub Pages).

    python build_static.py            # echter Scan -> site/index.html + site/results.json
    python build_static.py --demo     # mit Zufallsdaten

Wird vom GitHub-Actions-Workflow .github/workflows/scan.yml regelmäßig ausgeführt.
"""

import json
import sys
from dataclasses import asdict
from pathlib import Path

from flask import render_template

import app as webapp
from screener import ScreenerConfig, run_scan

OUT = Path(__file__).resolve().parent / "site"


def main():
    demo = "--demo" in sys.argv
    cfg = ScreenerConfig()
    data = run_scan(cfg, demo=demo)

    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with webapp.app.test_request_context():
        html = render_template("index.html", data=data, cfg=asdict(cfg),
                               state={"running": False, "error": None}, demo=demo, static=True)
    (OUT / "index.html").write_text(html, encoding="utf-8")
    print(f"{OUT / 'index.html'} geschrieben: {len(data['results'])} Kandidaten "
          f"von {data['universe']} Aktien.")


if __name__ == "__main__":
    main()
