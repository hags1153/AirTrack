#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from flask import Flask, render_template_string, jsonify, abort, request, make_response
import threading
import time
import yaml
from datetime import datetime, timezone, timedelta
from pathlib import Path
import ipaddress
import requests
import scripts.utils as flight_utils
from scripts.utils import compose_flight_record, detect_location
import requests as _requests

# ───────────────────────────────────────────────
# CONFIG
# ───────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parents[1]
with open(BASE_DIR / "config" / "settings.yaml", "r", encoding="utf-8") as fh:
    CONFIG = yaml.safe_load(fh)

DEFAULT_RADIUS_NM = 5
MIN_RADIUS_NM = 1
MAX_RADIUS_NM = 25

RADIUS_LOCK = threading.Lock()
_radius_nm = CONFIG["query"].get("radius_nm", DEFAULT_RADIUS_NM)
NEXT_STATE_ATTEMPT = 0.0


def get_radius_nm() -> float:
    with RADIUS_LOCK:
        return _radius_nm


def set_radius_nm(value: float) -> float:
    global _radius_nm
    clamped = max(MIN_RADIUS_NM, min(MAX_RADIUS_NM, float(value)))
    with RADIUS_LOCK:
        _radius_nm = clamped
    return clamped


set_radius_nm(_radius_nm)
INTERVAL_SEC = CONFIG["query"]["log_interval_sec"]
LAT = CONFIG["location"]["latitude"]
LON = CONFIG["location"]["longitude"]

# ───────────────────────────────────────────────
# DATA FETCHER
# ───────────────────────────────────────────────
flight_data = {
    "text": "Loading flight data...",
    "entries": [],
    "updated_at": None,
    "location": None,
}


def _is_public_ip(ip_text: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_text)
        return not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or getattr(ip_obj, "ipv4_mapped", None) is not None
        )
    except Exception:
        return False


LOCATION_NAME_CACHE: dict[str, tuple[float, str]] = {}
LOCATION_NAME_TTL = 6 * 3600  # 6 hours

def _reverse_geocode(lat: float, lon: float, *, timeout: float = 5.0) -> str | None:
    """Resolve a human-friendly place name for coordinates.
    Uses OpenStreetMap Nominatim with light caching; returns a short label like "Austin, TX" or "Travis County".
    """
    try:
        key = f"{round(lat, 3):.3f},{round(lon, 3):.3f}"
        now = time.time()
        cached = LOCATION_NAME_CACHE.get(key)
        if cached and now - cached[0] < LOCATION_NAME_TTL:
            return cached[1]

        url = "https://nominatim.openstreetmap.org/reverse"
        params = {"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 10, "addressdetails": 1}
        headers = {"User-Agent": "AirTrack/1.0 (+https://air-track.net)"}
        resp = _requests.get(url, params=params, headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        addr = data.get("address", {}) if isinstance(data, dict) else {}

        city = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("hamlet")
        county = addr.get("county")
        state_code = addr.get("state_code") or addr.get("ISO3166-2-lvl4") or None
        state = addr.get("state")
        short_state = (state_code or (state.split(",")[0] if isinstance(state, str) else None))

        label = None
        if city and short_state:
            label = f"{city}, {short_state}"
        elif city and state:
            label = f"{city}, {state}"
        elif county and state:
            label = f"{county}, {state}"
        else:
            label = data.get("name") or data.get("display_name")

        if isinstance(label, str):
            label = ", ".join(part.strip() for part in str(label).split(",")[:2])
            LOCATION_NAME_CACHE[key] = (now, label)
            return label
    except Exception:
        return None

    return None

def _geoip_lookup(ip_text: str, *, timeout: float = 4.0) -> tuple[float | None, float | None]:
    """Best-effort client IP geolocation via ip-api.com; returns (lat, lon) or (None, None)."""
    if not ip_text:
        return None, None
    try:
        resp = _requests.get(f"http://ip-api.com/json/{ip_text}", timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        lat = data.get("lat")
        lon = data.get("lon")
        if lat is None or lon is None:
            return None, None
        return float(lat), float(lon)
    except Exception:
        return None, None

TRACK_CACHE: dict[str, dict] = {}
TRACK_TTL = 120  # seconds
ADSBX_TRACE_ENDPOINTS = (
    "https://globe.adsbexchange.com/data/traces/{suffix}/trace_recent_{icao}.json",
    "https://globe.adsbexchange.com/data/traces/{suffix}/trace_full_{icao}.json",
)
ADSBX_TRACE_HISTORY_TEMPLATE = "https://globe.adsbexchange.com/globe_history/{date}/traces/{suffix}/trace_full_{icao}.json"
ADSBX_HEADERS = {
    "Referer": "https://globe.adsbexchange.com/",
    "User-Agent": "Mozilla/5.0 (compatible; AirTrackBot/1.0; +https://github.com/hags1134/AirTrack)",
}

# Cache for recent per-location snapshots to reduce API pressure and avoid timeouts
SNAPSHOT_CACHE: dict[str, tuple[float, dict]] = {}
SNAPSHOT_TTL = 5.0  # seconds

# Common ICAO / type code mappings to friendlier aircraft names.
AIRCRAFT_CODE_MAP = {
    "172": "Cessna 172 Skyhawk",
    "172N": "Cessna 172N Skyhawk",
    "172R": "Cessna 172R Skyhawk",
    "172S": "Cessna 172S Skyhawk",
    "C172": "Cessna 172 Skyhawk",
    "182": "Cessna 182 Skylane",
    "C182": "Cessna 182 Skylane",
    "152": "Cessna 152",
    "C152": "Cessna 152",
    "SR20": "Cirrus SR20",
    "SR22": "Cirrus SR22",
    "SF50": "Cirrus Vision Jet",
    "PA28": "Piper PA-28 Cherokee",
    "PA32": "Piper PA-32 Saratoga",
    "PA46": "Piper PA-46 Malibu/Meridian",
    "PC12": "Pilatus PC-12",
    "TBM9": "Daher TBM 940",
    "TBM8": "Daher TBM 850",
    "BE20": "Beechcraft King Air 200",
    "B350": "Beechcraft King Air 350",
    "H25B": "Hawker 800XP",
    "C25A": "Cessna Citation CJ2+",
    "C25B": "Cessna Citation CJ3",
    "C25C": "Cessna Citation CJ4",
    "C56X": "Cessna Citation Excel",
    "525": "Cessna CitationJet (525)",
    "A319": "Airbus A319",
    "A320": "Airbus A320",
    "A20N": "Airbus A320neo",
    "A321": "Airbus A321",
    "A21N": "Airbus A321neo",
    "A359": "Airbus A350-900",
    "A35K": "Airbus A350-1000",
    "B737": "Boeing 737",
    "B738": "Boeing 737-800",
    "B739": "Boeing 737-900",
    "B38M": "Boeing 737 MAX 8",
    "B39M": "Boeing 737 MAX 9",
    "B772": "Boeing 777-200",
    "B77W": "Boeing 777-300ER",
    "B788": "Boeing 787-8 Dreamliner",
    "B789": "Boeing 787-9 Dreamliner",
    "B78X": "Boeing 787-10 Dreamliner",
    "B748": "Boeing 747-8",
    "E170": "Embraer 170",
    "E175": "Embraer 175",
    "E190": "Embraer 190",
    "E195": "Embraer 195",
    "E75L": "Embraer 175 (Long wing)",
    "E75S": "Embraer 175 (Short wing)",
    "E7W": "Embraer Lineage 1000",
    "CRJ7": "Bombardier CRJ700",
    "CRJ9": "Bombardier CRJ900",
    "CRJX": "Bombardier CRJ1000",
    "DH8D": "De Havilland Dash 8 Q400",
    "DH8C": "De Havilland Dash 8 Q300",
    "AT72": "ATR 72",
    "AT76": "ATR 72-600",
    "GLF4": "Gulfstream IV",
    "GLF5": "Gulfstream V",
    "GLF6": "Gulfstream G650",
    # Business jets (additional)
    "LJ35": "Learjet 35",
    "LJ40": "Learjet 40",
    "LJ45": "Learjet 45",
    "LJ60": "Learjet 60",
    "CL30": "Bombardier Challenger 300",
    "CL35": "Bombardier Challenger 350",
    "CL60": "Bombardier Challenger 600",
    "BE40": "Beechjet 400A / Hawker 400XP",
    "H25A": "Hawker 700",
    "H25C": "Hawker 900",
    "C500": "Cessna Citation I",
    "C501": "Cessna Citation I/SP",
    "C510": "Cessna Citation Mustang",
    "C525": "Cessna CitationJet (CJ)",
    "C525A": "Cessna Citation CJ2",
    "C525B": "Cessna Citation CJ3",
    "C525C": "Cessna Citation CJ4",
    "C550": "Cessna Citation II",
    "C560": "Cessna Citation V/Ultra/Encore",
    "C680": "Cessna Citation Sovereign",
    "C68A": "Cessna Citation Latitude",
    "C700": "Cessna Citation Longitude",
    "C750": "Cessna Citation X",
    "E50P": "Embraer Phenom 100",
    "E55P": "Embraer Phenom 300",
    "E35L": "Embraer Legacy 600",
    "E545": "Embraer Legacy 500",
    "GLEX": "Bombardier Global Express",
    "GL5T": "Bombardier Global 5000",
    "GL6T": "Bombardier Global 6000",
    "GL7T": "Bombardier Global 7500",
    "FA50": "Dassault Falcon 50",
    "FA7X": "Dassault Falcon 7X",
    "FA8X": "Dassault Falcon 8X",
    "PC24": "Pilatus PC-24",
    "P180": "Piaggio P.180 Avanti",
    "PRM1": "Beechcraft Premier I",
}


def _normalize_aircraft_label(value: str) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text or text.upper() == "N/A":
        return None

    upper = text.upper()
    if upper in AIRCRAFT_CODE_MAP:
        return AIRCRAFT_CODE_MAP[upper]

    if "-" in upper:
        prefix = upper.split("-", 1)[0]
        if prefix in AIRCRAFT_CODE_MAP:
            suffix = text[len(prefix) :]
            return f"{AIRCRAFT_CODE_MAP[prefix]}{suffix}"

    simplified = upper.replace("-", "")
    if simplified in AIRCRAFT_CODE_MAP:
        return AIRCRAFT_CODE_MAP[simplified]

    if any(ch.islower() for ch in text):
        return text

    if upper.startswith("A3") or upper.startswith("A2"):
        return f"Airbus {text}"
    if upper.startswith("B7") or upper.startswith("B3"):
        return f"Boeing {text}"
    if upper.startswith("E1") or upper.startswith("E7"):
        return f"Embraer {text}"
    if upper.startswith("CRJ") and len(upper) == 4:
        return f"Bombardier CRJ{upper[3:]}"
    if upper.startswith("PC") and len(upper) == 4:
        return f"Pilatus {text}"
    if upper.startswith("PA") and len(upper) == 4:
        return f"Piper {text}"
    if upper.startswith("PA"):
        return f"Piper {text}"
    if upper.startswith("DA"):
        return f"Diamond {text}"
    if upper.startswith("C") and upper[1:].isdigit():
        return f"Cessna {text}"

    return text


def _friendly_aircraft_name(metadata: dict, raw_model: str | None, type_code: str | None) -> str:
    candidates = [
        metadata.get("model") if metadata else None,
        metadata.get("icaoaircrafttype") if metadata else None,
        metadata.get("typecode") if metadata else None,
        raw_model,
        type_code,
    ]

    for candidate in candidates:
        label = _normalize_aircraft_label(candidate)
        if label:
            return label

    return "Unknown aircraft"


def _parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    text = ts.strip()
    if not text or text.upper() in {"N/A", "--"}:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%MZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_clock(clock_str: str | None, reference: datetime | None) -> datetime | None:
    if not clock_str:
        return None
    text = clock_str.strip().upper()
    if not text or text in {"N/A", "--"}:
        return None

    parsed = None
    for fmt in ("%H:%M", "%I:%M%p"):
        try:
            parsed = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return None

    reference = reference or datetime.now(timezone.utc)
    candidate = reference.replace(
        hour=parsed.hour,
        minute=parsed.minute,
        second=0,
        microsecond=0,
    )

    if candidate < reference - timedelta(hours=12):
        candidate += timedelta(days=1)
    elif candidate > reference + timedelta(hours=12):
        candidate -= timedelta(days=1)

    return candidate


def _format_time_label(dt_value: datetime | None, fallbacks: list[str | None]) -> str | None:
    if dt_value:
        return dt_value.strftime("%H:%MZ")
    for fb in fallbacks:
        if fb and fb.strip() and fb.upper() not in {"N/A", "--"}:
            return fb.strip()
    return None


def _format_duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes = (remainder + 30) // 60  # round to nearest minute

    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _build_timeline(
    row: list[str],
    flight_details: dict | None,
    fr24_details: dict | None,
    *,
    distance_nm: float | None,
    speed_knots: float | None,
    on_ground: bool | None,
) -> dict:
    flight_details = flight_details or {}
    fr24_details = fr24_details or {}
    now = datetime.now(timezone.utc)

    def _coerce(time_value: object, reference: datetime | None = None) -> datetime | None:
        if not time_value:
            return None
        dt = _parse_utc(time_value)
        if dt:
            return dt
        return _parse_clock(time_value, reference or now)

    dep_sources = [
        ("actual", flight_details.get("actual_departure")),
        ("actual", fr24_details.get("actual_departure")),
        ("actual", row[15] if len(row) > 15 else None),
        ("scheduled", fr24_details.get("scheduled_departure")),
        ("scheduled", row[14] if len(row) > 14 else None),
    ]

    departure_dt = None
    for kind, value in dep_sources:
        dt = _coerce(value)
        if dt:
            if kind == "scheduled" and dt < now - timedelta(hours=12):
                dt += timedelta(days=1)
            departure_dt = dt
            break

    arrival_actual_sources = [
        flight_details.get("actual_arrival"),
        fr24_details.get("actual_arrival"),
        row[17] if len(row) > 17 else None,
    ]
    arrival_actual_dt = None
    for value in arrival_actual_sources:
        arrival_actual_dt = _coerce(value, departure_dt)
        if arrival_actual_dt:
            break

    arrival_scheduled_sources = [
        fr24_details.get("scheduled_arrival"),
        row[16] if len(row) > 16 else None,
    ]
    arrival_scheduled_dt = None
    for value in arrival_scheduled_sources:
        arrival_scheduled_dt = _coerce(value, departure_dt or now)
        if arrival_scheduled_dt:
            if departure_dt and arrival_scheduled_dt <= departure_dt:
                while arrival_scheduled_dt <= departure_dt:
                    arrival_scheduled_dt += timedelta(days=1)
            break

    if arrival_actual_dt and departure_dt and arrival_actual_dt < departure_dt:
        arrival_actual_dt = None

    elapsed_seconds = None
    if departure_dt:
        elapsed_seconds = max(0.0, (now - departure_dt).total_seconds())

    status = "unknown"
    if (arrival_actual_dt and arrival_actual_dt <= now) or (on_ground is True and elapsed_seconds is not None):
        status = "arrived"
    elif departure_dt and now < departure_dt:
        status = "scheduled"
    elif departure_dt:
        status = "enroute"

    remaining_seconds = None
    arrival_reference: datetime | None = None

    if status == "arrived":
        if arrival_actual_dt:
            arrival_reference = arrival_actual_dt
        elif on_ground is True:
            arrival_reference = now
        elif arrival_scheduled_dt and arrival_scheduled_dt <= now:
            arrival_reference = arrival_scheduled_dt
        if arrival_reference and departure_dt:
            elapsed_seconds = max(0.0, (arrival_reference - departure_dt).total_seconds())
        remaining_seconds = 0.0
    else:
        if arrival_actual_dt and arrival_actual_dt > now:
            remaining_seconds = (arrival_actual_dt - now).total_seconds()
            arrival_reference = arrival_actual_dt
        elif arrival_scheduled_dt and arrival_scheduled_dt > now:
            remaining_seconds = (arrival_scheduled_dt - now).total_seconds()
            arrival_reference = arrival_scheduled_dt
        elif distance_nm is not None and speed_knots and speed_knots > 5:
            remaining_seconds = max(0.0, distance_nm / speed_knots * 3600)
            arrival_reference = now + timedelta(seconds=remaining_seconds)

    total_seconds = None
    if status == "arrived" and elapsed_seconds is not None:
        total_seconds = elapsed_seconds
    elif elapsed_seconds is not None and remaining_seconds is not None:
        total_seconds = elapsed_seconds + remaining_seconds
    elif arrival_reference and departure_dt:
        total_seconds = max(0.0, (arrival_reference - departure_dt).total_seconds())

    progress = None
    if status == "arrived":
        progress = 100.0
    elif total_seconds and total_seconds > 0 and elapsed_seconds is not None:
        progress = max(0.0, min(100.0, (elapsed_seconds / total_seconds) * 100.0))

    arrival_label_dt = arrival_actual_dt or arrival_scheduled_dt

    timeline = {
        "status": status,
        "progress": progress,
        "elapsed_seconds": int(elapsed_seconds) if elapsed_seconds is not None else None,
        "remaining_seconds": int(remaining_seconds) if remaining_seconds is not None else None,
        "total_seconds": int(total_seconds) if total_seconds is not None else None,
        "departure_label": _format_time_label(
            departure_dt,
            [row[15] if len(row) > 15 else None, row[14] if len(row) > 14 else None],
        ),
        "arrival_label": _format_time_label(
            arrival_label_dt,
            [row[16] if len(row) > 16 else None, row[17] if len(row) > 17 else None],
        ),
        "elapsed_label": _format_duration(elapsed_seconds),
        "remaining_label": _format_duration(remaining_seconds),
        "total_label": _format_duration(total_seconds),
    }

    if departure_dt:
        timeline["departure_iso"] = departure_dt.isoformat().replace("+00:00", "Z")
    if arrival_actual_dt:
        timeline["arrival_iso"] = arrival_actual_dt.isoformat().replace("+00:00", "Z")
    elif arrival_scheduled_dt and arrival_scheduled_dt > now:
        timeline["arrival_iso"] = arrival_scheduled_dt.isoformat().replace("+00:00", "Z")

    if status == "scheduled" and remaining_seconds is not None:
        timeline["countdown_label"] = _format_duration(abs(remaining_seconds))

    return timeline


def _build_entry(row: list[str]) -> dict:
    icao24 = row[0]
    callsign = row[1] or "UNKNOWN"
    airline = row[2] or "N/A"
    origin = row[3] or "N/A"
    destination = row[4] or "N/A"
    altitude = row[6] or "N/A"
    raw_model = row[18] if len(row) > 18 else None
    registration = row[19] if len(row) > 19 and row[19] != "N/A" else None
    type_code = row[20] if len(row) > 20 and row[20] != "N/A" else None
    flight_number = row[21] if len(row) > 21 and row[21] != "N/A" else None
    heading = row[22] if len(row) > 22 else None
    velocity = row[7] if len(row) > 7 else None
    distance_nm = row[10] if len(row) > 10 else None
    direction = row[11] if len(row) > 11 else None

    on_ground_flag = None
    if len(row) > 13:
        on_ground_flag = str(row[13]).lower() == "true"

    distance_value = None
    if isinstance(distance_nm, str):
        try:
            distance_value = float(distance_nm.replace("NM", "").strip())
        except ValueError:
            distance_value = None

    speed_knots = None
    if isinstance(velocity, str):
        for token in velocity.replace("kt", " ").split():
            try:
                speed_knots = float(token)
                break
            except ValueError:
                continue

    latitude = None
    longitude = None
    try:
        latitude = float(row[8])
    except (TypeError, ValueError):
        latitude = None
    try:
        longitude = float(row[9])
    except (TypeError, ValueError):
        longitude = None

    if isinstance(heading, str):
        try:
            heading = float(heading)
        except ValueError:
            heading = None

    metadata = {}
    if icao24:
        try:
            metadata = flight_utils.get_aircraft_metadata(icao24)
        except Exception:
            metadata = {}

    friendly_type = _friendly_aircraft_name(metadata, raw_model, type_code)

    # Privacy classification based on airline/callsign
    callsign_raw = (callsign or "").strip().upper()
    try:
        is_tail = bool(flight_utils.TAIL_NUMBER_RE.match(callsign_raw))
    except Exception:
        is_tail = False
    is_private = airline in {"Unknown", "General Aviation", "N/A", "—"} or is_tail
    no_route = (origin == "N/A" and destination == "N/A")
    privacy_label = ("Restricted" if is_private and no_route else ("Private" if is_private else None))
    airline_label = (privacy_label or airline)

    flight_details = {}
    try:
        flight_details = flight_utils.get_recent_flight_details(icao24)
    except Exception:
        flight_details = {}

    fr24_details = {}
    try:
        fr24_details = flight_utils.fetch_fr24_flight_details(callsign)
    except Exception:
        fr24_details = {}

    timeline = _build_timeline(
        row,
        flight_details,
        fr24_details,
        distance_nm=distance_value,
        speed_knots=speed_knots,
        on_ground=on_ground_flag,
    )

    return {
        "icao24": icao24,
        "callsign": callsign,
        "flight_number": flight_number,
        "airline": airline,
        "airline_label": airline_label,
        "origin": origin,
        "destination": destination,
        "altitude": altitude,
        "velocity": velocity,
        "distance_nm": distance_nm,
        "direction": direction,
        "aircraft_type": raw_model,
        "aircraft_name": friendly_type,
        "aircraft_code": type_code,
        "registration": registration,
        "latitude": latitude,
        "longitude": longitude,
        "heading": heading,
        "on_ground": on_ground_flag,
        "privacy": ("private" if is_private else "public"),
        "privacy_label": privacy_label,
        "timeline": timeline,
    }


def _normalize_icao24(value: str | None) -> str:
    if not value:
        return ""
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _adsbx_candidate_urls(icao24: str) -> list[str]:
    cleaned = (icao24 or "").lower()
    if not cleaned:
        return []

    suffix = cleaned[-2:].rjust(2, "0")
    urls = [tmpl.format(suffix=suffix, icao=cleaned) for tmpl in ADSBX_TRACE_ENDPOINTS]

    today = datetime.utcnow()
    for offset in range(0, 3):
        date_str = (today - timedelta(days=offset)).strftime("%Y/%m/%d")
        urls.append(
            ADSBX_TRACE_HISTORY_TEMPLATE.format(
                date=date_str,
                suffix=suffix,
                icao=cleaned,
            )
        )

    seen: set[str] = set()
    ordered: list[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered


def _coerce_number(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scrape_adsbx_track(icao24: str) -> dict | None:
    for url in _adsbx_candidate_urls(icao24):
        try:
            response = requests.get(url, headers=ADSBX_HEADERS, timeout=8)
        except Exception as exc:
            print(f"[WARN] ADS-B Exchange request failed for {icao24}: {exc}")
            continue

        if response.status_code in {403, 404}:
            continue
        if not response.ok:
            print(
                f"[WARN] ADS-B Exchange returned {response.status_code} for {icao24} ({url})"
            )
            continue

        try:
            payload = response.json()
        except ValueError:
            print(f"[WARN] ADS-B Exchange payload not JSON for {icao24} ({url})")
            continue

        trace = payload.get("trace") or []
        if not isinstance(trace, list) or not trace:
            continue

        base_timestamp = _coerce_number(payload.get("timestamp")) or time.time()
        numeric_marks = [
            _coerce_number(item[0])
            for item in trace
            if isinstance(item, (list, tuple)) and item
        ]
        numeric_marks = [mark for mark in numeric_marks if mark is not None]
        last_mark = numeric_marks[-1] if numeric_marks else 0.0
        first_mark = numeric_marks[0] if numeric_marks else last_mark

        def _epoch(mark: float | None) -> float:
            if mark is None:
                return base_timestamp
            return base_timestamp - (last_mark - mark)

        path_points = []
        for item in trace:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            lat = _coerce_number(item[1])
            lon = _coerce_number(item[2])
            if lat is None or lon is None:
                continue

            time_mark = _coerce_number(item[0])
            epoch = _epoch(time_mark)
            altitude_ft = None
            if len(item) > 3 and isinstance(item[3], (int, float)):
                altitude_ft = float(item[3])
            elif len(item) > 10 and isinstance(item[10], (int, float)):
                altitude_ft = float(item[10])

            altitude_m = altitude_ft * 0.3048 if altitude_ft is not None else None
            speed_knots = _coerce_number(item[4]) if len(item) > 4 else None
            heading = _coerce_number(item[5]) if len(item) > 5 else None

            path_points.append(
                {
                    "timestamp": int(epoch),
                    "time_label": datetime.fromtimestamp(
                        epoch, tz=timezone.utc
                    ).strftime("%Y-%m-%d %H:%M:%SZ"),
                    "lat": lat,
                    "lon": lon,
                    "altitude_m": altitude_m,
                    "speed_knots": speed_knots,
                    "track": heading,
                    "source": "adsbexchange",
                }
            )

        if not path_points:
            continue

        start_epoch = _epoch(first_mark)
        end_epoch = _epoch(last_mark)

        return {
            "icao24": payload.get("icao") or icao24,
            "callsign": (payload.get("flight") or payload.get("callSign")),
            "start_time": datetime.fromtimestamp(
                start_epoch, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%SZ"),
            "end_time": datetime.fromtimestamp(
                end_epoch, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%SZ"),
            "path": path_points,
            "source": "adsbexchange",
        }

    return None


def _fetch_track_points(icao24: str) -> dict | None:
    now = int(time.time())
    cached = TRACK_CACHE.get(icao24)
    if cached and now - cached["ts"] < TRACK_TTL:
        return cached["data"]

    scraped = _scrape_adsbx_track(icao24)
    if scraped:
        TRACK_CACHE[icao24] = {"ts": now, "data": scraped}
        return scraped

    url = f"https://opensky-network.org/api/tracks/all?icao24={icao24}&time={now}"
    try:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        print(f"[WARN] Track lookup failed for {icao24}: {exc}")
        return None

    path_points = []
    for point in payload.get("path", []) or []:
        if not isinstance(point, (list, tuple)) or len(point) < 3:
            continue
        ts = point[0]
        lat = point[1]
        lon = point[2]
        if lat is None or lon is None:
            continue
        altitude_m = point[3] if len(point) > 3 else None
        track = point[4] if len(point) > 4 else None
        on_ground = point[5] if len(point) > 5 else None
        ts_int = int(ts)
        path_points.append(
            {
                "timestamp": ts_int,
                "time_label": datetime.fromtimestamp(ts_int, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"),
                "lat": lat,
                "lon": lon,
                "altitude_m": altitude_m,
                "track": track,
                "on_ground": on_ground,
            }
        )

    if not path_points:
        return None

    start_ts = payload.get("startTime") or path_points[0]["timestamp"]
    end_ts = payload.get("endTime") or path_points[-1]["timestamp"]
    data = {
        "icao24": payload.get("icao24", icao24),
        "callsign": payload.get("callsign"),
        "start_time": datetime.fromtimestamp(int(start_ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"),
        "end_time": datetime.fromtimestamp(int(end_ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ"),
        "path": path_points,
    }

    TRACK_CACHE[icao24] = {"ts": now, "data": data}
    return data

def get_aircraft_nearby(lat, lon, radius_nm, *, timeout: float = 6.0):
    delta = radius_nm * 0.01667
    lamin, lamax = lat - delta, lat + delta
    lomin, lomax = lon - delta, lon + delta
    params = {
        "lamin": lamin,
        "lomin": lomin,
        "lamax": lamax,
        "lomax": lomax,
    }
    try:
        resp = flight_utils.opensky_request("/states/all", params=params, timeout=timeout)
        return resp.json().get("states", [])
    except Exception as e:
        print(f"[ERROR] OpenSky API failed: {e}")
        raise

def background_updater():
    global flight_data
    lat, lon = detect_location()
    if lat == 0.0 and lon == 0.0:
        lat, lon = LAT, LON

    # Sync the shared config so downstream utilities compute distances correctly.
    flight_utils.CFG["location"]["latitude"] = lat
    flight_utils.CFG["location"]["longitude"] = lon

    global NEXT_STATE_ATTEMPT
    while True:
        current_radius = get_radius_nm()
        now = time.time()
        if now < NEXT_STATE_ATTEMPT:
            wait = max(0.0, NEXT_STATE_ATTEMPT - now)
            time.sleep(wait)
            continue

        try:
            aircraft = get_aircraft_nearby(lat, lon, current_radius)
            NEXT_STATE_ATTEMPT = now + INTERVAL_SEC
            flight_data.pop("errors", None)
        except RuntimeError as exc:
            flight_data["text"] = str(exc)
            flight_data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            flight_data.setdefault("errors", {})["opensky"] = str(exc)
            if "rate limit" in str(exc).lower():
                NEXT_STATE_ATTEMPT = time.time() + 60
            else:
                NEXT_STATE_ATTEMPT = time.time() + INTERVAL_SEC * 2
            time.sleep(INTERVAL_SEC)
            continue
        except Exception as exc:
            flight_data["text"] = f"OpenSky lookup failed: {exc}"
            flight_data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            flight_data.setdefault("errors", {})["opensky"] = str(exc)
            NEXT_STATE_ATTEMPT = time.time() + INTERVAL_SEC * 2
            time.sleep(INTERVAL_SEC)
            continue
        summaries = []
        entries = []
        if aircraft:
            for ac in aircraft[:10]:
                result = compose_flight_record(ac)
                if not result:
                    continue
                row, log_line = result
                print(log_line)
                entry = _build_entry(row)

                summary = (
                    f"{entry['callsign']} | {entry['airline']} | {entry['origin']} -> {entry['destination']} | "
                    f"{entry['aircraft_name']} | Alt {entry['altitude']}"
                )
                summaries.append(summary)
                entries.append(entry)

        if summaries:
            text = "   |   ".join(summaries)
        else:
            timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
            text = f"[{timestamp}] No detailed aircraft data received."
        flight_data["text"] = text
        flight_data["entries"] = entries
        flight_data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        loc_name = _reverse_geocode(lat, lon)
        flight_data["location"] = {"latitude": lat, "longitude": lon, "radius_nm": current_radius, "name": loc_name}
        time.sleep(INTERVAL_SEC)


def _produce_snapshot(lat: float, lon: float, radius_nm: float) -> dict:
    """Compute a one-off snapshot for a specific location and radius."""
    # Use a small cache to avoid repeated upstream calls within a short window
    key = f"{round(lat,3):.3f},{round(lon,3):.3f}:{int(round(radius_nm))}"
    now_ts = time.time()
    cached = SNAPSHOT_CACHE.get(key)
    if cached and now_ts - cached[0] < SNAPSHOT_TTL:
        return dict(cached[1])

    try:
        aircraft = get_aircraft_nearby(lat, lon, radius_nm, timeout=6.0)
    except Exception as exc:
        result = {
            "text": f"OpenSky lookup failed: {exc}",
            "entries": [],
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": {"latitude": lat, "longitude": lon, "radius_nm": radius_nm, "name": _reverse_geocode(lat, lon)},
            "errors": {"opensky": str(exc)},
        }
        SNAPSHOT_CACHE[key] = (now_ts, result)
        return result

    summaries: list[str] = []
    entries: list[dict] = []
    if aircraft:
        for ac in aircraft[:10]:
            result = compose_flight_record(ac, base_lat=lat, base_lon=lon)
            if not result:
                continue
            row, _ = result
            entry = _build_entry(row)
            summary = (
                f"{entry['callsign']} | {entry['airline']} | {entry['origin']} -> {entry['destination']} | "
                f"{entry['aircraft_name']} | Alt {entry['altitude']}"
            )
            summaries.append(summary)
            entries.append(entry)

    if summaries:
        text = "   |   ".join(summaries)
    else:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        text = f"[{timestamp}] No detailed aircraft data received."

    result = {
        "text": text,
        "entries": entries,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "location": {"latitude": lat, "longitude": lon, "radius_nm": radius_nm, "name": _reverse_geocode(lat, lon)},
    }
    SNAPSHOT_CACHE[key] = (now_ts, result)
    return result

# ───────────────────────────────────────────────
# FLASK APP
# ───────────────────────────────────────────────
app = Flask(
    __name__,
    static_folder=str(BASE_DIR / "static"),
    static_url_path="/static",
)

# Immutable build/version marker for cache-busting and diagnostics
BUILD_VERSION = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

@app.after_request
def add_no_cache_headers(resp):
    path = request.path or "/"
    if not path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    resp.headers["X-AirTrack-Version"] = BUILD_VERSION
    return resp

@app.before_request
def restrict_remote_addr():
    remote = request.remote_addr if request else None
    if not remote:
        return
    try:
        ip_obj = ipaddress.ip_address(remote)
    except ValueError:
        abort(403)
    if ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local:
        return
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped and (mapped.is_private or mapped.is_loopback):
        return
    abort(403)

HTML_PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>AirTrack · Nearby Flights</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Cache-Control" content="no-store, max-age=0" />
  <meta name="airtrack-version" content="{{BUILD_VERSION}}" />
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="">
  <style>
    :root {
      color-scheme: dark;
      --bg-outer: #040816;
      --bg-inner: #0c1733;
      --bg-highlight: rgba(37, 99, 235, 0.16);
      --surface: rgba(12, 23, 51, 0.78);
      --surface-strong: rgba(24, 36, 66, 0.92);
      --surface-muted: rgba(148, 163, 184, 0.14);
      --text-main: #f8fafc;
      --text-muted: #94a3b8;
      --text-soft: rgba(148, 163, 184, 0.75);
      --accent-blue: #3b82f6;
      --accent-blue-soft: rgba(59, 130, 246, 0.4);
      --accent-red: #ef4444;
      --accent-gradient: linear-gradient(135deg, rgba(59, 130, 246, 0.95), rgba(239, 68, 68, 0.88));
      --card-border: rgba(59, 130, 246, 0.32);
      --shadow-lg: 0 32px 64px rgba(2, 6, 23, 0.55);
      --shadow-soft: 0 18px 36px rgba(15, 23, 42, 0.45);
      font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
    }

    * {
      box-sizing: border-box;
    }

    body {
      margin: 0;
      min-height: 100vh;
      color: var(--text-main);
      background:
        radial-gradient(circle at 15% 15%, rgba(59, 130, 246, 0.28), transparent 55%),
        radial-gradient(circle at 85% 85%, rgba(239, 68, 68, 0.25), transparent 50%),
        linear-gradient(140deg, var(--bg-inner) 0%, var(--bg-outer) 100%);
      display: flex;
      flex-direction: column;
      padding-bottom: 2rem;
    }

    a {
      color: inherit;
    }

    .visually-hidden {
      position: absolute;
      width: 1px;
      height: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }

    header {
      padding: clamp(3rem, 6vw, 4.5rem) clamp(1.5rem, 5vw, 3.5rem) 2rem;
      text-align: center;
      position: relative;
      display: grid;
      gap: 2rem;
      justify-items: center;
    }

    .brand {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 1rem;
    }

    .brand-wordmark {
      width: min(520px, 80vw);
      height: auto;
      filter: drop-shadow(0 18px 28px rgba(15, 23, 42, 0.4));
    }

    .brand-badge {
      width: 72px;
      height: 72px;
    }

    .subhead {
      margin: 0;
      max-width: 640px;
      font-size: 1.1rem;
      letter-spacing: 0.06em;
      color: var(--text-soft);
      line-height: 1.6;
    }

    .status-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: center;
      gap: 1rem 1.5rem;
      padding: 1rem 1.6rem;
      border-radius: 999px;
      border: 1px solid var(--card-border);
      background: rgba(12, 23, 51, 0.6);
      box-shadow: var(--shadow-soft);
      backdrop-filter: blur(18px);
    }

    .status-bar span {
      display: inline-flex;
      align-items: center;
      gap: 0.4rem;
      color: var(--text-soft);
      font-weight: 500;
      letter-spacing: 0.05em;
    }

    .status-bar strong {
      color: var(--text-main);
      font-weight: 600;
    }

    .radius-control {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      gap: 0.35rem;
      min-width: clamp(160px, 20vw, 220px);
    }

    .radius-control label {
      font-size: 0.78rem;
      text-transform: uppercase;
      letter-spacing: 0.12em;
      color: var(--text-muted);
      display: flex;
      align-items: center;
      gap: 0.4rem;
    }

    #radius-value {
      color: var(--text-main);
      letter-spacing: 0.08em;
    }

    #radius-slider {
      width: 100%;
      appearance: none;
      height: 6px;
      border-radius: 999px;
      background: var(--surface-muted);
      outline: none;
      cursor: pointer;
    }

    #radius-slider::-webkit-slider-thumb {
      appearance: none;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      background: var(--accent-gradient);
      box-shadow: 0 6px 12px rgba(59, 130, 246, 0.35);
      transition: transform 160ms ease;
    }

    #radius-slider::-moz-range-thumb {
      width: 18px;
      height: 18px;
      border-radius: 50%;
      border: none;
      background: var(--accent-gradient);
      box-shadow: 0 6px 12px rgba(59, 130, 246, 0.35);
      transition: transform 160ms ease;
    }

    #radius-slider::-webkit-slider-thumb:hover,
    #radius-slider::-moz-range-thumb:hover {
      transform: scale(1.08);
    }

    .status-bar button {
      border: none;
      color: var(--text-main);
      border-radius: 999px;
      padding: 0.55rem 1.4rem;
      font-size: 0.95rem;
      letter-spacing: 0.08em;
      cursor: pointer;
      background: var(--accent-gradient);
      box-shadow: 0 12px 24px rgba(59, 130, 246, 0.25);
      transition: transform 180ms ease, box-shadow 180ms ease;
    }

    .status-bar button:hover,
    .status-bar button:focus-visible {
      transform: translateY(-1px);
      box-shadow: 0 16px 32px rgba(59, 130, 246, 0.35);
      outline: none;
    }

    main {
      flex: 1;
      display: flex;
      justify-content: center;
      padding: 0 clamp(1rem, 6vw, 4rem) 4rem;
    }

    #flight-board {
      width: min(1080px, 100%);
      display: grid;
      gap: 1.8rem;
    }

    .card {
      position: relative;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 1.2rem 2.2rem;
      padding: 1.8rem clamp(1.4rem, 4vw, 2.4rem);
      border-radius: 28px;
      background: var(--surface);
      border: 1px solid var(--card-border);
      box-shadow: var(--shadow-lg);
      backdrop-filter: blur(22px);
      transition: transform 220ms ease, border-color 220ms ease;
      cursor: pointer;
    }

    .card::after {
      content: "";
      position: absolute;
      inset: 0;
      border-radius: inherit;
      border: 1px solid transparent;
      background: linear-gradient(135deg, rgba(59, 130, 246, 0.35), rgba(239, 68, 68, 0.25)) border-box;
      mask: linear-gradient(#fff 0 0) padding-box, linear-gradient(#fff 0 0);
      mask-composite: exclude;
      opacity: 0;
      transition: opacity 220ms ease;
    }

    .card:hover,
    .card:focus-visible {
      transform: translateY(-4px);
      border-color: rgba(148, 163, 184, 0.45);
      outline: none;
    }

    .card:hover::after,
    .card:focus-visible::after {
      opacity: 1;
    }

    .card .title {
      grid-column: 1 / -1;
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 1rem;
    }

    .callsign {
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: 0.12em;
      text-transform: uppercase;
    }

    .airline {
      color: var(--accent-blue);
      font-weight: 600;
      font-size: 1rem;
      letter-spacing: 0.12em;
      text-transform: uppercase;
    }

    .route {
      font-size: 1.1rem;
      letter-spacing: 0.05em;
    }

    .meta {
      color: var(--text-soft);
      font-size: 0.95rem;
      letter-spacing: 0.05em;
      display: flex;
      flex-wrap: wrap;
      gap: 0.6rem 1rem;
    }

    .timeline {
      grid-column: 1 / -1;
      display: grid;
      gap: 0.8rem;
    }

    .timeline-bar {
      position: relative;
      height: 8px;
      border-radius: 999px;
      background: var(--surface-muted);
      overflow: hidden;
    }

    .timeline-progress {
      height: 100%;
      border-radius: inherit;
      background: var(--accent-gradient);
      transition: width 320ms ease;
    }

    .timeline-labels {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 1rem;
      font-size: 0.85rem;
      color: var(--text-muted);
      letter-spacing: 0.06em;
      text-transform: uppercase;
    }

    .timeline-duration {
      color: var(--text-main);
      font-weight: 600;
      letter-spacing: 0.08em;
    }

    .timeline-summary {
      font-size: 0.88rem;
      letter-spacing: 0.05em;
      color: var(--text-muted);
    }

    .chip {
      display: inline-block;
      background: var(--surface-muted);
      color: var(--text-soft);
      border: 1px solid var(--card-border);
      padding: 0.25rem 0.6rem;
      border-radius: 999px;
      font-size: 0.85rem;
      letter-spacing: 0.04em;
    }

    .badge-private {
      margin-left: 0.5rem;
      background: rgba(239, 68, 68, 0.18);
      border: 1px solid rgba(239, 68, 68, 0.45);
      color: #fecaca;
      padding: 0.2rem 0.5rem;
      border-radius: 999px;
      font-size: 0.75rem;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }

    .leaflet-div-icon {
      background: transparent;
      border: none;
      pointer-events: none;
    }

    .plane-icon-shell,
    .plane-marker {
      pointer-events: none;
    }

    .plane-marker {
      width: var(--plane-size, 36px);
      height: calc(var(--plane-size, 36px) * 1.05);
      position: relative;
      transform-origin: 50% 60%;
    }

    .plane-marker .plane-shadow {
      position: absolute;
      inset: auto 5% -18% 5%;
      height: calc(var(--plane-size, 36px) * 0.22);
      background: radial-gradient(circle, rgba(15, 23, 42, 0.35) 0%, transparent 70%);
      filter: blur(2px);
    }

    .plane-marker .plane-body {
      position: absolute;
      top: 8%;
      left: 50%;
      transform: translateX(-50%);
      width: calc(var(--plane-size, 36px) * 0.32);
      height: calc(var(--plane-size, 36px) * 0.74);
      border-radius: 48% 48% 24% 24%;
      background: var(--plane-gradient, var(--accent-gradient));
      box-shadow: 0 0 18px rgba(59, 130, 246, 0.3);
    }

    .plane-marker .plane-body::after {
      content: '';
      position: absolute;
      inset: 10% 22% auto 22%;
      height: 58%;
      border-radius: 50% 50% 35% 35%;
      background: rgba(248, 250, 252, 0.85);
      box-shadow: 0 0 12px rgba(248, 250, 252, 0.32);
    }

    .plane-marker .plane-wing {
      position: absolute;
      top: 46%;
      left: 50%;
      transform: translate(-50%, -50%);
      width: calc(var(--plane-size, 36px) * 1.1);
      height: calc(var(--plane-size, 36px) * 0.32);
      background: var(--plane-gradient, var(--accent-gradient));
      border-radius: 52% 52% 12% 12%;
      box-shadow: 0 8px 18px rgba(59, 130, 246, 0.28);
    }

    .plane-marker .plane-tail {
      position: absolute;
      top: 18%;
      left: 50%;
      transform: translate(-50%, -50%);
      width: calc(var(--plane-size, 36px) * 0.52);
      height: calc(var(--plane-size, 36px) * 0.18);
      background: var(--plane-gradient, var(--accent-gradient));
      border-radius: 60% 60% 15% 15%;
      box-shadow: 0 6px 14px rgba(59, 130, 246, 0.26);
    }

    .plane-prop { --plane-gradient: linear-gradient(135deg, #60a5fa, #2563eb); }
    .plane-regional { --plane-gradient: linear-gradient(135deg, #3b82f6, #1d4ed8); }
    .plane-narrow { --plane-gradient: linear-gradient(135deg, #2563eb, #7c3aed); }
    .plane-wide { --plane-gradient: linear-gradient(135deg, #ef4444, #be123c); }

    #empty-state {
      margin: 4rem auto;
      padding: 2.8rem;
      width: min(560px, 92%);
      text-align: center;
      border-radius: 32px;
      border: 1px dashed rgba(148, 163, 184, 0.45);
      background: rgba(15, 23, 42, 0.6);
      color: var(--text-soft);
      letter-spacing: 0.07em;
      box-shadow: var(--shadow-soft);
    }

    footer {
      padding: 2.2rem 1.5rem;
      text-align: center;
      font-size: 0.88rem;
      color: var(--text-soft);
      letter-spacing: 0.08em;
    }

    #map-modal {
      position: fixed;
      inset: 0;
      background: rgba(4, 8, 22, 0.78);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 30;
      padding: 2rem;
      backdrop-filter: blur(12px);
    }

    #map-modal.active {
      display: flex;
    }

    .map-shell {
      position: relative;
      width: min(900px, 95vw);
      background: var(--surface-strong);
      border-radius: 28px;
      border: 1px solid var(--card-border);
      padding: 1.6rem;
      display: grid;
      gap: 1rem;
      box-shadow: var(--shadow-lg);
    }

    #map {
      width: 100%;
      height: min(72vh, 560px);
      border-radius: 20px;
      overflow: hidden;
    }

    #map-close {
      position: absolute;
      top: 1.2rem;
      right: 1.2rem;
      width: 40px;
      height: 40px;
      border-radius: 50%;
      border: 1px solid rgba(148, 163, 184, 0.35);
      background: rgba(8, 16, 36, 0.6);
      color: var(--text-main);
      font-size: 1.5rem;
      cursor: pointer;
      display: grid;
      place-items: center;
      transition: background 180ms ease, transform 180ms ease;
    }

    #map-close:hover,
    #map-close:focus-visible {
      background: var(--accent-blue-soft);
      transform: translateY(-2px);
      outline: none;
    }

    #map-status {
      font-size: 0.9rem;
      color: var(--text-muted);
      letter-spacing: 0.05em;
    }

    .leaflet-container {
      font-family: 'Inter', 'Segoe UI', system-ui, sans-serif;
    }

    @media (max-width: 720px) {
      header {
        padding-bottom: 1.5rem;
      }

      .brand-badge {
        display: none;
      }

      .status-bar {
        flex-direction: column;
        border-radius: 28px;
        width: 100%;
      }

      .radius-control {
        width: 100%;
        min-width: 0;
      }

      .card {
        grid-template-columns: 1fr;
        padding: 1.4rem 1.6rem;
      }

      .card .title {
        flex-direction: column;
        align-items: flex-start;
        gap: 0.4rem;
      }

      #map-modal {
        padding: 1rem;
      }

      .map-shell {
        padding: 1.1rem;
        gap: 0.8rem;
      }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <img src="/static/logo/airtrack-wordmark.svg" alt="AirTrack Nearby Flights" class="brand-wordmark">
      <img src="/static/logo/airtrack-badge.svg" alt="AirTrack emblem" class="brand-badge">
    </div>
    <h1 class="visually-hidden">AirTrack Nearby Flights</h1>
    
    <div class="status-bar">
      <span>📍 <strong id="places">Locating…</strong> <small id="loc-status" style="color: var(--text-soft);"></small></span>
      <span>🕒 <strong>Updated</strong>&nbsp;<strong id="last-updated">—</strong></span>
      <div class="radius-control">
        <label for="radius-slider">Radius <strong id="radius-value">5 NM</strong></label>
        <input type="range" id="radius-slider" min="1" max="25" step="1" value="5" />
      </div>
      <div style="display:flex; gap:0.6rem; align-items:center;">
        <button id="audio-toggle">Enable Cabin Chime</button>
        <button id="loc-enable" title="Use precise device location">Use Precise Location</button>
        <button id="private-toggle" title="Toggle private flights">Hide Private</button>
      </div>
    </div>
  </header>

  <audio id="cabin-chime" src="/static/audio/cabin-chime.mp3" preload="auto"></audio>

  <main>
    <div id="flight-board"></div>
  </main>

  

  <div id="map-modal" role="dialog" aria-modal="true" aria-labelledby="map-status">
    <div class="map-shell">
      <button id="map-close" aria-label="Close map">×</button>
      <div id="map"></div>
      <div id="map-status"></div>
    </div>
  </div>

  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
  <script>
    // Build version injected for debugging
    const AIRTRACK_VERSION = "{{BUILD_VERSION}}";
    const board = document.getElementById('flight-board');
    const updated = document.getElementById('last-updated');
    const places = document.getElementById('places');
    const audioToggle = document.getElementById('audio-toggle');
    const chimeAudio = document.getElementById('cabin-chime');
    const mapModal = document.getElementById('map-modal');
    const mapClose = document.getElementById('map-close');
    const mapStatus = document.getElementById('map-status');
    const radiusSlider = document.getElementById('radius-slider');
    const radiusValue = document.getElementById('radius-value');
    const locEnableBtn = document.getElementById('loc-enable');
    const locStatus = document.getElementById('loc-status');
    const privateToggle = document.getElementById('private-toggle');
    const MIN_RADIUS = 1;
    const MAX_RADIUS = 25;
    const REFRESH_MS = 5000; // flight data refresh cadence
    const OFFSET_MS = 2000;  // delay after location update before fetching data

    let leafletMap = null;
    let trackLayer = null;
    let trackMarker = null;

    let lastFlightSignatures = new Set();
    let audioEnabled = false;
    let audioUnlocked = false;
    let activeTrack = null;
    let radiusUpdateTimeout = null;
    let lastRadiusSent = null;
    let isAdjustingRadius = false;
    let showPrivate = true;

    // Client geolocation state
    let userLocation = null; // { latitude, longitude, ts }
    let geoPermission = null; // 'granted' | 'prompt' | 'denied' | null
    let geoWatchId = null;

    function updateLocationUI() {
      if (!locEnableBtn || !locStatus) return;
      if (userLocation) {
        locStatus.textContent = '';
        locEnableBtn.textContent = 'Refresh Location';
        locEnableBtn.style.opacity = '0.9';
        return;
      }
      if (geoPermission === 'denied') {
        locStatus.textContent = ' · Location blocked — enable in browser site settings';
        locEnableBtn.textContent = 'Try Again';
        locEnableBtn.style.opacity = '0.9';
      } else if (geoPermission === 'prompt' || geoPermission === null) {
        locStatus.textContent = '';
        locEnableBtn.textContent = 'Use Precise Location';
        locEnableBtn.style.opacity = '1';
      } else {
        locStatus.textContent = '';
        locEnableBtn.textContent = 'Use Precise Location';
      }
    }

    // Periodic single-shot geolocation refresh used to keep device location
    // in sync with flight data polling cadence.
    function refreshLocationOnce() {
      return new Promise((resolve) => {
        if (!('geolocation' in navigator)) { resolve(false); return; }
        navigator.geolocation.getCurrentPosition(
          (pos) => {
            const { latitude, longitude } = pos.coords || {};
            if (typeof latitude !== 'number' || typeof longitude !== 'number') { resolve(false); return; }
            userLocation = { latitude, longitude, ts: Date.now() };
            try { localStorage.setItem('airtrack_location', JSON.stringify(userLocation)); } catch (_) {}
            // Opportunistically persist so server snapshots work without query params
            try {
              fetch('/api/user/location', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ latitude, longitude }), credentials: 'include',
              }).catch(() => {});
            } catch (_) {}
            resolve(true);
          },
          () => resolve(false),
          { enableHighAccuracy: true, timeout: 8000, maximumAge: 5000 }
        );
      });
    }

    async function fetchIpApproxLocation() {
      try {
        const res = await fetch('https://ipapi.co/json');
        if (!res.ok) return false;
        const data = await res.json();
        const lat = Number(data.latitude);
        const lon = Number(data.longitude);
        if (!Number.isFinite(lat) || !Number.isFinite(lon)) return false;
        userLocation = { latitude: lat, longitude: lon, ts: Date.now() };
        try { localStorage.setItem('airtrack_location', JSON.stringify(userLocation)); } catch (_) {}
        try {
          fetch('/api/user/location', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ latitude: lat, longitude: lon }), credentials: 'include',
          }).catch(() => {});
        } catch (_) {}
        return true;
      } catch (_) {
        return false;
      }
    }

    async function initGeolocation() {
      const isLocalhost = location.hostname === 'localhost' || location.hostname === '127.0.0.1' || location.hostname === '::1';
      const isSecure = (window.isSecureContext === true) || isLocalhost;
      try {
        const cached = localStorage.getItem('airtrack_location');
        if (cached) {
          try { userLocation = JSON.parse(cached); } catch (_) { userLocation = null; }
        }
      } catch (_) {}

      if (!('geolocation' in navigator)) {
        geoPermission = 'denied';
        updateLocationUI();
        return;
      }
      if (!isSecure) {
        // Chrome blocks precise location on insecure origins; make it explicit in UI
        geoPermission = 'denied';
        if (locStatus) {
          locStatus.textContent = ' · Precise location requires HTTPS or localhost';
        }
        if (locEnableBtn) {
          locEnableBtn.disabled = true;
          locEnableBtn.title = 'Enable HTTPS to allow precise location';
        }
      }
      if (navigator.permissions && navigator.permissions.query) {
        try {
          const status = await navigator.permissions.query({ name: 'geolocation' });
          geoPermission = status.state;
          status.onchange = () => { geoPermission = status.state; updateLocationUI(); };
        } catch (_) {
          geoPermission = null;
        }
      }
      updateLocationUI();
    }

    function requestPreciseLocation() {
      const isLocalhost = location.hostname === 'localhost' || location.hostname === '127.0.0.1' || location.hostname === '::1';
      const isSecure = (window.isSecureContext === true) || isLocalhost;
      if (!isSecure) {
        if (locStatus) {
          locStatus.textContent = ' · Precise location requires HTTPS or localhost';
        }
        return;
      }
      if (!('geolocation' in navigator)) return;
      navigator.geolocation.getCurrentPosition(
        (pos) => {
          const { latitude, longitude } = pos.coords || {};
          if (typeof latitude !== 'number' || typeof longitude !== 'number') return;
          userLocation = { latitude, longitude, ts: Date.now() };
          try { localStorage.setItem('airtrack_location', JSON.stringify(userLocation)); } catch (_) {}
          fetch('/api/user/location', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ latitude, longitude }),
            credentials: 'include',
          }).catch(() => {});
          // Refresh immediately to reflect personalized results
          fetchData();
          updateLocationUI();
        },
        (err) => {
          console.warn('Geolocation denied or unavailable', err && err.message);
          updateLocationUI();
        },
        { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 }
      );
    }

    function scheduleRefreshLoop() {
      async function tick() {
        let didUpdate = false;
        try {
          didUpdate = await refreshLocationOnce();
        } catch (_) { didUpdate = false; }
        if (!didUpdate && !userLocation) {
          // Try approximate IP location once if nothing cached
          try { await fetchIpApproxLocation(); } catch (_) {}
        }
        const delay = didUpdate ? OFFSET_MS : 0;
        setTimeout(fetchData, delay);
      }
      // Kick off immediately, then follow cadence
      tick();
      setInterval(tick, REFRESH_MS);
    }

    function setRadiusDisplay(value) {
      if (radiusValue) {
        radiusValue.textContent = `${Math.round(value)} NM`;
      }
    }

    function scheduleRadiusUpdate(value) {
      const numeric = Math.round(Math.max(MIN_RADIUS, Math.min(MAX_RADIUS, Number(value) || MIN_RADIUS)));
      if (radiusUpdateTimeout) {
        clearTimeout(radiusUpdateTimeout);
      }
      // Debounce rapid slider changes; trigger a data refresh with the new radius
      radiusUpdateTimeout = setTimeout(() => {
        if (lastRadiusSent !== numeric) {
          lastRadiusSent = numeric;
        }
        // Kick a near-immediate refresh so next update reflects the new radius
        setTimeout(fetchData, 120);
      }, isAdjustingRadius ? 200 : 60);
    }

    if (radiusSlider) {
      setRadiusDisplay(radiusSlider.value || MIN_RADIUS);
      lastRadiusSent = Number(radiusSlider.value) || MIN_RADIUS;

      const commitRadius = () => {
        isAdjustingRadius = false;
        scheduleRadiusUpdate(Number(radiusSlider.value));
      };

      radiusSlider.addEventListener('pointerdown', () => {
        isAdjustingRadius = true;
      });

      radiusSlider.addEventListener('pointerup', commitRadius);
      radiusSlider.addEventListener('mouseup', commitRadius);
      radiusSlider.addEventListener('touchend', commitRadius, { passive: true });

      radiusSlider.addEventListener('keyup', () => {
        scheduleRadiusUpdate(Number(radiusSlider.value));
      });

      radiusSlider.addEventListener('change', () => {
        scheduleRadiusUpdate(Number(radiusSlider.value));
      });

      radiusSlider.addEventListener('input', () => {
        const value = Number(radiusSlider.value);
        setRadiusDisplay(value);
        if (!isAdjustingRadius) {
          scheduleRadiusUpdate(value);
        }
      });
    }

    function renderEntry(entry) {
      const card = document.createElement('article');
      card.className = 'card';

      const title = document.createElement('div');
      title.className = 'title';

      const callsign = document.createElement('span');
      callsign.className = 'callsign';
      callsign.textContent = entry.callsign || 'UNKNOWN';

      const airline = document.createElement('span');
      airline.className = 'airline';
      const airlineParts = [];
      const label = entry.airline_label || entry.airline;
      if (label && label !== 'N/A') airlineParts.push(label);
      if (entry.flight_number) airlineParts.push(entry.flight_number);
      airline.textContent = airlineParts.length ? airlineParts.join(' · ') : 'N/A';
      if (entry.privacy === 'private') {
        const badge = document.createElement('span');
        badge.className = 'badge-private';
        badge.textContent = (entry.privacy_label || 'Private');
        airline.appendChild(badge);
      }

      title.append(callsign, airline);

      const route = document.createElement('div');
      route.className = 'route';
      route.textContent = `${entry.origin} → ${entry.destination}`;

      const meta = document.createElement('div');
      meta.className = 'meta';
      const chips = [];
      if (entry.aircraft_name) chips.push(entry.aircraft_name);
      else if (entry.aircraft_type) chips.push(entry.aircraft_type);
      if (entry.registration) chips.push(`Reg ${entry.registration}`);
      if (entry.aircraft_code) chips.push(`Type ${entry.aircraft_code}`);
      if (entry.altitude) chips.push(`Alt ${entry.altitude}`);
      if (entry.velocity) chips.push(`GS ${entry.velocity}`);
      if (entry.distance_nm && entry.direction) chips.push(`${entry.distance_nm} ${entry.direction}`);
      chips.filter(Boolean).forEach((text) => {
        const span = document.createElement('span');
        span.className = 'chip';
        span.textContent = text;
        meta.appendChild(span);
      });

      card.append(title, route, meta);

      if (entry.timeline) {
        const timeline = document.createElement('div');
        timeline.className = 'timeline';
        const { progress, status, departure_label, arrival_label, elapsed_label, remaining_label, total_label, countdown_label } = entry.timeline;

        if (Number.isFinite(progress)) {
          const bar = document.createElement('div');
          bar.className = 'timeline-bar';
          const fill = document.createElement('div');
          fill.className = 'timeline-progress';
          const clamped = Math.max(6, Math.min(100, progress));
          fill.style.width = `${clamped}%`;
          bar.appendChild(fill);
          timeline.appendChild(bar);
        }

        const labels = document.createElement('div');
        labels.className = 'timeline-labels';

        const left = document.createElement('span');
        left.textContent = departure_label ? `Dep ${departure_label}` : 'Dep —';

        const center = document.createElement('span');
        center.className = 'timeline-duration';
        const centerParts = [];
        if (status === 'scheduled' && countdown_label) {
          centerParts.push(`Departs in ${countdown_label}`);
          if (total_label) centerParts.push(`Flight ${total_label}`);
        } else if (status === 'arrived') {
          if (elapsed_label) centerParts.push(`Elapsed ${elapsed_label}`);
          if (total_label) centerParts.push(`Flight ${total_label}`);
        } else if (status === 'enroute') {
          if (elapsed_label) centerParts.push(`En route ${elapsed_label}`);
          if (remaining_label) centerParts.push(`${remaining_label} left`);
          else if (total_label) centerParts.push(`Flight ${total_label}`);
        }
        center.textContent = centerParts.join(' · ') || (status ? status.charAt(0).toUpperCase() + status.slice(1) : '—');

        const right = document.createElement('span');
        right.textContent = arrival_label ? `Arr ${arrival_label}` : 'Arr —';

        labels.append(left, center, right);
        timeline.appendChild(labels);

        const summary = document.createElement('div');
        summary.className = 'timeline-summary';
        const summaryParts = [];
        summaryParts.push(total_label ? `Flight ${total_label}` : 'Flight duration —');
        if (status === 'scheduled' && countdown_label) {
          summaryParts.push(`Departs in ${countdown_label}`);
        }
        if (status === 'enroute' && remaining_label) {
          summaryParts.push(`${remaining_label} remaining`);
        }
        summary.textContent = summaryParts.join(' · ');
        timeline.appendChild(summary);

        card.appendChild(timeline);
      }

      return card;
    }

    function categorizeAircraft(entry) {
      const code = (entry.aircraft_code || '').toUpperCase();
      const name = (entry.aircraft_name || entry.aircraft_type || '').toUpperCase();
      const fingerprint = `${code} ${name}`;

      if (/(A3[3-5]\d|A380|747|777|787|A35|A34|B77|B78|B74|MD-11|DC-10|IL-96|A310|A340)/.test(fingerprint)) {
        return { category: 'plane-wide', size: 60 };
      }
      if (/(737|B73|A32\d|A220|MAX|757|TU-204|C919|MC-21)/.test(fingerprint)) {
        return { category: 'plane-narrow', size: 46 };
      }
      if (/(E17|E18|E19|ERJ|CRJ|ATR|DASH|DH8|EMB|SUPERJET|ARJ|F100|F70|RJ85|RJ1|BAE 146)/.test(fingerprint)) {
        return { category: 'plane-regional', size: 36 };
      }
      return { category: 'plane-prop', size: 28 };
    }

    function buildPlaneIcon(entry) {
      const { category, size } = categorizeAircraft(entry);
      const rawHeading = Number.isFinite(entry.heading) ? entry.heading : Number(entry.heading) || 0;
      const heading = ((rawHeading % 360) + 360) % 360;
      const html = `
        <div class="plane-marker ${category}" style="--plane-size:${size}px; transform: rotate(${heading}deg);">
          <span class="plane-shadow"></span>
          <span class="plane-body"></span>
          <span class="plane-wing"></span>
          <span class="plane-tail"></span>
        </div>
      `;
      const height = size * 1.05;
      return L.divIcon({
        className: 'plane-icon-shell',
        html,
        iconSize: [size, height],
        iconAnchor: [size / 2, height * 0.58],
        popupAnchor: [0, -height * 0.5],
      });
    }

    function updateLiveMarker(entry) {
      if (!leafletMap || !activeTrack || !trackMarker || typeof entry.latitude !== 'number' || typeof entry.longitude !== 'number') {
        return;
      }

      const point = L.latLng(entry.latitude, entry.longitude);
      trackMarker.setLatLng(point);
      trackMarker.setIcon(buildPlaneIcon(entry));

      if (trackLayer && typeof trackLayer.addLatLng === 'function') {
        let latlngs = trackLayer.getLatLngs();
        let lastPoint = null;

        if (Array.isArray(latlngs) && latlngs.length) {
          if (Array.isArray(latlngs[0])) {
            const segment = latlngs[latlngs.length - 1];
            if (segment && segment.length) {
              lastPoint = L.latLng(segment[segment.length - 1]);
            }
          } else {
            lastPoint = L.latLng(latlngs[latlngs.length - 1]);
          }
        }

        if (!lastPoint || lastPoint.distanceTo(point) > 150) {
          trackLayer.addLatLng(point);
        } else {
          if (Array.isArray(latlngs[0])) {
            const segment = latlngs[latlngs.length - 1];
            segment[segment.length - 1] = point;
          } else {
            latlngs[latlngs.length - 1] = point;
          }
          trackLayer.setLatLngs(latlngs);
        }
      }

      if (activeTrack.statusText && mapStatus) {
        mapStatus.textContent = `${activeTrack.statusText} · Live ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
      }
    }

    function playCabinChime() {
      if (!audioEnabled || !chimeAudio) return;
      try {
        chimeAudio.currentTime = 0;
        const attempt = chimeAudio.play();
        if (attempt && typeof attempt.then === 'function') {
          attempt.then(() => { audioUnlocked = true; }).catch((err) => {
            if (err && err.name !== 'AbortError') {
              console.warn('Cabin chime blocked:', err);
            }
          });
        } else {
          audioUnlocked = true;
        }
      } catch (error) {
        console.warn('Cabin chime failed to play:', error);
      }
    }

    audioToggle.addEventListener('click', () => {
      audioEnabled = !audioEnabled;
      audioToggle.textContent = audioEnabled ? 'Cabin Chime Enabled' : 'Enable Cabin Chime';
      audioToggle.style.background = audioEnabled ? 'rgba(56, 189, 248, 0.38)' : 'rgba(56, 189, 248, 0.16)';
      if (audioEnabled && chimeAudio && !audioUnlocked) {
        playCabinChime();
      }
    });

    function ensureMap() {
      if (!leafletMap) {
        leafletMap = L.map('map', { zoomControl: true, attributionControl: true });
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
          attribution: '&copy; OpenStreetMap contributors',
          maxZoom: 19,
        }).addTo(leafletMap);
      }
      return leafletMap;
    }

    function closeMap() {
      if (!mapModal) return;
      mapModal.classList.remove('active');
      mapStatus.textContent = '';
      activeTrack = null;
    }

    if (mapClose) {
      mapClose.addEventListener('click', closeMap);
    }

    if (mapModal) {
      mapModal.addEventListener('click', (event) => {
        if (event.target === mapModal) {
          closeMap();
        }
      });
    }

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && mapModal && mapModal.classList.contains('active')) {
        closeMap();
      }
    });

    function renderTrack(entry) {
      if (!entry || !entry.icao24 || !mapModal) {
        mapStatus.textContent = 'No ICAO24 address available for this aircraft.';
        mapModal.classList.add('active');
        return;
      }

      const map = ensureMap();
      mapModal.classList.add('active');
      mapStatus.textContent = 'Fetching live track…';
      requestAnimationFrame(() => map.invalidateSize());

      if (trackLayer) {
        trackLayer.remove();
        trackLayer = null;
      }
      if (trackMarker) {
        trackMarker.remove();
        trackMarker = null;
      }

      const fallbackToLivePosition = (message) => {
        if (typeof entry.latitude !== 'number' || typeof entry.longitude !== 'number') {
          mapStatus.textContent = message || 'Unable to retrieve track information.';
          activeTrack = null;
          return;
        }

        const point = L.latLng(entry.latitude, entry.longitude);
        trackMarker = L.marker(point, { icon: buildPlaneIcon(entry) }).addTo(map);
        map.setView(point, Math.max(map.getZoom() || 0, 8));

        const statusText = `${entry.callsign || entry.icao24} · Live position (no history)`;
        mapStatus.textContent = message ? `${statusText} · ${message}` : statusText;
        activeTrack = { icao24: entry.icao24, statusText };
      };

      activeTrack = { icao24: entry.icao24, statusText: '' };

      fetch(`/track/${entry.icao24}`)
        .then((res) => {
          if (!res.ok) {
            throw new Error('Track unavailable');
          }
          return res.json();
        })
        .then((data) => {
          if (!data.path || !data.path.length) {
            fallbackToLivePosition('No historical track available.');
            return;
          }

          const latlngs = data.path.map((point) => [point.lat, point.lon]);
          trackLayer = L.polyline(latlngs, {
            color: '#38bdf8',
            weight: 3,
            opacity: 0.85,
          }).addTo(map);

          const latest = latlngs[latlngs.length - 1];
          trackMarker = L.marker(latest, {
            icon: buildPlaneIcon(entry),
          }).addTo(map);

          map.fitBounds(trackLayer.getBounds(), { padding: [24, 24] });

          const statusText = `${entry.callsign || entry.icao24} · ${data.start_time} → ${data.end_time}`;
          mapStatus.textContent = statusText;
          activeTrack.statusText = statusText;
          updateLiveMarker(entry);
        })
        .catch((error) => {
          fallbackToLivePosition(error.message || 'Unable to retrieve track information.');
        });
    }

    async function fetchData() {
      try {
        const selectedRadius = radiusSlider ? Math.round(Math.max(MIN_RADIUS, Math.min(MAX_RADIUS, Number(radiusSlider.value) || MIN_RADIUS))) : undefined;
        const qp = new URLSearchParams();
        if (userLocation && typeof userLocation.latitude === 'number' && typeof userLocation.longitude === 'number') {
          qp.set('lat', String(userLocation.latitude));
          qp.set('lon', String(userLocation.longitude));
        }
        if (selectedRadius) {
          qp.set('radius_nm', String(selectedRadius));
        }
        const qs = qp.toString() ? `?${qp.toString()}` : '';
        const res = await fetch(`/data${qs}`);
        const data = await res.json();

        updated.textContent = data.updated_at
          ? new Date(data.updated_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
          : '—';

        const entryCount = data.entries ? data.entries.length : 0;

        if (data.location && (typeof data.location.name === 'string' || (typeof data.location.latitude === 'number' && typeof data.location.longitude === 'number'))) {
          const placeLabel = (data.location && typeof data.location.name === 'string' && data.location.name.trim()) ? data.location.name.trim() : 'Your area';
          const radiusNm = data.location.radius_nm;
          places.textContent = `${entryCount} active flight${entryCount === 1 ? '' : 's'} · ${placeLabel} · ${radiusNm} NM radius`;

          if (radiusSlider && !isAdjustingRadius && document.activeElement !== radiusSlider) {
            const rounded = Math.round(Math.max(MIN_RADIUS, Math.min(MAX_RADIUS, radiusNm)));
          if (Number(radiusSlider.value) !== rounded) {
            radiusSlider.value = String(rounded);
            setRadiusDisplay(rounded);
          }
          lastRadiusSent = rounded;
          }
        } else {
          places.textContent = `${entryCount} active flight${entryCount === 1 ? '' : 's'}`;
        }

        if (entryCount) {
          const newSet = new Set();
          const newFlights = [];

          board.innerHTML = '';
          const filtered = data.entries.filter((entry) => showPrivate || entry.privacy !== 'private');
          filtered.forEach((entry) => {
            const card = renderEntry(entry);
            board.appendChild(card);

            const signature = entry.icao24
              || (entry.callsign ? `${entry.callsign}|${entry.origin}|${entry.destination}` : `${entry.aircraft_name}|${entry.registration}|${entry.origin}|${entry.destination}`);
            newSet.add(signature);
            if (!lastFlightSignatures.has(signature)) {
              newFlights.push(signature);
            }

            card.dataset.icao24 = entry.icao24 || '';
            card.dataset.callsign = entry.callsign || '';
            card.setAttribute('role', 'button');
            card.tabIndex = 0;
            card.addEventListener('click', (event) => {
              const target = event.target;
              if (target && typeof target.closest === 'function' && target.closest('button')) {
                return;
              }
              renderTrack(entry);
            });
            card.addEventListener('keydown', (event) => {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                renderTrack(entry);
              }
            });
          });

          if (newFlights.length && audioEnabled) {
            playCabinChime();
          }

          lastFlightSignatures = newSet;
          // Update places count to reflect filtered list
          const placeLabel = (data.location && typeof data.location.name === 'string' && data.location.name.trim()) ? data.location.name.trim() : 'Your area';
          const radiusNm = data.location && data.location.radius_nm;
          const filteredCount = filtered.length;
          places.textContent = `${filteredCount} active flight${filteredCount === 1 ? '' : 's'} · ${placeLabel} · ${radiusNm} NM radius`;
        } else {
          const radiusText = data.location && typeof data.location.radius_nm === 'number'
            ? Math.round(data.location.radius_nm)
            : radiusSlider
              ? Number(radiusSlider.value)
              : 'current';
          board.innerHTML = `<div id='empty-state'>No aircraft inside ${radiusText} NM.</div>`;
          lastFlightSignatures.clear();
        }

        if (mapModal && mapModal.classList.contains('active') && activeTrack) {
          const liveEntry = data.entries.find((entry) => entry.icao24 === activeTrack.icao24);
          if (liveEntry) {
            updateLiveMarker(liveEntry);
          } else if (activeTrack.statusText && mapStatus) {
            mapStatus.textContent = `${activeTrack.statusText} · Awaiting position update…`;
          }
        }
      } catch (error) {
        console.error('Failed to refresh flight data', error);
        const radiusText = radiusSlider ? Number(radiusSlider.value) : 'current';
        board.innerHTML = `<div id="empty-state">Unable to reach the flight server. Radius currently set to ${radiusText} NM. Check your network connection and try again.</div>`;
        places.textContent = 'Connection issue';
      }
    }

    initGeolocation();
    // Private flights toggle
    try {
      const savedPref = localStorage.getItem('airtrack_show_private');
      if (savedPref === 'false') showPrivate = false;
    } catch (_) {}
    if (privateToggle) {
      const applyLabel = () => { privateToggle.textContent = showPrivate ? 'Hide Private' : 'Show Private'; };
      applyLabel();
      privateToggle.addEventListener('click', () => {
        showPrivate = !showPrivate;
        try { localStorage.setItem('airtrack_show_private', String(showPrivate)); } catch (_) {}
        applyLabel();
        // Refresh immediately to apply filter
        fetchData();
      });
    }
    if (locEnableBtn) {
      locEnableBtn.addEventListener('click', requestPreciseLocation);
    }
    // As-simple-as-possible: trigger prompt on first user interaction anywhere
    const onceClick = () => {
      requestPreciseLocation();
      window.removeEventListener('click', onceClick);
    };
    window.addEventListener('click', onceClick, { once: true, capture: true });
    // Start cadence: location update, then data fetch after small offset
    scheduleRefreshLoop();
  </script>
</body>
</html>
"""

@app.route("/")
def index():
    return render_template_string(HTML_PAGE, BUILD_VERSION=BUILD_VERSION)

@app.get("/version")
def version():
    return jsonify({"version": BUILD_VERSION})

@app.route("/data")
def data():
    # Allow per-user location via query params; fall back to GeoIP; else use shared snapshot
    q_lat = request.args.get("lat")
    q_lon = request.args.get("lon")
    q_rad = request.args.get("radius_nm")

    def _as_float(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    lat = _as_float(q_lat)
    lon = _as_float(q_lon)
    rad = _as_float(q_rad) or get_radius_nm()

    if lat is None or lon is None:
        # Try GeoIP lookup for public client IPs (no persistent storage)
        client_ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
        if client_ip and _is_public_ip(client_ip):
            g_lat, g_lon = _geoip_lookup(client_ip)
            if g_lat is not None and g_lon is not None:
                lat, lon = g_lat, g_lon

    if lat is not None and lon is not None:
        snap = _produce_snapshot(lat, lon, rad)
        return jsonify(snap)

    # Default shared snapshot (server location)
    return jsonify(flight_data)


@app.route("/radius", methods=["POST"])
def update_radius():
    payload = request.get_json(silent=True) or {}
    if "radius_nm" not in payload:
        abort(400)
    try:
        updated = set_radius_nm(float(payload["radius_nm"]))
    except (TypeError, ValueError):
        abort(400)
    return jsonify({"radius_nm": updated})


@app.post("/api/user/location")
def save_user_location():
    # Accept payload for compatibility, but do not persist any per-user location.
    payload = request.get_json(silent=True) or {}
    try:
        float(payload.get("latitude"))
        float(payload.get("longitude"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid payload"}), 400
    return jsonify({"ok": True, "stored": False})


@app.route("/track/<icao24>")
def track(icao24: str):
    normalized = _normalize_icao24(icao24)
    if not normalized:
        abort(400)
    track_data = _fetch_track_points(normalized)
    if not track_data:
        return jsonify({"error": "Track unavailable"}), 404
    return jsonify(track_data)

# ───────────────────────────────────────────────
# MAIN
# ───────────────────────────────────────────────
if __name__ == "__main__":
    threading.Thread(target=background_updater, daemon=True).start()
    # Host on your Pi's local IP
    app.run(host="0.0.0.0", port=5000, debug=False)
