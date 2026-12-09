"""Trip record, traveler profile and demo session, stored as JSON files.

The trip record is the only source of truth for bookings (A2/A3 design). Every graph
node and app tool reads it fresh, so the model never has to remember what was booked.
"""
import json
from pathlib import Path

from .config import DATA_DIR, STATE_DIR

DEFAULT_SESSION = {
    "now": "2026-11-04T10:00",
    "share_location": False,
    "location": None,
    "provider_scenario": "normal",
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


def reset_demo(preset: str = "boston", session_update: dict | None = None) -> None:
    """Load a preset trip ('boston' or 'new') and clear provider state."""
    presets = DATA_DIR / "presets"
    save_trip(read_json(presets / f"trip_{preset}.json", {}))
    save_profile(read_json(presets / "profile.json", {}))
    provider = read_json(presets / f"provider_{preset}.json", {"orders": []}) or {"orders": []}
    write_json(STATE_DIR / "provider_state.json",
               {"orders": provider.get("orders", []), "offer_gets": {}, "timeouts_fired": []})
    save_session({**session(), **(session_update or {})})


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
    if order.get("kind") == "hotel":
        stops.append({"date": order.get("check_in"), "time": "15:00", "activity": f"Check in: {order.get('item')}",
                      "place_id": None, "cost_usd": order.get("total_usd"), "status": "booked",
                      "order_id": order.get("order_id")})
    else:
        stops.append({"date": order.get("date"), "time": order.get("time"), "activity": order.get("item"),
                      "place_id": None, "cost_usd": order.get("total_usd"), "status": "booked",
                      "order_id": order.get("order_id")})
    save_trip(t)
    return t


def set_details(**fields) -> dict:
    t = trip()
    for key, value in fields.items():
        if value not in (None, ""):
            t[key] = value
    if t.get("city") and t.get("trip_id") == "TRIP-NEW":
        t["trip_id"] = f"{t['city'][:3].upper()}-{(t.get('start_date') or '2026-01')[:7]}"
    save_trip(t)
    return t


def save_itinerary(stops: list) -> dict:
    t = trip()
    kept = [s for s in t.get("itinerary", []) if s.get("status") == "booked"]
    booked_keys = {(s.get("date"), s.get("time")) for s in kept}
    for s in stops:
        if (s.get("date"), s.get("time")) in booked_keys:
            continue  # never overwrite a confirmed booking
        kept.append({**s, "status": s.get("status", "planned")})
    kept.sort(key=lambda s: (s.get("date") or "", s.get("time") or ""))
    t["itinerary"] = kept
    save_trip(t)
    return t
