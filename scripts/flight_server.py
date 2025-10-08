#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from flask import Flask, render_template_string, jsonify
import threading
import time
import requests
import yaml
from datetime import datetime, timezone
from pathlib import Path
from scripts.utils import detect_location

# ───────────────────────────────────────────────
# CONFIG
# ───────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parents[1]
with open(BASE_DIR / "config" / "settings.yaml", "r", encoding="utf-8") as fh:
    CONFIG = yaml.safe_load(fh)

RADIUS_NM = CONFIG["query"]["radius_nm"]
INTERVAL_SEC = CONFIG["query"]["log_interval_sec"]
AUTO_DETECT = CONFIG["location"]["auto_detect"]
LAT = CONFIG["location"]["latitude"]
LON = CONFIG["location"]["longitude"]

# ───────────────────────────────────────────────
# DATA FETCHER
# ───────────────────────────────────────────────
flight_data = {"text": "Loading flight data..."}

def get_aircraft_nearby(lat, lon, radius_nm):
    delta = radius_nm * 0.01667
    lamin, lamax = lat - delta, lat + delta
    lomin, lomax = lon - delta, lon + delta
    url = f"https://opensky-network.org/api/states/all?lamin={lamin}&lomin={lomin}&lamax={lamax}&lomax={lomax}"
    try:
        res = requests.get(url, timeout=10)
        res.raise_for_status()
        return res.json().get("states", [])
    except Exception as e:
        print(f"[ERROR] OpenSky API failed: {e}")
        return []

def background_updater():
    global flight_data
    if AUTO_DETECT:
        lat, lon = detect_location()
    else:
        lat, lon = LAT, LON

    while True:
        aircraft = get_aircraft_nearby(lat, lon, RADIUS_NM)
        if aircraft:
            msg_parts = []
            for ac in aircraft[:10]:
                callsign = (ac[1] or "").strip() or "UNKNOWN"
                alt = f"{int(ac[13] or 0)}m"
                vel = f"{int(ac[9] or 0)}m/s"
                msg_parts.append(f"{callsign} {alt} {vel}")
            text = "   |   ".join(msg_parts)
        else:
            text = f"[{datetime.now(timezone.utc)}] No aircraft data received."
        flight_data["text"] = text
        time.sleep(INTERVAL_SEC)

# ───────────────────────────────────────────────
# FLASK APP
# ───────────────────────────────────────────────
app = Flask(__name__)

HTML_PAGE = """
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Live Flight Data</title>
  <style>
    body { background:black; color:lime; font-family:Consolas,monospace; overflow:hidden; }
    #marquee { position:absolute; white-space:nowrap; font-size:22px; font-weight:bold; }
  </style>
</head>
<body>
  <div id="marquee"></div>
  <script>
    let pos = window.innerWidth;
    const marquee = document.getElementById("marquee");

    async function fetchData(){
        const res = await fetch('/data');
        const j = await res.json();
        marquee.textContent = j.text;
    }

    async function scrollLoop(){
        pos -= 3;
        marquee.style.left = pos + "px";
        if(pos < -marquee.offsetWidth) pos = window.innerWidth;
        requestAnimationFrame(scrollLoop);
    }

    setInterval(fetchData, 5000);
    fetchData();
    scrollLoop();
  </script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_PAGE)

@app.route("/data")
def data():
    return jsonify(flight_data)

# ───────────────────────────────────────────────
# MAIN
# ───────────────────────────────────────────────
if __name__ == "__main__":
    threading.Thread(target=background_updater, daemon=True).start()
    # Host on your Pi's local IP
    app.run(host="0.0.0.0", port=5000, debug=False)


