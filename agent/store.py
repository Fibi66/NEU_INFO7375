"""Trip record, traveler profile and session state, stored as JSON files.

The trip record is the only source of truth for bookings and planned stops. Every graph
node, app tool, and the live Streamlit map read it fresh.
"""
import json
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR, STATE_DIR

DEFAULT_SESSION = {
    "now": "2026-11-04T10:00",
    "share_location": False,
    "location": None,
    "provider_scenario": "normal",
    "data_mode": "demo",  # "live" (real Google Places/Routes/Open-Meteo globally) or "demo" (Boston snapshot)
}


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def trip() -> dict:
    return read_json(STATE_DIR / "trip.json", {}) or {}


def save_trip(t: dict) -> None:
    write_json(STATE_DIR / "trip.json", t)


def profile() -> dict:
    return read_json(STATE_DIR / "profile.json", {}) or {}


def save_profile(p: dict) -> None:
    write_json(STATE_DIR / "profile.json", p)


def session() -> dict:
    return {**DEFAULT_SESSION, **(read_json(STATE_DIR / "session.json", {}) or {})}


def save_session(s: dict) -> None:
    write_json(STATE_DIR / "session.json", {**DEFAULT_SESSION, **s})


def places() -> list:
    return (read_json(DATA_DIR / "boston_places.json", {}) or {}).get("places", [])


def live_places_cache() -> dict:
    return read_json(STATE_DIR / "live_places_cache.json", {}) or {}


def recent_candidates() -> list:
    return read_json(STATE_DIR / "recent_candidates.json", []) or []


def live_routes_cache() -> list:
    return read_json(STATE_DIR / "live_routes_cache.json", []) or []


def _lookup_place_coords(place_id: str | None, activity: str | None) -> dict | None:
    """Hydrate lat/lon/address/kind/url from live_places_cache or Boston demo places."""
    cache = live_places_cache()
    pid = (place_id or "").strip()
    act = (activity or "").strip().lower()

    if pid and pid in cache:
        return cache[pid]
    if pid:
        low_pid = pid.lower()
        for v in cache.values():
            if (v.get("place_id") or "").lower() == low_pid:
                return v
    if act:
        for v in cache.values():
            nm = (v.get("name") or "").lower()
            if nm and (nm in act or act in nm):
                return v
    # Fall back to Boston demo places
    for p in places():
        if pid and p["id"] == pid.lower():
            return p
    if act:
        for p in places():
            nm = p["name"].lower()
            if nm in act or act in nm:
                return p
    return None


def reset_demo(preset: str = "boston", session_update: dict | None = None) -> None:
    """Load a preset demo trip ('boston' or 'new') and clear provider/map caches."""
    presets = DATA_DIR / "presets"
    save_trip(read_json(presets / f"trip_{preset}.json", {}))
    save_profile(read_json(presets / "profile.json", {}))
    provider = read_json(presets / f"provider_{preset}.json", {"orders": []}) or {"orders": []}
    write_json(STATE_DIR / "provider_state.json",
               {"orders": provider.get("orders", []), "offer_gets": {}, "timeouts_fired": []})
    write_json(STATE_DIR / "recent_candidates.json", [])
    write_json(STATE_DIR / "live_routes_cache.json", [])
    merged = {**session(), "data_mode": "demo", **(session_update or {})}
    save_session(merged)


def reset_live(session_update: dict | None = None) -> None:
    """Start a clean, city-free Live Global trip session (real Google Places, Routes, Weather & Map)."""
    presets = DATA_DIR / "presets"
    empty_trip = {
        "trip_id": "TRIP-LIVE",
        "city": None,
        "start_date": None,
        "end_date": None,
        "travelers": 2,
        "budget_usd": None,
        "orders": [],
        "itinerary": [],
    }
    save_trip(empty_trip)
    if not profile():
        save_profile(read_json(presets / "profile.json", {}) or {"party_size": 2, "walking_limit_min": 20})
    write_json(STATE_DIR / "provider_state.json", {"orders": [], "offer_gets": {}, "timeouts_fired": []})
    write_json(STATE_DIR / "recent_candidates.json", [])
    write_json(STATE_DIR / "live_routes_cache.json", [])
    write_json(STATE_DIR / "live_offers_cache.json", {})
    save_session({
        "now": datetime.now().strftime("%Y-%m-%dT%H:%M"),
        "share_location": False,
        "location": None,
        "provider_scenario": "normal",
        "data_mode": "live",
        **(session_update or {}),
    })


def budget_summary(t: dict):
    """(budget, spent on confirmed orders, remaining). Calculated, never recalled."""
    budget = t.get("budget_usd")
    spent = round(sum(float(o.get("total_usd") or 0) for o in t.get("orders", []) if o.get("status") == "confirmed"), 2)
    remaining = round(float(budget) - spent, 2) if budget is not None else None
    return budget, spent, remaining


def add_order(order: dict) -> dict:
    """Record a confirmed order once (deduplicated by idempotency key) and link the itinerary."""
    t = trip()
    orders = t.setdefault("orders", [])
    if any(o.get("idempotency_key") == order.get("idempotency_key") for o in orders):
        return t
    orders.append(order)
    stops = t.setdefault("itinerary", [])
    lat, lon, addr = order.get("lat"), order.get("lon"), order.get("address")
    if lat is None or lon is None:
        meta = _lookup_place_coords(order.get("place_id"), order.get("item"))
        if meta:
            lat, lon = meta.get("lat"), meta.get("lon")
            addr = addr or meta.get("address")

    if order.get("kind") == "hotel":
        stops.append({
            "date": order.get("check_in"), "time": "15:00", "activity": f"Check in: {order.get('item')}",
            "place_id": order.get("place_id"), "kind": "hotel", "lat": lat, "lon": lon, "address": addr,
            "cost_usd": order.get("total_usd"), "status": "booked", "order_id": order.get("order_id"),
        })
    else:
        stops.append({
            "date": order.get("date"), "time": order.get("time"), "activity": order.get("item"),
            "place_id": order.get("place_id"), "kind": "visit", "lat": lat, "lon": lon, "address": addr,
            "cost_usd": order.get("total_usd"), "status": "booked", "order_id": order.get("order_id"),
        })
    save_trip(t)
    return t


def set_details(**fields) -> dict:
    t = trip()
    for key, value in fields.items():
        if value not in (None, ""):
            t[key] = value
    if t.get("city") and t.get("trip_id") in ("TRIP-NEW", "TRIP-LIVE"):
        prefix = "".join(ch for ch in t["city"].upper() if ch.isalpha())[:3] or "TRP"
        t["trip_id"] = f"{prefix}-{(t.get('start_date') or '2026-01')[:7]}"
    save_trip(t)
    return t


def save_itinerary(stops: list) -> dict:
    t = trip()
    kept = [s for s in t.get("itinerary", []) if s.get("status") == "booked"]
    booked_keys = {(s.get("date"), s.get("time")) for s in kept}
    for s in stops:
        if (s.get("date"), s.get("time")) in booked_keys:
            continue  # never overwrite a confirmed booking
        item = {**s, "status": s.get("status", "planned")}
        if item.get("lat") is None or item.get("lon") is None:
            meta = _lookup_place_coords(item.get("place_id"), item.get("activity"))
            if meta:
                item["lat"] = meta.get("lat")
                item["lon"] = meta.get("lon")
                item.setdefault("address", meta.get("address"))
                item.setdefault("kind", meta.get("kind"))
                if meta.get("google_maps_url"):
                    item.setdefault("google_maps_url", meta["google_maps_url"])
        kept.append(item)
    kept.sort(key=lambda s: (s.get("date") or "", s.get("time") or ""))
    t["itinerary"] = kept
    save_trip(t)
    return t
