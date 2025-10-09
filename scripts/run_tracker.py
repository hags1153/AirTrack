#!/usr/bin/env python3

import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml


BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.append(str(BASE_DIR))

from scripts.utils import detect_location, log_overhead_flights


with open(BASE_DIR / "config" / "settings.yaml", "r", encoding="utf-8") as fh:
    CONFIG = yaml.safe_load(fh)

RADIUS_NM = CONFIG["query"]["radius_nm"]
INTERVAL_SEC = CONFIG["query"]["log_interval_sec"]

def get_aircraft_nearby(lat, lon, radius_nm):
    delta = radius_nm * 0.01667  # NM to degrees
    lamin = lat - delta
    lamax = lat + delta
    lomin = lon - delta
    lomax = lon + delta

    url = f"https://opensky-network.org/api/states/all?lamin={lamin}&lomin={lomin}&lamax={lamax}&lomax={lomax}"

    try:
        res = requests.get(url, timeout=10)
        res.raise_for_status()
        return res.json().get("states", [])
    except Exception as e:
        print(f"[ERROR] OpenSky API failed: {e}")
        return []

def main():
    loc_cfg = CONFIG["location"]
    if loc_cfg["auto_detect"]:
        lat, lon = detect_location()
    else:
        lat = loc_cfg["latitude"]
        lon = loc_cfg["longitude"]

    print(f"Tracking aircraft over lat={lat}, lon={lon} every {INTERVAL_SEC}s")

    # Prepare one CSV for the full session
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_dir = BASE_DIR / "data" / "flight_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"session_{timestamp}.csv"

    with open(log_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "ICAO24",
            "Callsign",
            "Airline",
            "Origin",
            "Destination",
            "Origin Country",
            "Altitude",
            "Velocity",
            "Latitude",
            "Longitude",
            "Distance",
            "Direction",
            "Vertical Rate",
            "On Ground",
            "Scheduled Departure",
            "Actual Departure",
            "Scheduled Arrival",
            "Actual Arrival",
            "Aircraft Type",
            "Registration",
            "Type Code",
            "Flight Number",
            "Heading",
        ])

        while True:
            aircraft = get_aircraft_nearby(lat, lon, RADIUS_NM)
            if aircraft:
                log_overhead_flights(aircraft, writer)
            else:
                print(f"[{datetime.now(timezone.utc)}] No aircraft data received.")
            time.sleep(INTERVAL_SEC)

if __name__ == "__main__":
    main()
