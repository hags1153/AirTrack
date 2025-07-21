import requests
import time
import os
import csv
import yaml
from datetime import datetime
from FlightRadar24 import FlightRadar24API
from bs4 import BeautifulSoup

fr_api = FlightRadar24API()
import json

AIRLINE_PREFIXES = {
    "AAL": "American",
    "DAL": "Delta",
    "UAL": "United",
    "SWA": "Southwest",
    "FFT": "Frontier",
    "JBU": "JetBlue",
    "NKS": "Spirit",
    "ASA": "Alaska",
    "UPS": "UPS",
    "FDX": "FedEx",
    "LXJ": "FlexJet",
    "SKW": "SkyWest",
    "ENY": "Envoy",
    "MXY": "Breeze",
    "JIA": "PSA Airlines"
}

CALLSIGN_MAP = {
    "AAL": "AA",
    "UAL": "UA",
    "DAL": "DL",
    "SWA": "WN",
    "JBU": "B6",
    "ASA": "AS",
    "FFT": "F9",
    "NKS": "NK",
    "ENY": "AA",
    "SKW": "AA",
    "FDX": "FX",
    "UPS": "5X",
    "CXK": "CX",
    "JIA": "AA"
}


def normalize_callsign(callsign):
    callsign = callsign.strip().upper()
    prefix = callsign[:3]
    suffix = callsign[3:]
    new_prefix = CALLSIGN_MAP.get(prefix, prefix)
    return f"{new_prefix}{suffix}"


base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(base_dir, "config", "settings.yaml")) as f:
    cfg = yaml.safe_load(f)

OPENSKY_USER = cfg["opensky_auth"]["username"]
OPENSKY_PASS = cfg["opensky_auth"]["password"]


def detect_location():
    try:
        res = requests.get("http://ip-api.com/json/", timeout=5)
        res.raise_for_status()
        data = res.json()
        lat = data.get("lat")
        lon = data.get("lon")
        if lat is None or lon is None:
            raise ValueError("Latitude or longitude not found in response.")
        return lat, lon
    except Exception as e:
        print(f"[ERROR] Failed to auto-detect location: {e}")
        return 0.0, 0.0


def get_origin_destination_fr24_scrape(callsign, fallback_altitude):
    normalized = normalize_callsign(callsign)
    url = f"https://www.flightradar24.com/data/flights/{normalized.lower()}"
    headers = {"User-Agent": "Mozilla/5.0"}

    for _ in range(3):
        r = requests.get(url, headers=headers, timeout=2)
        if r.status_code == 200:
            break
        time.sleep(1)
    else:
        return "Private", "Private", "N/A", "N/A", "N/A", (
            f"{fallback_altitude:.2f} ft" if isinstance(fallback_altitude, (float, int)) else fallback_altitude
        ), "N/A"

    soup = BeautifulSoup(r.text, "html.parser")
    live_btn = soup.select_one('a[data-live="true"]')
    if not live_btn:
        return "Private", "Private", "N/A", "N/A", "N/A", (
            f"{fallback_altitude:.2f} ft" if isinstance(fallback_altitude, (float, int)) else fallback_altitude
        ), "N/A"

    live_row = live_btn.find_parent("tr")
    if not live_row:
        raise Exception("No parent row for live button")

    cols = live_row.find_all("td")
    # print("\n🛠️ [DEBUG] Raw Live Row Columns:")
    # for i, col in enumerate(cols):
    #     print(f"[{i}] {col.get_text(strip=True)}")

    try:
        departure_airport = cols[3].get_text(strip=True)
        arrival_airport = cols[4].get_text(strip=True)
        aircraft_info = cols[5].get_text(strip=True)
        sched_dep = cols[7].get_text(strip=True)
        actual_dep = cols[8].get_text(strip=True)
        sched_arr = cols[9].get_text(strip=True)
    except Exception as e:
        print(f"[PARSE ERROR] {callsign.strip()} – {e}")
        return "Private", "Private", "N/A", "N/A", "N/A", (
            f"{fallback_altitude:.2f} ft" if isinstance(fallback_altitude, (float, int)) else fallback_altitude
        ), "N/A"

    altitude = f"{fallback_altitude:.2f} ft" if isinstance(fallback_altitude, (float, int)) else fallback_altitude
    return departure_airport, arrival_airport, sched_dep, actual_dep, sched_arr, altitude, aircraft_info


def log_overhead_flights(aircraft_list, csv_writer):
    import math
    def haversine(lat1, lon1, lat2, lon2):
        R = 6371.0  # km
        phi1, phi2 = math.radians(lat1), math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlambda = math.radians(lon2 - lon1)
        a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return R * c * 0.539957  # convert km to NM

    def bearing(lat1, lon1, lat2, lon2):
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        delta_lambda = math.radians(lon2 - lon1)
        x = math.sin(delta_lambda) * math.cos(phi2)
        y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(delta_lambda)
        theta = math.atan2(x, y)
        bearing_deg = (math.degrees(theta) + 360) % 360
        directions = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
        idx = int((bearing_deg + 22.5) // 45) % 8
        return directions[idx]

    if not aircraft_list:
        return

    for ac in aircraft_list:
        try:
            callsign = ac[1] or ""
            prefix = callsign[:3].upper()
            airline = AIRLINE_PREFIXES.get(prefix, "Unknown")
            fallback_alt = ac[7] if ac[7] is not None else "Taxiing"
            if len(callsign.strip()) < 4:
                continue

            origin, destination, sched_dep, actual_dep, sched_arr, altitude, aircraft_info = get_origin_destination_fr24_scrape(
                callsign, fallback_alt)
            lat2 = ac[6]
            lon2 = ac[5]
            if lat2 is None or lon2 is None:
                continue

            dist_nm = haversine(cfg["location"]["latitude"], cfg["location"]["longitude"], lat2, lon2)
            direction = bearing(cfg["location"]["latitude"], cfg["location"]["longitude"], lat2, lon2)

            row = [
                ac[0],  # ICAO24
                callsign,
                airline,
                origin,
                destination,
                ac[2],  # Origin Country
                altitude,
                ac[9],  # Velocity
                ac[6],  # Latitude
                ac[5],  # Longitude
                f"{dist_nm:.1f} NM",
                direction,
                ac[11],  # Vertical Rate
                ac[8],  # On Ground
                sched_dep,
                actual_dep,
                sched_arr,
                aircraft_info  # ← ADD THIS
            ]

            print(
                f"📡 {callsign.strip():<8} | {airline:<20} | {origin} ➞ {destination} | Alt: {altitude} | Aircraft Type: {aircraft_info.split('(')[0]} | SD: {sched_dep}, AD: {actual_dep}, SA: {sched_arr} | Lat: {ac[6]}, Lon: {ac[5]}, Distance: {dist_nm:.1f}NM {direction}"
            )

            csv_writer.writerow(row)
        except Exception as e:
            print(f"Private: {ac} – {e}")
