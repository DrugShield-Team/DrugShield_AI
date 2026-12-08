"""
DrugShield AI - Police Precinct Geo-Spatial Routing Engine
==========================================================
Maintains registered law enforcement precinct nodes (configured across demo laptops),
computes great-circle Haversine distances to target coordinates, and assigns the
absolute single nearest precinct for rapid primary tactical dispatch.
"""

from __future__ import annotations

import math
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# Earth mean radius in kilometers
EARTH_RADIUS_KM = 6371.0088

# ---------------------------------------------------------------------------
# Fixed synthetic locations used only to demonstrate scenario routing.
# ---------------------------------------------------------------------------
POLICE_PRECINCTS: List[Dict[str, Any]] = [
    {
        "id": "PRECINCT_NORTH",
        "node_id": "NODE_01",
        "node_index": 1,
        "name": "Simulation Node 1 (North)",
        "short_name": "Node 1: North",
        "jurisdiction": "Synthetic scenario area",
        "address": "Synthetic Node Area 1",
        "latitude": 28.6139,
        "longitude": 77.2090,
        "status": "SIMULATED",
    },
    {
        "id": "PRECINCT_SOUTH",
        "node_id": "NODE_02",
        "node_index": 2,
        "name": "Simulation Node 2 (South)",
        "short_name": "Node 2: South",
        "jurisdiction": "Synthetic scenario area",
        "address": "Synthetic Node Area 2",
        "latitude": 28.4595,
        "longitude": 77.0266,
        "status": "SIMULATED",
    },
    {
        "id": "PRECINCT_EAST",
        "node_id": "NODE_03",
        "node_index": 3,
        "name": "Simulation Node 3 (East)",
        "short_name": "Node 3: East",
        "jurisdiction": "Synthetic scenario area",
        "address": "Synthetic Node Area 3",
        "latitude": 28.6469,
        "longitude": 77.3160,
        "status": "SIMULATED",
    },
]

# Approximate, fictional map anchors for the Bengaluru dashboard demonstration.
# IP geolocation is city-level; locality labels below are scenario data, not a
# claim that a visitor's IP reveals their street or neighborhood.
BENGALURU_LOCALITIES: List[Dict[str, Any]] = [
    {"name": "Yelahanka", "station": "Bangalore North", "latitude": 13.1007, "longitude": 77.5963},
    {"name": "Hebbal", "station": "Bangalore North", "latitude": 13.0358, "longitude": 77.5970},
    {"name": "Jakkur", "station": "Bangalore North", "latitude": 13.0785, "longitude": 77.6068},
    {"name": "Malleswaram", "station": "Bangalore North", "latitude": 13.0031, "longitude": 77.5643},
    {"name": "Peenya", "station": "Bangalore North", "latitude": 13.0329, "longitude": 77.5270},
    {"name": "Thanisandra", "station": "Bangalore North", "latitude": 13.0582, "longitude": 77.6260},
    {"name": "Sahakara Nagar", "station": "Bangalore North", "latitude": 13.0621, "longitude": 77.5800},
    {"name": "Vidyaranyapura", "station": "Bangalore North", "latitude": 13.0760, "longitude": 77.5570},
    {"name": "Whitefield", "station": "Bangalore East", "latitude": 12.9698, "longitude": 77.7500},
    {"name": "Indiranagar", "station": "Bangalore East", "latitude": 12.9784, "longitude": 77.6408},
    {"name": "Marathahalli", "station": "Bangalore East", "latitude": 12.9591, "longitude": 77.6974},
    {"name": "KR Puram", "station": "Bangalore East", "latitude": 13.0075, "longitude": 77.6959},
    {"name": "Brookefield", "station": "Bangalore East", "latitude": 12.9698, "longitude": 77.7150},
    {"name": "Bellandur", "station": "Bangalore East", "latitude": 12.9260, "longitude": 77.6762},
    {"name": "Hoodi", "station": "Bangalore East", "latitude": 12.9916, "longitude": 77.7150},
    {"name": "Kadugodi", "station": "Bangalore East", "latitude": 12.9950, "longitude": 77.7580},
    {"name": "Domlur", "station": "Bangalore East", "latitude": 12.9609, "longitude": 77.6387},
    {"name": "Jayanagar", "station": "Bangalore South", "latitude": 12.9250, "longitude": 77.5838},
    {"name": "JP Nagar", "station": "Bangalore South", "latitude": 12.9100, "longitude": 77.5857},
    {"name": "Koramangala", "station": "Bangalore South", "latitude": 12.9352, "longitude": 77.6245},
    {"name": "Banashankari", "station": "Bangalore South", "latitude": 12.9255, "longitude": 77.5468},
    {"name": "Electronic City", "station": "Bangalore South", "latitude": 12.8452, "longitude": 77.6602},
    {"name": "HSR Layout", "station": "Bangalore South", "latitude": 12.9116, "longitude": 77.6389},
    {"name": "BTM Layout", "station": "Bangalore South", "latitude": 12.9166, "longitude": 77.6101},
    {"name": "Arekere", "station": "Bangalore South", "latitude": 12.8857, "longitude": 77.5960},
    {"name": "Vijayanagar", "station": "Bangalore West", "latitude": 12.9719, "longitude": 77.5350},
    {"name": "Rajajinagar", "station": "Bangalore West", "latitude": 13.0108, "longitude": 77.5550},
    {"name": "Kengeri", "station": "Bangalore West", "latitude": 12.9177, "longitude": 77.4838},
    {"name": "Nagarbhavi", "station": "Bangalore West", "latitude": 12.9591, "longitude": 77.5122},
    {"name": "Magadi Road", "station": "Bangalore West", "latitude": 12.9756, "longitude": 77.5540},
    {"name": "Basaveshwaranagar", "station": "Bangalore West", "latitude": 12.9910, "longitude": 77.5380},
    {"name": "Yeshwanthpur", "station": "Bangalore West", "latitude": 13.0280, "longitude": 77.5400},
    {"name": "Chandra Layout", "station": "Bangalore West", "latitude": 12.9600, "longitude": 77.5250},
]

# Rotate the demo locality on each new honeypot link click. Advancing through
# station areas as well as locality anchors keeps both map position and the
# station assignment changing from one simulation alert to the next.
_LOCALITY_STATION_ORDER = ("Bangalore North", "Bangalore East", "Bangalore South", "Bangalore West")
_LOCALITY_ROTATION_LOCK = threading.Lock()
_last_locality_station_index = -1
_locality_cursor_by_station = {station: 0 for station in _LOCALITY_STATION_ORDER}


def next_bengaluru_scenario_locality() -> Dict[str, Any]:
    """Return the next rotating Bengaluru scenario locality and station area."""
    global _last_locality_station_index
    with _LOCALITY_ROTATION_LOCK:
        for offset in range(1, len(_LOCALITY_STATION_ORDER) + 1):
            station_index = (_last_locality_station_index + offset) % len(_LOCALITY_STATION_ORDER)
            station = _LOCALITY_STATION_ORDER[station_index]
            localities = [item for item in BENGALURU_LOCALITIES if item["station"] == station]
            if not localities:
                continue
            locality_index = _locality_cursor_by_station[station] % len(localities)
            _locality_cursor_by_station[station] += 1
            _last_locality_station_index = station_index
            return dict(localities[locality_index])
    raise RuntimeError("No Bengaluru scenario localities are configured")

BENGALURU_PRECINCTS: List[Dict[str, Any]] = [
    {"id": "BLR_NORTH", "node_id": "BLR_NODE_NORTH", "node_index": 1, "name": "Bangalore North", "short_name": "Bangalore North", "jurisdiction": "Bengaluru North (simulated)", "address": "Simulation Station · Bengaluru North", "latitude": 13.1000, "longitude": 77.6000, "status": "SIMULATED"},
    {"id": "BLR_EAST", "node_id": "BLR_NODE_EAST", "node_index": 2, "name": "Bangalore East", "short_name": "Bangalore East", "jurisdiction": "Bengaluru East (simulated)", "address": "Simulation Station · Bengaluru East", "latitude": 12.9900, "longitude": 77.7200, "status": "SIMULATED"},
    {"id": "BLR_SOUTH", "node_id": "BLR_NODE_SOUTH", "node_index": 3, "name": "Bangalore South", "short_name": "Bangalore South", "jurisdiction": "Bengaluru South (simulated)", "address": "Simulation Station · Bengaluru South", "latitude": 12.8400, "longitude": 77.6000, "status": "SIMULATED"},
    {"id": "BLR_WEST", "node_id": "BLR_NODE_WEST", "node_index": 4, "name": "Bangalore West", "short_name": "Bangalore West", "jurisdiction": "Bengaluru West (simulated)", "address": "Simulation Station · Bengaluru West", "latitude": 12.9800, "longitude": 77.4700, "status": "SIMULATED"},
]


def get_bengaluru_locality(name: Optional[str]) -> Optional[Dict[str, Any]]:
    """Return a copy of a supported simulated locality by case-insensitive name."""
    if not name:
        return None
    normalized = " ".join(name.casefold().replace("-", " ").split())
    for locality in BENGALURU_LOCALITIES:
        if " ".join(locality["name"].casefold().split()) == normalized:
            return dict(locality)
    return None


def bengaluru_precinct_for_locality(locality: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the scenario station assigned to a locality's declared sector."""
    if not locality:
        return None
    return next((dict(item) for item in BENGALURU_PRECINCTS if item["name"] == locality.get("station")), None)


def nearest_bengaluru_locality(latitude: float, longitude: float) -> Dict[str, Any]:
    """Choose the closest fictional locality anchor to simulated coordinates."""
    return min(
        BENGALURU_LOCALITIES,
        key=lambda item: haversine_distance_km(latitude, longitude, item["latitude"], item["longitude"]),
    )

# Map aliases (numbers, node IDs, names) to canonical precinct ID
PRECINCT_ALIASES: Dict[str, str] = {
    "1": "PRECINCT_NORTH",
    "node1": "PRECINCT_NORTH",
    "node_1": "PRECINCT_NORTH",
    "node_01": "PRECINCT_NORTH",
    "north": "PRECINCT_NORTH",
    "precinct_north": "PRECINCT_NORTH",
    "delhi_north": "PRECINCT_NORTH",
    "2": "PRECINCT_SOUTH",
    "node2": "PRECINCT_SOUTH",
    "node_2": "PRECINCT_SOUTH",
    "node_02": "PRECINCT_SOUTH",
    "south": "PRECINCT_SOUTH",
    "precinct_south": "PRECINCT_SOUTH",
    "gurugram": "PRECINCT_SOUTH",
    "3": "PRECINCT_EAST",
    "node3": "PRECINCT_EAST",
    "node_3": "PRECINCT_EAST",
    "node_03": "PRECINCT_EAST",
    "east": "PRECINCT_EAST",
    "precinct_east": "PRECINCT_EAST",
    "anand_vihar": "PRECINCT_EAST",
    "bangalore north": "BLR_NORTH",
    "blr north": "BLR_NORTH",
    "blr_node_north": "BLR_NORTH",
    "blr_north": "BLR_NORTH",
    "bangalore east": "BLR_EAST",
    "blr east": "BLR_EAST",
    "blr_node_east": "BLR_EAST",
    "blr_east": "BLR_EAST",
    "bangalore south": "BLR_SOUTH",
    "blr south": "BLR_SOUTH",
    "blr_node_south": "BLR_SOUTH",
    "blr_south": "BLR_SOUTH",
    "bangalore west": "BLR_WEST",
    "blr west": "BLR_WEST",
    "blr_node_west": "BLR_WEST",
    "blr_west": "BLR_WEST",
    "all": "ALL",
    "admin": "ALL",
    "hq": "ALL",
    "*": "ALL",
}


def normalize_precinct_id(raw_id: Optional[str]) -> str:
    """Normalize user input or query param to canonical precinct ID."""
    if not raw_id:
        return "ALL"
    cleaned = raw_id.strip().lower()
    return PRECINCT_ALIASES.get(cleaned, raw_id.strip().upper())


def get_precinct_by_id(precinct_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve precinct configuration by canonical ID or alias."""
    canonical = normalize_precinct_id(precinct_id)
    for p in [*POLICE_PRECINCTS, *BENGALURU_PRECINCTS]:
        if p["id"] == canonical or p["node_id"] == canonical:
            return p
    return None


def haversine_distance_km(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
) -> float:
    """
    Compute great-circle distance in kilometers using the Haversine formula.
    """
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(delta_lambda / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(EARTH_RADIUS_KM * c, 2)


def calculate_estimated_eta(distance_km: float, avg_urban_speed_kmh: float = 35.0) -> int:
    """Calculate estimated rapid-response arrival ETA in minutes."""
    if distance_km <= 0.1:
        return 2
    hours = distance_km / avg_urban_speed_kmh
    minutes = int(math.ceil(hours * 60.0))
    return max(3, minutes)


def route_to_nearest_precinct(
    target_lat: float,
    target_lon: float,
    precincts: Optional[List[Dict[str, Any]]] = None,
    locality: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Evaluate fictional scenario coordinates against the fixed synthetic nodes.
    
    The nearest node is selected for demonstration only; no real dispatch occurs.
    """
    candidates = precincts if precincts is not None else POLICE_PRECINCTS
    if precincts is None and locality:
        local_profile = get_bengaluru_locality(locality)
        if local_profile:
            candidates = BENGALURU_PRECINCTS
    evaluated: List[Dict[str, Any]] = []

    for precinct in candidates:
        p_lat = precinct["latitude"]
        p_lon = precinct["longitude"]
        dist = haversine_distance_km(target_lat, target_lon, p_lat, p_lon)
        eta = calculate_estimated_eta(dist)

        evaluated.append({
            "precinct_id": precinct["id"],
            "node_id": precinct.get("node_id", ""),
            "node_index": precinct.get("node_index", 1),
            "name": precinct["name"],
            "short_name": precinct.get("short_name", precinct["name"]),
            "jurisdiction": precinct.get("jurisdiction", ""),
            "address": precinct["address"],
            "is_simulated": True,
            "coordinates": {"latitude": p_lat, "longitude": p_lon},
            "distance_km": dist,
            "estimated_eta_minutes": eta,
            "is_primary": False,
            "dispatch_role": "SIMULATED_STANDBY_NODE",
        })

    # Sort strictly ascending by distance to find absolute single nearest node
    evaluated.sort(key=lambda item: item["distance_km"])
    
    nearest = evaluated[0] if evaluated else None
    if nearest:
        nearest["is_primary"] = True
        nearest["dispatch_role"] = "SIMULATED_PRIMARY_NODE"

    return {
        "target_coordinates": {
            "latitude": target_lat,
            "longitude": target_lon,
        },
        "assigned_precinct": nearest,
        "nearest_node_id": nearest["precinct_id"] if nearest else None,
        "nearest_node_index": nearest.get("node_index", 1) if nearest else 1,
        "minimum_distance_km": nearest["distance_km"] if nearest else 0.0,
        "all_precinct_evaluations": evaluated,
        "dispatch_status": "SIMULATED_ROUTE_SELECTED",
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

