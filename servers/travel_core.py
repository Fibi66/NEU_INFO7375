"""Logic behind the travel MCP server: places, routes, weather, venue status, and official URL fetch.

Works in two seamlessly switchable modes:
- Live Global Mode (default when GOOGLE_MAPS_API_KEY is set and session mode != 'demo'):
  Works for ANY destination worldwide with zero hardcoded city list, using:
    * Google Places API (New) for places_search & venue_status
    * Google Routes API for live walk / drive / transit / taxi routes + encoded polylines
    * Open-Meteo Geocoding + 16-day Global Weather API (no key needed)
    * Direct SSRF-safe official webpage reader (fetch_url)
- Demo Sandbox Mode (Boston snapshot in data/*.json):
  Used automatically when no API key is configured, in unit tests, or when a Demo Scenario is active.
"""
import ipaddress
import json
import math
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE_DIR = Path(os.environ.get("TRIP_AGENT_STATE_DIR", ROOT / "demo_state"))

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
INDEX_SOURCE = "Demo places index (OpenStreetMap-style sample data)"
PAGE_SOURCE = "Demo snapshot of the venue's own page (sample data)"
ROUTER_SOURCE = "Demo router estimate (straight-line distance x detour factor)"
WEATHER_DEMO_SOURCE = "Demo forecast (sample data)"
WEATHER_LIVE_SOURCE = "Open-Meteo global forecast API"
PLACES_LIVE_SOURCE = "Google Places API (New)"
ROUTES_LIVE_SOURCE = "Google Routes API"

WALK_KMH, WALK_DETOUR = 4.8, 1.25
TAXI_KMH, ROAD_DETOUR = 20.0, 1.4
TRANSIT_KMH = 18.0
BOSTON = (42.3601, -71.0589)

PLACES_BASE = "https://places.googleapis.com/v1"
ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
SEARCH_FIELD_MASK = ",".join([
    "places.id",
    "places.displayName",
    "places.primaryType",
    "places.types",
    "places.location",
    "places.formattedAddress",
    "places.regularOpeningHours",
    "places.currentOpeningHours",
    "places.businessStatus",
    "places.websiteUri",
    "places.googleMapsUri",
    "places.rating",
    "places.userRatingCount",
    "places.priceLevel",
    "places.accessibilityOptions",
    "places.servesVegetarianFood",
    "places.editorialSummary",
])
DETAIL_FIELD_MASK = SEARCH_FIELD_MASK.replace("places.", "")

_INDOOR_TYPES = {
    "museum", "art_museum", "history_museum", "science_museum", "art_gallery", "aquarium",
    "library", "shopping_mall", "performing_arts_theater", "movie_theater", "restaurant",
    "cafe", "bakery", "bar", "hotel", "lodging", "book_store", "cultural_center",
}
_OUTDOOR_TYPES = {
    "park", "botanical_garden", "zoo", "beach", "hiking_area", "national_park", "plaza",
    "pier", "marina", "amusement_park", "theme_park", "scenic_spot", "garden",
}
_PRICE_MAP = {
    "PRICE_LEVEL_FREE": (0, "Free"),
    "PRICE_LEVEL_INEXPENSIVE": (15, "$"),
    "PRICE_LEVEL_MODERATE": (35, "$$"),
    "PRICE_LEVEL_EXPENSIVE": (75, "$$$"),
    "PRICE_LEVEL_VERY_EXPENSIVE": (130, "$$$$"),
}


class ToolFailure(Exception):
    """Raised for errors the model should read (converted to MCP isError results)."""


def _load(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _read_state_json(name, default=None):
    try:
        return json.loads((STATE_DIR / name).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_state_json(name, data):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def session():
    """Simulated clock, shared location, and live/demo mode written by the UI."""
    return _read_state_json("session.json", {}) or {}


def _trip():
    return _read_state_json("trip.json", {}) or {}


def _gmaps_key() -> str:
    return (os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()


def use_live_data() -> bool:
    """True when live Google/Open-Meteo APIs should be used instead of Boston demo JSON."""
    sess_mode = (session().get("data_mode") or "").strip().lower()
    if sess_mode == "demo":
        return False
    if sess_mode == "live":
        return bool(_gmaps_key())
    env_flag = os.environ.get("LIVE_DATA", "").strip().lower()
    if env_flag in ("0", "false", "no"):
        return False
    if env_flag in ("1", "true", "yes"):
        return bool(_gmaps_key())
    # Default: live whenever GOOGLE_MAPS_API_KEY is present
    return bool(_gmaps_key())


def use_live_weather() -> bool:
    sess_mode = (session().get("data_mode") or "").strip().lower()
    if sess_mode == "demo":
        return os.environ.get("WEATHER_LIVE") == "1"
    if sess_mode == "live":
        return True
    if os.environ.get("WEATHER_LIVE") == "1":
        return True
    return use_live_data()


def now_local():
    s = session()
    if s.get("data_mode") == "live" and not s.get("pin_clock"):
        return datetime.now().strftime("%Y-%m-%dT%H:%M")
    return s.get("now") or datetime.now().strftime("%Y-%m-%dT%H:%M")


def _live_places_cache() -> dict:
    return _read_state_json("live_places_cache.json", {}) or {}


def _cache_live_places(items: list[dict]) -> None:
    if not items:
        return
    cache = _live_places_cache()
    for it in items:
        pid = it.get("place_id")
        if pid and it.get("lat") is not None and it.get("lon") is not None:
            cache[pid] = {
                "place_id": pid,
                "name": it.get("name"),
                "kind": it.get("kind"),
                "lat": float(it["lat"]),
                "lon": float(it["lon"]),
                "address": it.get("address"),
                "indoor": it.get("indoor"),
                "website": it.get("website"),
                "google_maps_url": it.get("google_maps_url"),
                "rating": it.get("rating"),
                "hours_by_day": it.get("hours_by_day"),
            }
    # Keep cache bounded
    if len(cache) > 400:
        keys = list(cache.keys())[-400:]
        cache = {k: cache[k] for k in keys}
    _write_state_json("live_places_cache.json", cache)


def _record_recent_candidates(items: list[dict]) -> None:
    """Save recent search results so the Streamlit map can optionally display discovered pins."""
    if not items:
        return
    slim = [
        {
            "place_id": it.get("place_id"),
            "name": it.get("name"),
            "kind": it.get("kind"),
            "lat": it.get("lat"),
            "lon": it.get("lon"),
            "address": it.get("address"),
            "rating": it.get("rating"),
        }
        for it in items
        if it.get("lat") is not None and it.get("lon") is not None
    ]
    _write_state_json("recent_candidates.json", slim[:20])


def _record_live_route(origin_pt, dest_pt, mode: str, minutes: int, polyline: str | None) -> None:
    routes = _read_state_json("live_routes_cache.json", []) or []
    routes.append({
        "origin": list(origin_pt),
        "destination": list(dest_pt),
        "mode": mode,
        "minutes": minutes,
        "polyline": polyline,
    })
    _write_state_json("live_routes_cache.json", routes[-40:])


def places():
    return _load("boston_places.json")["places"]


def place_by_id(pid):
    raw = (pid or "").strip()
    low = raw.lower()
    # 1. Check live places cache first (exact place_id or name match)
    cache = _live_places_cache()
    if raw in cache:
        p = dict(cache[raw])
        p["id"] = p["place_id"]
        return p
    for v in cache.values():
        if low and low == (v.get("place_id") or "").lower():
            p = dict(v)
            p["id"] = p["place_id"]
            return p
    for v in cache.values():
        nm = (v.get("name") or "").lower()
        if low and nm and (low == nm or low in nm or nm.startswith(low)):
            p = dict(v)
            p["id"] = p["place_id"]
            return p
    # 2. Check demo Boston places
    for p in places():
        if p["id"] == low:
            return p
    for p in places():  # fall back to a name match
        if low and (low in p["name"].lower() or p["name"].lower().startswith(low)):
            return p
    return None


def km(a_lat, a_lon, b_lat, b_lon):
    r = 6371.0
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dphi, dlam = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def walk_minutes(dist_km):
    return max(1, math.ceil(dist_km * WALK_DETOUR / WALK_KMH * 60))


def _hhmm(value):
    """Accept 'HH:MM' or 'YYYY-MM-DDTHH:MM' and return 'HH:MM'."""
    if not value:
        return None
    value = str(value).strip()
    if "T" in value:
        value = value.split("T", 1)[1]
    parts = value.split(":")
    if len(parts) < 2:
        raise ToolFailure(f"Time must look like HH:MM, got {value!r}")
    return f"{int(parts[0]):02d}:{int(parts[1][:2]):02d}"


def _date(value):
    if not value:
        return now_local().split("T")[0]
    value = str(value).strip()
    return value.split("T")[0]


def _add_minutes(hhmm, minutes):
    t = datetime.strptime(hhmm, "%H:%M") + timedelta(minutes=minutes)
    return t.strftime("%H:%M")


def hours_on(place, date_str):
    day = DAYS[datetime.strptime(date_str, "%Y-%m-%d").weekday()]
    spec = place.get("hours", {})
    return spec.get(day, spec.get("default"))


def is_open(spec, hhmm):
    if not spec or spec == "closed":
        return False
    if spec == "24h":
        return True
    start, end = spec.split("-")
    return start <= hhmm < end


def _http_json(method: str, url: str, headers: dict | None = None, body: dict | None = None, timeout: int = 12) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"User-Agent": "NEU-INFO7375-TripAgent/1.0"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="ignore")[:300]
        raise ToolFailure(f"HTTP {exc.code} from {urllib.parse.urlparse(url).hostname}: {err_txt}") from exc
    except Exception as exc:
        raise ToolFailure(f"Network error calling {urllib.parse.urlparse(url).hostname}: {exc}") from exc


def geocode_place(name: str) -> dict | None:
    """Resolve ANY city, landmark, or region on Earth to (lat, lon, name, timezone) with zero hardcoded cities."""
    q = (name or "").strip()
    if not q:
        return None
    cache = _read_state_json("geocode_cache.json", {}) or {}
    key = q.lower()
    if key in cache:
        return cache[key]

    # 1. Try Open-Meteo Geocoding first (fast, free, returns timezone!)
    try:
        params = urllib.parse.urlencode({"name": q, "count": 1, "language": "en", "format": "json"})
        data = _http_json("GET", f"https://geocoding-api.open-meteo.com/v1/search?{params}", timeout=8)
        results = data.get("results") or []
        if results:
            r = results[0]
            label = ", ".join(x for x in [r.get("name"), r.get("admin1"), r.get("country")] if x)
            out = {
                "lat": float(r["latitude"]),
                "lon": float(r["longitude"]),
                "name": label or q,
                "timezone": r.get("timezone") or "auto",
            }
            cache[key] = out
            _write_state_json("geocode_cache.json", cache)
            return out
    except Exception:
        pass

    # 2. Fallback to Google Places Text Search (handles landmarks, neighborhoods, "Big Sur", etc.)
    if _gmaps_key():
        try:
            data = _http_json(
                "POST",
                f"{PLACES_BASE}/places:searchText",
                headers={
                    "X-Goog-Api-Key": _gmaps_key(),
                    "X-Goog-FieldMask": "places.id,places.displayName,places.location,places.formattedAddress",
                },
                body={"textQuery": q, "maxResultCount": 1, "languageCode": "en"},
                timeout=10,
            )
            plist = data.get("places") or []
            if plist:
                p = plist[0]
                loc = p.get("location") or {}
                if loc.get("latitude") is not None and loc.get("longitude") is not None:
                    out = {
                        "lat": float(loc["latitude"]),
                        "lon": float(loc["longitude"]),
                        "name": (p.get("displayName") or {}).get("text") or q,
                        "timezone": "auto",
                    }
                    cache[key] = out
                    _write_state_json("geocode_cache.json", cache)
                    return out
        except Exception:
            pass
    return None


def resolve(point):
    """A place_id, a name, 'lat,lon', or 'current' (the traveler's shared location)."""
    point = str(point or "").strip()
    if point.lower() in ("current", "current_location", "me", "here"):
        s = session()
        loc = s.get("location") if s.get("share_location") else None
        if not loc:
            raise ToolFailure("Location is not shared, so 'current' cannot be used. Ask the traveler where they are.")
        return loc["lat"], loc["lon"], loc.get("label", "current location")
    if "," in point:
        try:
            lat, lon = (float(x) for x in point.split(",", 1))
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                return lat, lon, f"{lat:.4f},{lon:.4f}"
        except ValueError:
            pass
    p = place_by_id(point)
    if p and p.get("lat") is not None and p.get("lon") is not None:
        return float(p["lat"]), float(p["lon"]), p["name"]
    if use_live_data():
        # Try resolving directly via Google Places / Open-Meteo geocoding (biased by current trip city if set)
        trip_city = _trip().get("city")
        q = f"{point}, {trip_city}" if (trip_city and trip_city.lower() not in point.lower()) else point
        geo = geocode_place(q) or geocode_place(point)
        if geo:
            return geo["lat"], geo["lon"], geo["name"]
    raise ToolFailure(f"Unknown place {point!r}. Use a place_id from places_search, 'lat,lon' or 'current'.")


def _tokens(text):
    return {t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if len(t) > 2}


def _normalize_google_place(raw: dict, origin=None) -> dict:
    pid = raw.get("id") or ""
    name = (raw.get("displayName") or {}).get("text") or "Unnamed place"
    loc = raw.get("location") or {}
    lat, lon = loc.get("latitude"), loc.get("longitude")
    primary = raw.get("primaryType") or ""
    types = list(raw.get("types") or [])
    tset = {primary, *types}

    if tset & {"hotel", "lodging", "motel", "resort_hotel", "hostel", "bed_and_breakfast"}:
        kind = "hotel"
    elif tset & {"restaurant", "cafe", "bakery", "bar", "meal_takeaway", "food_court", "coffee_shop"}:
        kind = "restaurant"
    elif tset & {"museum", "art_museum", "history_museum", "science_museum", "art_gallery"}:
        kind = "museum"
    elif "aquarium" in tset:
        kind = "aquarium"
    elif tset & {"park", "national_park", "hiking_area", "beach", "botanical_garden"}:
        kind = "park"
    elif "library" in tset:
        kind = "library"
    elif tset & {"market", "farmers_market"}:
        kind = "market"
    else:
        kind = primary.replace("_", " ") or "landmark"

    indoor = True if (tset & _INDOOR_TYPES) else (False if (tset & _OUTDOOR_TYPES) else None)
    walk = walk_minutes(km(origin[0], origin[1], lat, lon)) if (origin and lat is not None and lon is not None) else None

    reg_hours = raw.get("regularOpeningHours") or raw.get("currentOpeningHours") or {}
    weekday_desc = list(reg_hours.get("weekdayDescriptions") or [])
    hours_by_day = {}
    for line in weekday_desc:
        if ":" in line:
            dname, rest = line.split(":", 1)
            hours_by_day[dname.strip()[:3]] = rest.strip()

    item = {
        "place_id": f"gplace:{pid}" if pid and not pid.startswith("gplace:") else pid,
        "name": name,
        "kind": kind,
        "types": types[:6],
        "address": raw.get("formattedAddress"),
        "indoor": indoor,
        "wheelchair": bool((raw.get("accessibilityOptions") or {}).get("wheelchairAccessibleEntrance")),
        "vegetarian": bool(raw.get("servesVegetarianFood")),
        "lat": lat,
        "lon": lon,
        "rating": raw.get("rating"),
        "review_count": raw.get("userRatingCount"),
        "website": raw.get("websiteUri"),
        "google_maps_url": raw.get("googleMapsUri"),
        "business_status": raw.get("businessStatus"),
    }
    summary = (raw.get("editorialSummary") or {}).get("text")
    if summary:
        item["summary"] = summary
    if walk is not None:
        item["walk_min_from_origin"] = walk
    if hours_by_day:
        item["hours_by_day"] = hours_by_day
    if raw.get("priceLevel") in _PRICE_MAP:
        est_usd, symbol = _PRICE_MAP[raw["priceLevel"]]
        item["price_level"] = symbol
        if kind == "restaurant":
            item["est_meal_usd"] = est_usd
    return item


def _places_search_live(query="", near=None, open_at=None, kind=None, indoor_only=False, vegetarian=False,
                        wheelchair=False, max_walk_min=None, limit=8, city=None):
    origin = resolve(near) if near else None
    trip_city = city or _trip().get("city") or ""

    q_parts = []
    if query:
        q_parts.append(str(query).strip())
    elif kind:
        q_parts.append(f"top {kind}s")
    else:
        q_parts.append("top attractions and restaurants")

    if vegetarian and "vegetarian" not in " ".join(q_parts).lower():
        q_parts.append("vegetarian friendly")
    if indoor_only and "indoor" not in " ".join(q_parts).lower():
        q_parts.append("indoor")
    if kind and kind.lower() not in " ".join(q_parts).lower():
        q_parts.append(kind)
    if not origin and trip_city and trip_city.lower() not in " ".join(q_parts).lower():
        q_parts.append(f"in {trip_city}")
    elif origin and trip_city and not query:
        q_parts.append(f"near {origin[2]}")

    text_query = " ".join(q_parts).strip()
    body = {
        "textQuery": text_query,
        "maxResultCount": min(20, max(8, int(limit) * 2)),
        "languageCode": "en",
    }
    if origin:
        radius_m = min(50000.0, max(1200.0, float(max_walk_min or 30) * 120.0))
        body["locationBias"] = {
            "circle": {
                "center": {"latitude": origin[0], "longitude": origin[1]},
                "radius": radius_m,
            }
        }
    elif trip_city:
        geo = geocode_place(trip_city)
        if geo:
            body["locationBias"] = {
                "circle": {
                    "center": {"latitude": geo["lat"], "longitude": geo["lon"]},
                    "radius": 25000.0,
                }
            }

    data = _http_json(
        "POST",
        f"{PLACES_BASE}/places:searchText",
        headers={
            "X-Goog-Api-Key": _gmaps_key(),
            "X-Goog-FieldMask": SEARCH_FIELD_MASK,
        },
        body=body,
        timeout=12,
    )
    raw_places = data.get("places") or []
    normalized = [_normalize_google_place(p, origin=origin) for p in raw_places]

    # Apply hard filters cleanly
    kept, dropped = [], {"indoor": 0, "vegetarian": 0, "wheelchair": 0, "too_far": 0}
    for item in normalized:
        if indoor_only and item.get("indoor") is False:
            dropped["indoor"] += 1
            continue
        if vegetarian and item.get("kind") == "restaurant" and not item.get("vegetarian"):
            # Keep if query explicitly asked for vegetarian and Google omitted the flag, unless we have plenty
            pass
        if wheelchair and not item.get("wheelchair"):
            dropped["wheelchair"] += 1
            continue
        if max_walk_min is not None and item.get("walk_min_from_origin") is not None:
            if item["walk_min_from_origin"] > int(max_walk_min):
                dropped["too_far"] += 1
                continue
        kept.append(item)

    if not kept and normalized:
        kept = normalized  # avoid returning empty if optional Google flags were sparse

    results = kept[: max(1, int(limit))]
    _cache_live_places(results)
    _record_recent_candidates(results)

    return {
        "query": text_query,
        "origin": origin[2] if origin else (trip_city or None),
        "open_at": open_at,
        "filters_dropped": {k: v for k, v in dropped.items() if v},
        "results": results,
        "source": PLACES_LIVE_SOURCE,
        "fetched_at": now_local(),
        "note": "Live Google Places results. Use venue_status or fetch_url on website for exact ticket prices or holiday closures.",
    }


def places_search(query="", near=None, open_at=None, kind=None, indoor_only=False, vegetarian=False,
                  wheelchair=False, max_walk_min=None, limit=8, city=None):
    """Search places globally via Google Places API (live) or Boston demo snapshot (demo mode)."""
    if use_live_data():
        return _places_search_live(
            query=query, near=near, open_at=open_at, kind=kind,
            indoor_only=indoor_only, vegetarian=vegetarian, wheelchair=wheelchair,
            max_walk_min=max_walk_min, limit=limit, city=city,
        )

    origin = resolve(near) if near else None
    date = hhmm = None
    if open_at:
        date, hhmm = _date(open_at), _hhmm(open_at)
    q = _tokens(query or "")
    kept, dropped = [], {"kind": 0, "indoor": 0, "vegetarian": 0, "wheelchair": 0, "closed": 0, "too_far": 0}
    for p in places():
        if p["kind"] == "hotel" and kind != "hotel":
            continue
        if kind and p["kind"] != kind:
            dropped["kind"] += 1
            continue
        if indoor_only and not p.get("indoor"):
            dropped["indoor"] += 1
            continue
        if vegetarian and not p.get("vegetarian"):
            dropped["vegetarian"] += 1
            continue
        if wheelchair and not p.get("wheelchair"):
            dropped["wheelchair"] += 1
            continue
        walk = walk_minutes(km(origin[0], origin[1], p["lat"], p["lon"])) if origin else None
        if max_walk_min is not None and walk is not None and walk > int(max_walk_min):
            dropped["too_far"] += 1
            continue
        spec = hours_on(p, date) if date else None
        if open_at and not is_open(spec, hhmm):
            dropped["closed"] += 1
            continue
        words = _tokens(" ".join([p["name"], p["kind"], " ".join(p.get("tags", []))]))
        score = 2 * len(q & words) + p.get("popularity", 0) / 20 - (walk or 0) / 10
        kept.append((score, p, walk, spec))
    kept.sort(key=lambda x: -x[0])
    results = []
    for score, p, walk, spec in kept[: max(1, int(limit))]:
        item = {
            "place_id": p["id"], "name": p["name"], "kind": p["kind"], "tags": p.get("tags", []),
            "address": p.get("address"), "indoor": p.get("indoor"), "wheelchair": p.get("wheelchair"),
            "vegetarian": p.get("vegetarian"), "lat": p["lat"], "lon": p["lon"],
        }
        if walk is not None:
            item["walk_min_from_origin"] = walk
        if spec:
            item["index_hours_on_date"] = spec
        if "price_adult_usd" in p:
            item["price_adult_usd"] = p["price_adult_usd"]
        if "avg_meal_usd" in p:
            item["avg_meal_usd"] = p["avg_meal_usd"]
        results.append(item)
    _record_recent_candidates(results)
    return {
        "query": query, "origin": origin[2] if origin else None, "open_at": open_at,
        "filters_dropped": {k: v for k, v in dropped.items() if v}, "results": results,
        "source": INDEX_SOURCE, "fetched_at": now_local(),
        "note": "Index hours can be out of date. Confirm with venue_status before relying on them.",
    }


def _google_directions_url(a, b, mode: str) -> str:
    gmode = {"walk": "walking", "drive": "driving", "taxi": "driving", "transit": "transit"}.get(mode, "walking")
    return (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={a[0]:.6f},{a[1]:.6f}&destination={b[0]:.6f},{b[1]:.6f}&travelmode={gmode}"
    )


def _route_live(a, b, mode: str):
    mode_map = {"walk": "WALK", "drive": "DRIVE", "taxi": "DRIVE", "transit": "TRANSIT"}
    travel_mode = mode_map.get(mode)
    if not travel_mode:
        raise ToolFailure("mode must be walk, drive, taxi, or transit")

    body = {
        "origin": {"location": {"latLng": {"latitude": a[0], "longitude": a[1]}}},
        "destination": {"location": {"latLng": {"latitude": b[0], "longitude": b[1]}}},
        "travelMode": travel_mode,
        "units": "METRIC",
    }
    if travel_mode == "DRIVE":
        body["routingPreference"] = "TRAFFIC_AWARE"

    field_mask = ",".join([
        "routes.duration",
        "routes.distanceMeters",
        "routes.polyline.encodedPolyline",
        "routes.legs.steps.travelMode",
        "routes.legs.steps.transitDetails",
        "routes.travelAdvisory.transitFare",
    ])
    data = _http_json(
        "POST",
        ROUTES_URL,
        headers={
            "X-Goog-Api-Key": _gmaps_key(),
            "X-Goog-FieldMask": field_mask,
        },
        body=body,
        timeout=12,
    )
    routes = data.get("routes") or []
    if not routes:
        return None
    r0 = routes[0]
    dur_s = int(round(float((r0.get("duration") or "0s").rstrip("s"))))
    dist_m = int(r0.get("distanceMeters") or 0)
    minutes = max(1, int(round(dur_s / 60.0)))
    path_km = round(dist_m / 1000.0, 2)
    poly = (r0.get("polyline") or {}).get("encodedPolyline")

    transit_lines = []
    for leg in r0.get("legs") or []:
        for st in leg.get("steps") or []:
            td = st.get("transitDetails")
            if td:
                line = td.get("transitLine") or {}
                short_name = line.get("nameShort") or line.get("name")
                if short_name and short_name not in transit_lines:
                    transit_lines.append(short_name)

    fare = 0.0 if mode in ("walk", "drive") else None
    if mode == "taxi":
        fare = round(3.50 + 2.20 * (path_km / 1.609) + 0.40 * minutes, 2)
    elif mode == "transit":
        tf = (r0.get("travelAdvisory") or {}).get("transitFare") or {}
        if tf.get("units") is not None:
            fare = round(float(tf.get("units", 0)) + float(tf.get("nanos", 0)) / 1e9, 2)

    _record_live_route((a[0], a[1]), (b[0], b[1]), mode, minutes, poly)
    out = {
        "origin": a[2],
        "destination": b[2],
        "mode": mode,
        "minutes": minutes,
        "distance_km": path_km,
        "directions_url": _google_directions_url(a, b, mode),
        "source": ROUTES_LIVE_SOURCE,
        "fetched_at": now_local(),
    }
    if fare is not None:
        out["fare_usd"] = fare
    if transit_lines:
        out["transit_lines"] = transit_lines
    return out


def route(origin, destination, mode="walk", depart_at=None, arrive_by=None, buffer_min=0):
    a, b = resolve(origin), resolve(destination)
    mode = (mode or "walk").lower()
    if mode not in ("walk", "taxi", "transit", "drive"):
        raise ToolFailure("mode must be walk, drive, taxi or transit")

    out = None
    if use_live_data():
        try:
            out = _route_live(a, b, mode)
        except Exception:
            out = None

    if out is None:
        dist = km(a[0], a[1], b[0], b[1])
        if mode == "walk":
            minutes, fare, path_km = walk_minutes(dist), 0.0, dist * WALK_DETOUR
        elif mode in ("taxi", "drive"):
            path_km = dist * ROAD_DETOUR
            minutes = math.ceil((3 if mode == "taxi" else 2) + path_km / TAXI_KMH * 60)
            fare = 0.0 if mode == "drive" else round(3.00 + 2.20 * path_km / 1.609 + 0.40 * minutes, 2)
        else:
            path_km = dist * 1.3
            minutes = math.ceil(8 + path_km / TRANSIT_KMH * 60)
            fare = 2.40
        out = {
            "origin": a[2], "destination": b[2], "mode": mode, "minutes": minutes,
            "distance_km": round(path_km, 1), "fare_usd": fare,
            "directions_url": _google_directions_url(a, b, mode),
            "source": ROUTER_SOURCE, "fetched_at": now_local(),
        }

    minutes = out["minutes"]
    if depart_at:
        start = _hhmm(depart_at)
        out.update({"depart_at": start, "arrive_at": _add_minutes(start, minutes)})
    if arrive_by:
        target, buf = _hhmm(arrive_by), int(buffer_min or 0)
        out.update({"arrive_by": target, "buffer_min": buf,
                    "latest_departure": _add_minutes(target, -(minutes + buf))})
    return out


def _live_weather(date, city=None):
    lat, lon, label, tz = BOSTON[0], BOSTON[1], "Boston", "America/New_York"
    target_city = (city or _trip().get("city") or "").strip()
    if target_city:
        geo = geocode_place(target_city)
        if geo:
            lat, lon, label, tz = geo["lat"], geo["lon"], geo["name"], geo.get("timezone") or "auto"
    elif session().get("share_location") and session().get("location"):
        loc = session()["location"]
        lat, lon, label, tz = loc["lat"], loc["lon"], loc.get("label", "Current location"), "auto"

    params = urllib.parse.urlencode({
        "latitude": round(lat, 4), "longitude": round(lon, 4), "timezone": tz,
        "hourly": "temperature_2m,precipitation_probability", "start_date": date, "end_date": date,
    })
    with urllib.request.urlopen(f"https://api.open-meteo.com/v1/forecast?{params}", timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    hours = data["hourly"]
    hourly = []
    for t, temp, prob in zip(hours["time"], hours["temperature_2m"], hours["precipitation_probability"]):
        h = int(t[11:13])
        if h % 3 == 0 and 6 <= h <= 21:
            hourly.append({"hour": h, "temp_c": temp, "precip_prob": prob,
                           "conditions": "Rain likely" if (prob or 0) >= 60 else "Dry or light showers"})
    wet = [x["hour"] for x in hourly if (x["precip_prob"] or 0) >= 60]
    summary = f"Rain likely around {wet[0]}:00-{wet[-1]}:00" if wet else "Mostly dry"
    temps = [x["temp_c"] for x in hourly if x["temp_c"] is not None]
    hi_c = max(temps) if temps else None
    lo_c = min(temps) if temps else None
    return {
        "date": date,
        "location": label,
        "summary": summary,
        "high_c": hi_c,
        "low_c": lo_c,
        "high_f": round(hi_c * 9 / 5 + 32) if hi_c is not None else None,
        "low_f": round(lo_c * 9 / 5 + 32) if lo_c is not None else None,
        "hourly": hourly,
    }


def weather(date=None, hour=None, city=None):
    date = _date(date)
    result, source = None, WEATHER_DEMO_SOURCE
    if use_live_weather():
        try:
            result, source = _live_weather(date, city=city), WEATHER_LIVE_SOURCE
        except Exception as exc:
            if use_live_data():
                return {
                    "date": date,
                    "location": city or _trip().get("city") or "destination",
                    "available": False,
                    "note": f"Forecast unavailable for {date} (Open-Meteo covers up to 16 days ahead: {type(exc).__name__}).",
                    "source": WEATHER_LIVE_SOURCE,
                    "fetched_at": now_local(),
                }
            source = f"{WEATHER_DEMO_SOURCE}; live call failed ({type(exc).__name__})"
    if result is None:
        day = _load("boston_weather.json")["days"].get(date)
        if not day:
            return {"date": date, "available": False, "note": "No forecast for this date.",
                    "source": source, "fetched_at": now_local()}
        result = {"date": date, **day}
    if hour is not None and result.get("hourly"):
        result["at_hour"] = min(result["hourly"], key=lambda x: abs(x["hour"] - int(hour)))
    result.update({"source": source, "fetched_at": now_local()})
    return result


def venue_status(place_id, date=None):
    date = _date(date)
    raw_id = (place_id or "").strip()

    # Live Google Places lookup for gplace:* IDs (or when in live mode for any non-demo ID)
    if raw_id.startswith("gplace:") or (use_live_data() and not any(p["id"] == raw_id.lower() for p in places())):
        gid = raw_id.removeprefix("gplace:")
        if not raw_id.startswith("gplace:"):
            cached = place_by_id(raw_id)
            if cached and str(cached.get("place_id", "")).startswith("gplace:"):
                gid = str(cached["place_id"]).removeprefix("gplace:")
            else:
                # Resolve by live text search
                found = _places_search_live(query=raw_id, limit=1)
                if not found["results"]:
                    raise ToolFailure(f"Unknown place {place_id!r}. Search with places_search first.")
                gid = found["results"][0]["place_id"].removeprefix("gplace:")

        detail = _http_json(
            "GET",
            f"{PLACES_BASE}/places/{urllib.parse.quote(gid)}?languageCode=en",
            headers={
                "X-Goog-Api-Key": _gmaps_key(),
                "X-Goog-FieldMask": DETAIL_FIELD_MASK,
            },
            timeout=12,
        )
        norm = _normalize_google_place(detail)
        _cache_live_places([norm])
        dow = DAYS[datetime.strptime(date, "%Y-%m-%d").weekday()]
        hours_day = (norm.get("hours_by_day") or {}).get(dow)
        bstatus = norm.get("business_status") or "OPERATIONAL"
        open_day = bstatus == "OPERATIONAL" and (not hours_day or "closed" not in hours_day.lower())
        out = {
            "place_id": norm["place_id"],
            "name": norm["name"],
            "date": date,
            "business_status": bstatus,
            "open_on_date": open_day,
            "hours": hours_day or "Check official website",
            "all_hours": norm.get("hours_by_day") or {},
            "address": norm.get("address"),
            "rating": norm.get("rating"),
            "review_count": norm.get("review_count"),
            "website": norm.get("website"),
            "google_maps_url": norm.get("google_maps_url"),
            "summary": norm.get("summary"),
            "source": PLACES_LIVE_SOURCE,
            "fetched_at": now_local(),
        }
        if norm.get("est_meal_usd") is not None:
            out["est_meal_usd"] = norm["est_meal_usd"]
        return out

    # Demo Boston snapshot path
    p = place_by_id(place_id)
    if not p:
        raise ToolFailure(f"Unknown place {place_id!r}. Use a place_id from places_search.")
    page = _load("boston_venue_pages.json")["pages"].get(p["id"], {})
    notice = page.get("closures", {}).get(date)
    spec = hours_on(p, date)
    open_day = notice is None and spec not in (None, "closed")
    out = {
        "place_id": p["id"], "name": p["name"], "date": date, "open_on_date": open_day,
        "hours": "closed" if notice else spec, "notice": notice,
        "last_updated": page.get("last_updated"), "source": PAGE_SOURCE, "fetched_at": now_local(),
    }
    now = now_local()
    if now.startswith(date) and "T" in now:
        out["open_now"] = open_day and is_open(spec, _hhmm(now))
        out["checked_at"] = _hhmm(now)
    if "price_adult_usd" in page or "price_adult_usd" in p:
        out["ticket_price_adult_usd"] = page.get("price_adult_usd", p.get("price_adult_usd"))
    if "avg_meal_usd" in p:
        out["avg_meal_usd"] = p["avg_meal_usd"]
    return out


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self._skip = 0
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data):
        if self._skip == 0:
            t = data.strip()
            if t:
                self.chunks.append(t)


def _is_public_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith((".local", ".internal")):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
    except Exception:
        return False
    return True


def fetch_url(url: str, max_chars: int = 3500) -> dict:
    """Read text from a public official venue or tourism webpage (SSRF-protected)."""
    u = (url or "").strip()
    if not _is_public_url(u):
        raise ToolFailure(f"Blocked non-public or invalid URL: {u!r}")
    req = urllib.request.Request(
        u,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; NEU-TripAgent/1.0)",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read(250_000).decode("utf-8", errors="ignore")
    except Exception as exc:
        raise ToolFailure(f"Could not fetch {u}: {exc}") from exc

    parser = _TextExtractor()
    parser.feed(raw)
    text = re.sub(r"\s+", " ", " ".join(parser.chunks)).strip()
    return {
        "url": u,
        "text": text[: max(500, min(int(max_chars), 6000))],
        "source": f"Official webpage ({urllib.parse.urlparse(u).hostname})",
        "fetched_at": now_local(),
    }
