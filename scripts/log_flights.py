#!/usr/bin/env python3

import requests
import yaml
import os
from datetime import datetime
from scripts.utils import detect_location, log_overhead_flights

# Load config
with open(os.path.join("config", "settings.yaml")) as f:
    config = yaml.safe_load(f)

API_KEY = config["api"]["key"]
API_HOST = config["api"]["host"]
HEADERS = {
    "X-RapidAPI-Key": API_KEY,
    "X-RapidAPI-Host": API_HOST
}

def get_aircraft_nearby(lat, lon, radius_nm):
    url = f"https://{API_HOST}/v2/lat/{lat}/lon/{lon}/dist/{radius_nm}/"
    try:
        res = requests.get(url, headers=HEADERS, timeout=10)
        res.raise_for_status()
        return res.json().get("ac", [])
    except Exception as e:
        print(f"[ERROR] API request failed: {e}")
        return []

def main():
    loc_cfg = config["location"]
    radius = config["query"]["radius_nm"]

    if loc_cfg["auto_detect"]:
        lat, lon = detect_location()
    else:
        lat = loc_cfg["latitude"]
        lon = loc_cfg["longitude"]

    print(f"📡 One-time log at lat={lat}, lon={lon}, radius={radius}nm")

    aircraft = get_aircraft_nearby(lat, lon, radius)
    if aircraft:
        log_overhead_flights(aircraft)
    else:
        print("No aircraft found.")

if __name__ == "__main__":
    main()
