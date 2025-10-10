import math
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional, Tuple

import requests
import yaml
from airportsdata import load
from bs4 import BeautifulSoup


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
    "LXJ": "Flexjet",
    "SKW": "SkyWest",
    "ENY": "Envoy",
    "MXY": "Breeze",
    "JIA": "PSA Airlines",
    "JAL": "Japan Airlines",
    "THY": "Turkish Airlines",
    "JSX": "JSX",
    "CNV": "US Navy",
    "CAL": "China Airlines",
    "EJA": "NetJets",
    "VOI": "Volaris",
    "QFA": "Qantas Airways",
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
    "JIA": "AA",
    "THY": "TK",
    "JAL": "JL",
    "JSX": "XE",
    "CAL": "CI",
    "EJA": "1I",
    "VOI": "Y4",
    "QFA": "QF",
}

IATA_AIRLINE_MAP = {
    "AA": "American Airlines",
    "DL": "Delta Air Lines",
    "UA": "United Airlines",
    "WN": "Southwest Airlines",
    "NK": "Spirit Airlines",
    "B6": "JetBlue Airways",
    "AS": "Alaska Airlines",
    "F9": "Frontier Airlines",
    "5X": "UPS",
    "FX": "FedEx",
    "TK": "Turkish Airlines",
    "JL": "Japan Airlines",
    "XE": "JSX",
    "CI": "China Airlines",
    "1I": "NetJets",
    "Y4": "Volaris",
    "G4": "Allegiant Air",
    "HA": "Hawaiian Airlines",
    "AC": "Air Canada",
    "AF": "Air France",
    "BA": "British Airways",
    "LH": "Lufthansa",
    "QF": "Qantas Airways",
}

BASE_DIR = Path(__file__).resolve().parents[1]
with open(BASE_DIR / "config" / "settings.yaml", "r", encoding="utf-8") as fh:
    CFG = yaml.safe_load(fh)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "AirTrack/1.0"})

AIRPORTS_ICAO = load("ICAO")
AIRPORTS_IATA = load("IATA")

_OPENSKY_CLIENT_ID = CFG.get("opensky_auth", {}).get("client_id")
_OPENSKY_CLIENT_SECRET = CFG.get("opensky_auth", {}).get("client_secret")
_OPENSKY_TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
_OPENSKY_API_BASE = "https://opensky-network.org/api"

_TOKEN_CACHE: Dict[str, float | str | None] = {"token": None, "expires": 0.0}
_TOKEN_LOCK = Lock()

_METADATA_CACHE: Dict[str, Tuple[float, Dict[str, str]]] = {}
_FLIGHT_CACHE: Dict[str, Tuple[float, Dict[str, Optional[str]]]] = {}
_FR24_CACHE: Dict[str, Tuple[float, Dict[str, str]]] = {}
_ROUTE_CACHE: Dict[str, Tuple[float, float, Dict[str, Optional[str]]]] = {}
_TIMETABLE_CACHE: Dict[str, Tuple[float, List[Dict[str, object]]]] = {}

_METADATA_TTL = 12 * 3600
_FLIGHT_TTL = 180
_FR24_TTL = 300
_ROUTE_TTL = 3600
_NEGATIVE_ROUTE_TTL = 600
_TIMETABLE_TTL = 300

TAIL_NUMBER_RE = re.compile(r"^N\d{1,5}[A-Z]{0,2}$")
_NEARBY_AIRPORTS: Optional[List[str]] = None


def normalize_callsign(callsign: str) -> str:
    cleaned = callsign.strip().upper()
    if len(cleaned) < 4:
        return cleaned
    prefix = cleaned[:3]
    suffix = cleaned[3:]
    mapped = CALLSIGN_MAP.get(prefix, prefix)
    return f"{mapped}{suffix}"


def detect_location() -> Tuple[float, float]:
    try:
        response = SESSION.get("http://ip-api.com/json/", timeout=5)
        response.raise_for_status()
        data = response.json()
        if data.get("lat") is None or data.get("lon") is None:
            raise ValueError("Latitude or longitude missing in response")
        return float(data["lat"]), float(data["lon"])
    except Exception as exc:
        print(f"[ERROR] Failed to auto-detect location: {exc}")
        return 0.0, 0.0


def _fetch_json(path: str, *, params: Optional[Dict[str, object]] = None, timeout: float = 6.0) -> Optional[Dict[str, object]]:
    try:
        resp = opensky_request(path, params=params, timeout=timeout)
        return resp.json()
    except Exception as exc:
        url = path if path.startswith("http") else f"{_OPENSKY_API_BASE}{path}"
        print(f"[WARN] Request to {url} failed: {exc}")
        return None


def _format_ts(ts: Optional[int]) -> str:
    if ts is None:
        return "N/A"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def _meters_to_feet(value: Optional[float]) -> Optional[float]:
    return value * 3.28084 if value is not None else None


def _ms_to_knots(value: Optional[float]) -> Optional[float]:
    return value * 1.94384 if value is not None else None


def _ms_to_fpm(value: Optional[float]) -> Optional[float]:
    return value * 196.850394 if value is not None else None


def get_aircraft_metadata(icao24: str) -> Dict[str, str]:
    now = time.time()
    cached = _METADATA_CACHE.get(icao24)
    if cached and now - cached[0] < _METADATA_TTL:
        return cached[1]

    payload = _fetch_json(f"/metadata/aircraft/icao/{icao24}")
    data: Dict[str, str] = {}
    if isinstance(payload, dict):
        for key in ("registration", "model", "typecode", "operator", "icaoaircrafttype"):
            if payload.get(key):
                data[key] = str(payload[key])
    _METADATA_CACHE[icao24] = (now, data)
    return data


def get_recent_flight_details(icao24: str, lookback_seconds: int = 4 * 3600) -> Dict[str, Optional[str]]:
    now = time.time()
    cached = _FLIGHT_CACHE.get(icao24)
    if cached and now - cached[0] < _FLIGHT_TTL:
        return cached[1]

    end_ts = int(now)
    begin_ts = int(now - lookback_seconds)
    flights = _fetch_json(
        "/flights/aircraft",
        params={"icao24": icao24, "begin": begin_ts, "end": end_ts},
    ) or []
    latest = {}
    if isinstance(flights, list) and flights:
        latest = max(flights, key=lambda item: item.get("lastSeen", 0) or 0)

    details: Dict[str, Optional[str]] = {
        "origin": None,
        "destination": None,
        "actual_departure": None,
        "actual_arrival": None,
        "callsign": None,
    }

    if latest:
        details["origin"] = latest.get("estDepartureAirport")
        details["destination"] = latest.get("estArrivalAirport")
        details["actual_departure"] = _format_ts(latest.get("firstSeen"))
        details["actual_arrival"] = _format_ts(latest.get("lastSeen"))
        details["callsign"] = latest.get("callsign")

    _FLIGHT_CACHE[icao24] = (now, details)
    return details


def fetch_route_details(callsign: str) -> Dict[str, Optional[str]]:
    normalized = callsign.strip().upper()
    if not normalized:
        return {}

    now = time.time()
    cached = _ROUTE_CACHE.get(normalized)
    if cached:
        cached_ts, cached_ttl, cached_value = cached
        if now - cached_ts < cached_ttl:
            return cached_value

    ttl = _NEGATIVE_ROUTE_TTL
    result: Dict[str, Optional[str]] = {
        "origin": None,
        "destination": None,
        "operator_iata": None,
        "flight_number": None,
    }

    try:
        data = _fetch_json("/routes", params={"callsign": normalized}, timeout=4)
        if isinstance(data, dict):
            route = data.get("route") or []
            if route:
                result["origin"] = route[0]
                result["destination"] = route[-1]
            if data.get("operatorIata"):
                result["operator_iata"] = str(data["operatorIata"]).upper()
            if data.get("flightNumber"):
                result["flight_number"] = str(data["flightNumber"])
            ttl = _ROUTE_TTL
    except Exception as exc:
        print(f"[WARN] Route lookup failed for {callsign}: {exc}")

    _ROUTE_CACHE[normalized] = (now, ttl, result)
    return result


def _parse_fr24_live_row(live_row) -> Dict[str, str]:
    cols = live_row.find_all("td")
    try:
        return {
            "origin": cols[3].get_text(strip=True),
            "destination": cols[4].get_text(strip=True),
            "aircraft_info": cols[5].get_text(strip=True),
            "scheduled_departure": cols[7].get_text(strip=True),
            "actual_departure": cols[8].get_text(strip=True),
            "scheduled_arrival": cols[9].get_text(strip=True),
        }
    except Exception as exc:  # pragma: no cover - protective fallback
        print(f"[PARSE ERROR] Unable to parse FR24 row: {exc}")
        return {}


def fetch_fr24_flight_details(callsign: str) -> Dict[str, str]:
    normalized = normalize_callsign(callsign)
    if not normalized:
        return {}

    now = time.time()
    cached = _FR24_CACHE.get(normalized)
    if cached and now - cached[0] < _FR24_TTL:
        return cached[1]

    if TAIL_NUMBER_RE.match(callsign.strip().upper()):
        _FR24_CACHE[normalized] = (now, {})
        return {}

    url = f"https://www.flightradar24.com/data/flights/{normalized.lower()}"
    headers = {"User-Agent": "Mozilla/5.0"}

    for _ in range(3):
        response = SESSION.get(url, headers=headers, timeout=3)
        if response.status_code == 200:
            break
        time.sleep(1)
    else:
        _FR24_CACHE[normalized] = (now, {})
        return {}

    soup = BeautifulSoup(response.text, "html.parser")
    live_btn = soup.select_one('a[data-live="true"]')
    if not live_btn:
        _FR24_CACHE[normalized] = (now, {})
        return {}

    live_row = live_btn.find_parent("tr")
    details = _parse_fr24_live_row(live_row) if live_row else {}
    _FR24_CACHE[normalized] = (now, details)
    return details


def _format_airport_code(code: Optional[str]) -> Optional[str]:
    if not code:
        return None
    code = code.strip().upper()
    if code in AIRPORTS_ICAO:
        info = AIRPORTS_ICAO[code]
        name = info.get("city") or info.get("name") or code
        ident = info.get("iata") or info.get("lid") or code
        return f"{name}({ident})" if ident else name
    if len(code) == 3 and code in AIRPORTS_IATA:
        info = AIRPORTS_IATA[code]
        name = info.get("city") or info.get("name") or code
        return f"{name}({code})"
    return code


def _format_altitude(altitude_m: Optional[float]) -> str:
    feet = _meters_to_feet(altitude_m)
    if feet is None:
        return "Taxiing"
    return f"{feet:,.0f} ft"


def _format_velocity(speed_ms: Optional[float]) -> str:
    knots = _ms_to_knots(speed_ms)
    if knots is None:
        return "N/A"
    return f"{knots:.1f} kt"


def _format_vertical_rate(rate_ms: Optional[float]) -> str:
    rate = _ms_to_fpm(rate_ms)
    if rate is None:
        return "N/A"
    return f"{rate:.0f} fpm"


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return r_km * c * 0.539957


def _bearing_cardinal(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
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


def _merge_str(*values: Optional[str]) -> str:
    for value in values:
        if value and value not in {"", "N/A", "—"}:
            return value
    return "N/A"


def _get_nearby_airports(max_distance_nm: float = 80.0, max_airports: int = 8) -> List[str]:
    global _NEARBY_AIRPORTS
    if _NEARBY_AIRPORTS is not None:
        return _NEARBY_AIRPORTS

    lat = CFG["location"]["latitude"]
    lon = CFG["location"]["longitude"]
    candidates: List[Tuple[float, str]] = []

    for info in AIRPORTS_ICAO.values():
        code = info.get("icao")
        alat = info.get("lat")
        alon = info.get("lon")
        if not code or alat is None or alon is None:
            continue
        distance = _haversine_nm(lat, lon, alat, alon)
        if distance <= max_distance_nm and info.get("iata"):
            candidates.append((distance, code))

    if not candidates:
        for info in AIRPORTS_ICAO.values():
            code = info.get("icao")
            alat = info.get("lat")
            alon = info.get("lon")
            if not code or alat is None or alon is None:
                continue
            distance = _haversine_nm(lat, lon, alat, alon)
            if info.get("iata"):
                candidates.append((distance, code))

    if not candidates:
        for info in AIRPORTS_ICAO.values():
            code = info.get("icao")
            alat = info.get("lat")
            alon = info.get("lon")
            if not code or alat is None or alon is None:
                continue
            distance = _haversine_nm(lat, lon, alat, alon)
            candidates.append((distance, code))

    candidates.sort()
    _NEARBY_AIRPORTS = [code for _, code in candidates[:max_airports]]
    return _NEARBY_AIRPORTS


def _fetch_airport_timetable(kind: str, airport: str) -> List[Dict[str, object]]:
    assert kind in {"arrival", "departure"}
    key = f"{kind}:{airport}"
    now = time.time()
    cached = _TIMETABLE_CACHE.get(key)
    if cached and now - cached[0] < _TIMETABLE_TTL:
        return cached[1]

    end_ts = int(now)
    begin_ts = int(now - 3 * 3600)
    data = _fetch_json(
        f"/flights/{kind}",
        params={"airport": airport, "begin": begin_ts, "end": end_ts},
    )
    flights = data if isinstance(data, list) else []
    _TIMETABLE_CACHE[key] = (now, flights)
    return flights


def _lookup_board_flight(icao24: str, callsign: str) -> Dict[str, Optional[str]]:
    airports = _get_nearby_airports()
    stripped = callsign.strip().upper()
    variants = {stripped}
    normalized = normalize_callsign(callsign).upper()
    if normalized:
        variants.add(normalized)
    if stripped[:2].isalpha():
        variants.add(stripped[:2] + stripped[2:].lstrip("0"))

    for airport in airports:
        arrivals = _fetch_airport_timetable("arrival", airport)
        for flight in arrivals:
            cs_raw = (flight.get("callsign") or "").strip().upper()
            cs_norm = normalize_callsign(cs_raw).upper() if cs_raw else ""
            if flight.get("icao24") == icao24 or (
                cs_raw and (cs_raw in variants or cs_norm in variants)
            ):
                return {
                    "origin": flight.get("estDepartureAirport"),
                    "destination": airport,
                    "actual_departure": _format_ts(flight.get("firstSeen")),
                    "actual_arrival": _format_ts(flight.get("lastSeen")),
                }

    for airport in airports:
        departures = _fetch_airport_timetable("departure", airport)
        for flight in departures:
            cs_raw = (flight.get("callsign") or "").strip().upper()
            cs_norm = normalize_callsign(cs_raw).upper() if cs_raw else ""
            if flight.get("icao24") == icao24 or (
                cs_raw and (cs_raw in variants or cs_norm in variants)
            ):
                return {
                    "origin": airport,
                    "destination": flight.get("estArrivalAirport"),
                    "actual_departure": _format_ts(flight.get("firstSeen")),
                    "actual_arrival": _format_ts(flight.get("lastSeen")),
                }

    return {
        "origin": None,
        "destination": None,
        "actual_departure": None,
        "actual_arrival": None,
    }


def _resolve_airline(callsign: str, metadata: Dict[str, str], route_details: Dict[str, Optional[str]]) -> str:
    if metadata.get("operator"):
        return metadata["operator"]

    if route_details.get("operator_iata"):
        code = route_details["operator_iata"].upper()
        if code in IATA_AIRLINE_MAP:
            return IATA_AIRLINE_MAP[code]

    prefix = callsign[:3].upper()
    if prefix in AIRLINE_PREFIXES:
        return AIRLINE_PREFIXES[prefix]

    if TAIL_NUMBER_RE.match(callsign.strip().upper()):
        return "General Aviation"

    if len(callsign) >= 2 and callsign[:2].upper() in IATA_AIRLINE_MAP:
        return IATA_AIRLINE_MAP[callsign[:2].upper()]

    return "Unknown"


def _choose_aircraft_model(metadata: Dict[str, str], fr24_details: Dict[str, str]) -> str:
    for key in ("model", "icaoaircrafttype", "typecode"):
        if metadata.get(key):
            return metadata[key]
    return fr24_details.get("aircraft_info", "N/A")


def compose_flight_record(
    ac: List[object],
    base_lat: Optional[float] = None,
    base_lon: Optional[float] = None,
) -> Optional[Tuple[List[str], str]]:
    icao24 = ac[0]
    callsign = (ac[1] or "").strip()
    origin_country = ac[2]
    longitude = ac[5]
    latitude = ac[6]
    baro_alt = ac[7] if len(ac) > 7 else None
    on_ground = ac[8] if len(ac) > 8 else None
    velocity = ac[9] if len(ac) > 9 else None
    vertical_rate = ac[11] if len(ac) > 11 else None

    if not icao24 or not callsign or latitude is None or longitude is None:
        return None

    metadata = get_aircraft_metadata(icao24)
    flight_details = get_recent_flight_details(icao24)
    fr24_details = fetch_fr24_flight_details(callsign)
    route_details = fetch_route_details(callsign)

    altitude_txt = _format_altitude(baro_alt)
    velocity_txt = _format_velocity(velocity)
    vertical_rate_txt = _format_vertical_rate(vertical_rate)
    ref_lat = CFG["location"]["latitude"] if base_lat is None else float(base_lat)
    ref_lon = CFG["location"]["longitude"] if base_lon is None else float(base_lon)

    distance_nm = _haversine_nm(
        ref_lat,
        ref_lon,
        latitude,
        longitude,
    )
    direction = _bearing_cardinal(
        ref_lat,
        ref_lon,
        latitude,
        longitude,
    )

    airline = _resolve_airline(callsign, metadata, route_details)

    origin = _merge_str(
        fr24_details.get("origin"),
        _format_airport_code(flight_details.get("origin")),
        _format_airport_code(route_details.get("origin")),
    )
    destination = _merge_str(
        fr24_details.get("destination"),
        _format_airport_code(flight_details.get("destination")),
        _format_airport_code(route_details.get("destination")),
    )
    sched_dep = _merge_str(fr24_details.get("scheduled_departure"))
    actual_dep = _merge_str(
        fr24_details.get("actual_departure"),
        flight_details.get("actual_departure"),
    )
    sched_arr = _merge_str(fr24_details.get("scheduled_arrival"))
    actual_arr = _merge_str(flight_details.get("actual_arrival"))

    if origin == "N/A" or destination == "N/A" or actual_dep == "N/A" or actual_arr == "N/A":
        board = _lookup_board_flight(icao24, callsign)
        origin = _merge_str(origin, _format_airport_code(board.get("origin")))
        destination = _merge_str(destination, _format_airport_code(board.get("destination")))
        actual_dep = _merge_str(actual_dep, board.get("actual_departure"))
        actual_arr = _merge_str(actual_arr, board.get("actual_arrival"))

    aircraft_type = _choose_aircraft_model(metadata, fr24_details)
    registration = metadata.get("registration", "N/A")
    type_code = metadata.get("typecode", "N/A")

    flight_number = "N/A"
    if route_details.get("operator_iata") and route_details.get("flight_number"):
        flight_number = f"{route_details['operator_iata']}{route_details['flight_number']}"
    elif flight_details.get("callsign"):
        flight_number = flight_details["callsign"].strip()

    override_candidates = {
        "Unknown",
        "N/A",
        "General Aviation",
        "PSA Airlines",
        "Envoy Air",
        "SkyWest Airlines",
        "Mesa Airlines",
        "Republic Airways",
        "Air Wisconsin",
        "GoJet Airlines",
        "Compass Airlines",
        "ExpressJet Airlines",
        "Piedmont Airlines",
        "Trans States Airlines",
        "Endeavor Air",
        "Horizon Air",
        "CommutAir",
        "American Eagle",
        "Delta Connection",
        "United Express",
    }

    for candidate in (
        flight_number,
        normalize_callsign(callsign),
        callsign,
    ):
        if not candidate:
            continue
        prefix = ''.join(ch for ch in candidate[:3] if ch.isalpha()).upper()
        if len(prefix) >= 2 and prefix[:2] in IATA_AIRLINE_MAP:
            mapped = IATA_AIRLINE_MAP[prefix[:2]]
            if airline in override_candidates:
                airline = mapped
                break

    heading = ac[10] if len(ac) > 10 else None

    row = [
        icao24,
        callsign,
        airline,
        origin,
        destination,
        origin_country or "N/A",
        altitude_txt,
        velocity_txt,
        f"{latitude:.4f}",
        f"{longitude:.4f}",
        f"{distance_nm:.1f} NM",
        direction,
        vertical_rate_txt,
        str(on_ground),
        sched_dep,
        actual_dep,
        sched_arr,
        actual_arr,
        aircraft_type,
        registration,
        type_code,
        flight_number,
    ]

    row.append(heading)

    log_line = (
        f"📡 {callsign:<8} | {airline:<20} | {origin} ➞ {destination} | Alt: {altitude_txt} | "
        f"Speed: {velocity_txt} | VR: {vertical_rate_txt} | Lat: {latitude:.4f}, Lon: {longitude:.4f} | "
        f"Dist: {distance_nm:.1f}NM {direction} | Reg: {registration} | Type: {aircraft_type}"
    )

    return row, log_line


def log_overhead_flights(aircraft_list, csv_writer=None) -> List[List[str]]:
    if not aircraft_list:
        return []

    rows: List[List[str]] = []
    for aircraft in aircraft_list:
        try:
            result = compose_flight_record(aircraft)
            if not result:
                continue
            row, log_line = result
            print(log_line)
            if csv_writer is not None:
                csv_writer.writerow(row)
            rows.append(row)
        except Exception as exc:  # pragma: no cover - defensive log
            print(f"[WARN] Unable to process aircraft {aircraft}: {exc}")
    return rows
def _get_opensky_token(force_refresh: bool = False) -> str:
    if not _OPENSKY_CLIENT_ID or not _OPENSKY_CLIENT_SECRET:
        raise RuntimeError("OpenSky client credentials are not configured. Update config/settings.yaml")

    with _TOKEN_LOCK:
        now = time.time()
        token = _TOKEN_CACHE.get("token")
        expires = float(_TOKEN_CACHE.get("expires") or 0.0)
        if token and not force_refresh and now < expires - 30:
            return token  # type: ignore[return-value]

        resp = SESSION.post(
            _OPENSKY_TOKEN_URL,
            data={
                "client_id": _OPENSKY_CLIENT_ID,
                "client_secret": _OPENSKY_CLIENT_SECRET,
                "grant_type": "client_credentials",
            },
            timeout=10,
        )
        resp.raise_for_status()
        payload = resp.json()
        token = payload["access_token"]
        expires_in = payload.get("expires_in", 1800)
        _TOKEN_CACHE["token"] = token
        _TOKEN_CACHE["expires"] = now + float(expires_in)
        return token  # type: ignore[return-value]


def opensky_request(path: str, *, params: Optional[Dict[str, object]] = None, timeout: float = 10.0) -> requests.Response:
    url = path if path.startswith("http") else f"{_OPENSKY_API_BASE}{path}"

    for attempt in range(2):
        token = _get_opensky_token(force_refresh=(attempt == 1))
        headers = {"Authorization": f"Bearer {token}"}
        resp = SESSION.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 401 and attempt == 0:
            # Token likely expired; force refresh and retry
            _get_opensky_token(force_refresh=True)
            continue
        if resp.status_code == 429:
            raise RuntimeError("OpenSky rate limit hit — pausing requests for 60 seconds")
        if resp.status_code == 401:
            raise RuntimeError("OpenSky authentication failed. Verify client credentials in config/settings.yaml")
        resp.raise_for_status()
        return resp

    raise RuntimeError("OpenSky authentication loop failed")
