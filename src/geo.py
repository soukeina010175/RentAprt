"""Distance and walking-time estimates relative to the campus and Metrobüs stations.

Emlakjet does not publish coordinates, so listings are placed at the centroid of their
neighbourhood (mahalle). All coordinates here are approximate. Mahalles missing from the
table are reported as "location unknown" rather than guessed from the district.
"""
import logging
import math
from typing import Dict, Optional, Tuple

import httpx

from .config import METROBUS_STATIONS
from .textutil import fold

logger = logging.getLogger(__name__)

WALK_SPEED_KMH = 4.5
ROAD_DETOUR_FACTOR = 1.25

# Approximate mahalle centroids around the campus, keyed by folded name
NEIGHBORHOOD_COORDS: Dict[str, Tuple[float, float]] = {
    "besyol": (40.9925, 28.7985),
    "kartaltepe": (40.9990, 28.7990),
    "inonu": (41.0045, 28.8010),
    "sefakoy": (41.0020, 28.7950),
    "cennet": (40.9920, 28.7830),
    "senlikkoy": (40.9800, 28.7930),
    "florya": (40.9780, 28.7900),
    "yesilkoy": (40.9620, 28.8250),
    "kemalpasa": (40.9970, 28.7880),
    "fevzi cakmak": (41.0060, 28.7840),
    "gultepe": (41.0050, 28.8050),
    "tevfikbey": (41.0080, 28.7930),
    "yarimburgaz": (41.0120, 28.7800),
    "halkali": (41.0300, 28.7850),
    "atakent": (41.0230, 28.7720),
    "avcilar": (40.9800, 28.7200),
    "yenibosna": (41.0000, 28.8350),
    "sirinevler": (40.9930, 28.8450),
    "atakoy": (40.9810, 28.8550),
    "yesilyurt": (40.9640, 28.8370),
    "bakirkoy": (40.9800, 28.8720),
    "bahcelievler": (40.9980, 28.8600),
    "kocasinan": (41.0120, 28.8320),
    "soganli": (41.0080, 28.8480),
    "zafer": (41.0050, 28.8380),
    "cumhuriyet": (41.0060, 28.7950),
    "kanarya": (41.0080, 28.7650),
    "sogutlucesme": (41.0020, 28.7700),
    "fatih": (40.9960, 28.7720),
    "gumuspala": (40.9860, 28.7320),
    "cihangir": (40.9820, 28.7120),
    "denizkoskler": (40.9730, 28.7280),
    "ambarli": (40.9750, 28.7100),
    "mustafa kemal pasa": (40.9920, 28.7160),
    "firuzkoy": (41.0030, 28.7050),
    "esenyurt": (41.0285, 28.6760),
    "guzelyurt": (41.0070, 28.6650),
    "haramidere": (41.0030, 28.6790),
    "saadetdere": (40.9970, 28.6970),
    "mehtercesme": (41.0150, 28.6700),
    "incirtepe": (41.0210, 28.6850),
    "talatpasa": (41.0190, 28.6780),
    "osmangazi": (41.0310, 28.6680),
}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points in kilometres."""
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def walking_minutes(distance_km: float) -> int:
    hours = distance_km * ROAD_DETOUR_FACTOR / WALK_SPEED_KMH
    return max(1, round(hours * 60))


def locate(*texts: Optional[str]) -> Optional[Tuple[float, float]]:
    """Coordinates of the first known neighbourhood mentioned in `texts`, most specific first."""
    for text in texts:
        folded = fold(text)
        if not folded:
            continue
        for name, coords in NEIGHBORHOOD_COORDS.items():
            if name in folded:
                return coords
    return None


def nearest_station(lat: float, lon: float) -> Tuple[str, int]:
    """(station name, walking minutes) of the closest Metrobüs station."""
    name, (s_lat, s_lon) = min(
        METROBUS_STATIONS.items(), key=lambda kv: haversine_km(lat, lon, *kv[1])
    )
    return name, walking_minutes(haversine_km(lat, lon, s_lat, s_lon))


def campus_walk_minutes(lat: float, lon: float, campus: Tuple[float, float]) -> int:
    return walking_minutes(haversine_km(lat, lon, *campus))


def walking_route_minutes(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    osrm_url: str = "",
    ors_api_key: str = "",
    http: Optional[httpx.Client] = None,
) -> int:
    """Real foot-routing duration via OSRM or OpenRouteService, falling back to Haversine."""
    fallback = walking_minutes(haversine_km(lat1, lon1, lat2, lon2))
    if not osrm_url and not ors_api_key:
        return fallback
    try:
        client = http or httpx.Client(timeout=8.0)
        close_after = http is None
        try:
            if osrm_url:
                url = f"{osrm_url.rstrip('/')}/route/v1/foot/{lon1},{lat1};{lon2},{lat2}?overview=false"
                resp = client.get(url)
                if resp.status_code == 200:
                    routes = (resp.json() or {}).get("routes") or []
                    if routes and routes[0].get("duration") is not None:
                        return max(1, round(float(routes[0]["duration"]) / 60.0))
            elif ors_api_key:
                url = "https://api.openrouteservice.org/v2/directions/foot-walking"
                resp = client.get(
                    url,
                    params={"start": f"{lon1},{lat1}", "end": f"{lon2},{lat2}"},
                    headers={"Authorization": ors_api_key},
                )
                if resp.status_code == 200:
                    features = (resp.json() or {}).get("features") or []
                    if features:
                        dur = ((features[0].get("properties") or {}).get("summary") or {}).get("duration")
                        if dur is not None:
                            return max(1, round(float(dur) / 60.0))
        finally:
            if close_after:
                client.close()
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        logger.debug("Routing fallback to haversine: %s", e)
    return fallback
