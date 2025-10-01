#!/usr/bin/env python3

import requests
import time
import yaml
import os
import sys
import csv
from pathlib import Path
from datetime import datetime, timezone


BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.append(str(BASE_DIR))

from airtrack.utils import detect_location, log_overhead_flights


# Load config
with open(os.path.join(BASE_DIR, "config", "settings.yaml")) as f:
    config = yaml.safe_load(f)

radius = config["query"]["radius_nm"]
interval = config["query"]["log_interval_sec"]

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
    loc_cfg = config["location"]
    if loc_cfg["auto_detect"]:
        lat, lon = detect_location()
    else:
        lat = loc_cfg["latitude"]
        lon = loc_cfg["longitude"]

    print(f"📡 Tracking aircraft over lat={lat}, lon={lon} every {interval}s")

    # Prepare one CSV for the full session
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(BASE_DIR, "data", "flight_logs", f"session_{timestamp}.csv")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    with open(log_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "ICAO24", "Callsign", "Airline", "Origin", "Destination", "Origin Country",
            "Altitude", "Velocity", "Latitude", "Longitude", "Distance", "Direction",
            "Vertical Rate", "On Ground", "Scheduled Departure", "Actual Departure", "Scheduled Arrival",
            "Aircraft Type"
        ])

        while True:
            aircraft = get_aircraft_nearby(lat, lon, radius)
            if aircraft:
                log_overhead_flights(aircraft, writer)
            else:
                print(f"[{datetime.now(timezone.utc)}] No aircraft data received.")
            time.sleep(interval)

if __name__ == "__main__":
    main()
