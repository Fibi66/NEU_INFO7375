"""Logic behind the booking MCP server: global live hotel discovery + provider sandbox.

In Live Global Mode (when GOOGLE_MAPS_API_KEY is configured and session data_mode != 'demo'):
  * Searches real hotels anywhere in the world via Google Places API (New) with coordinates, ratings,
    addresses, and official websites, cached in STATE_DIR/live_offers_cache.json so approval, re-check,
    and idempotent sandbox booking work for ANY city and ANY dates.
In Demo Mode (Boston snapshot / unit tests):
  * Uses data/offers.json with full fault-injection scenarios ('normal', 'price_change', 'timeout').
"""
import hashlib
import json
import os
from datetime import date as _date_cls, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STATE_DIR = Path(os.environ.get("TRIP_AGENT_STATE_DIR", ROOT / "demo_state"))
SOURCE = "Demo provider sandbox (fictional offers and prices)"
LIVE_HOTEL_SOURCE = "Google Places (live hotel listing; estimated sandbox rate — confirm live price on official site)"
PRICE_RISE = 1.075

_NIGHTLY_BY_SYMBOL = {
    "$": 115.0,
    "$$": 195.0,
    "$$$": 340.0,
    "$$$$": 560.0,
}


class ToolFailure(Exception):
    """Raised for errors the model or the graph should read (MCP isError results)."""


def _session():
    try:
        return json.loads((STATE_DIR / "session.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _trip():
    try:
        return json.loads((STATE_DIR / "trip.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _now():
    s = _session()
    if s.get("data_mode") == "live" and not s.get("pin_clock"):
        return datetime.now().strftime("%Y-%m-%dT%H:%M")
    return s.get("now") or datetime.now().strftime("%Y-%m-%dT%H:%M")


def _scenario():
    return _session().get("provider_scenario", "normal")


def _state_path():
    return STATE_DIR / "provider_state.json"


def _live_offers_path():
    return STATE_DIR / "live_offers_cache.json"


def _load_live_offers() -> dict:
    try:
        return json.loads(_live_offers_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_live_offers(mapping: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _live_offers_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(mapping, indent=2), encoding="utf-8")
    tmp.replace(_live_offers_path())


def _load_state():
    try:
        st = json.loads(_state_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.setdefault("orders", [])
    st.setdefault("offer_gets", {})
    st.setdefault("timeouts_fired", [])
    return st


def _save_state(st):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
    tmp.replace(_state_path())


def _offers():
    return json.loads((DATA / "offers.json").read_text(encoding="utf-8"))["offers"]


def _find(offer_id):
    live = _load_live_offers()
    if offer_id in live:
        return live[offer_id]
    for o in _offers():
        if o["offer_id"] == offer_id:
            return o
    return None


def _current(offer, st):
    o = dict(offer)
    if _scenario() == "price_change" and st["offer_gets"].get(o["offer_id"], 0) >= 2:
        o["total_usd"] = round(o["total_usd"] * PRICE_RISE, 2)
        o["taxes_fees_usd"] = round(o.get("taxes_fees_usd", 0) * PRICE_RISE, 2)
        o["price_changed_since_first_quote"] = True
    return o


def _nights(check_in: str | None, check_out: str | None) -> int:
    try:
        if check_in and check_out:
            return max(1, (_date_cls.fromisoformat(check_out) - _date_cls.fromisoformat(check_in)).days)
    except ValueError:
        pass
    return 2


def _live_hotel_offers(city: str, check_in: str | None, check_out: str | None, guests: int) -> dict | None:
    try:
        import travel_core  # sibling module in servers/
    except ImportError:
        from servers import travel_core
    if not travel_core.use_live_data():
        return None

    target_city = (city or _trip().get("city") or "").strip()
    if not target_city:
        return None

    res = travel_core.places_search(query=f"top hotels in {target_city}", kind="hotel", limit=6, city=target_city)
    places_found = res.get("results") or []
    if not places_found:
        return None

    t = _trip()
    ci = check_in or t.get("start_date") or datetime.now().strftime("%Y-%m-%d")
    co = check_out or t.get("end_date")
    nights = _nights(ci, co)
    if not co:
        co = _date_cls.fromordinal(_date_cls.fromisoformat(ci).toordinal() + nights).isoformat()

    st = _load_state()
    live_cache = _load_live_offers()
    offers = []
    for idx, p in enumerate(places_found):
        sym = p.get("price_level") or ("$$$" if (p.get("rating") or 0) >= 4.6 else "$$")
        nightly = _NIGHTLY_BY_SYMBOL.get(sym, 210.0) + (idx * 12.0)
        subtotal = round(nightly * nights, 2)
        taxes = round(subtotal * 0.14, 2)
        total = round(subtotal + taxes, 2)
        oid = "live_htl_" + hashlib.sha1(f"{p['place_id']}|{ci}|{co}".encode("utf-8")).hexdigest()[:8]
        offer = {
            "offer_id": oid,
            "kind": "hotel",
            "city": target_city,
            "provider": "Direct / Official Hotel (Sandbox)",
            "item": p["name"],
            "place_id": p["place_id"],
            "address": p.get("address"),
            "lat": p.get("lat"),
            "lon": p.get("lon"),
            "rating": p.get("rating"),
            "review_count": p.get("review_count"),
            "website": p.get("website"),
            "google_maps_url": p.get("google_maps_url"),
            "check_in": ci,
            "check_out": co,
            "nights": nights,
            "guests": guests,
            "nightly_est_usd": round(nightly, 2),
            "taxes_fees_usd": taxes,
            "total_usd": total,
            "cancellation": "Free cancellation until 48h before check-in (verify exact policy on official website)",
            "available": True,
            "is_estimate": True,
        }
        live_cache[oid] = offer
        offers.append(_current(offer, st))

    _save_live_offers(live_cache)
    offers.sort(key=lambda o: o["total_usd"])
    return {
        "offers": offers,
        "count": len(offers),
        "currency": "USD",
        "totals_include": "estimated room + 14% taxes (verify exact live rate on official hotel site or via web search)",
        "source": LIVE_HOTEL_SOURCE,
        "fetched_at": _now(),
    }


def offers_search(kind, city="Boston", check_in=None, check_out=None, date=None, place_id=None, guests=2):
    kind = (kind or "").lower()
    if kind not in ("hotel", "ticket"):
        raise ToolFailure("kind must be 'hotel' or 'ticket'")

    target_city = (city or _trip().get("city") or "Boston").strip()
    if kind == "hotel":
        live_res = _live_hotel_offers(target_city, check_in, check_out, guests)
        if live_res is not None:
            return live_res

    st = _load_state()
    found = []
    for o in _offers():
        if o["kind"] != kind or o["city"].lower() != target_city.lower():
            continue
        if kind == "hotel" and ((check_in and o["check_in"] != check_in) or (check_out and o["check_out"] != check_out)):
            continue
        if kind == "ticket" and ((date and o["date"] != date) or (place_id and o["place_id"] != place_id)):
            continue
        if guests and o.get("guests") and int(guests) > o["guests"]:
            continue
        found.append(_current(o, st))
    found.sort(key=lambda o: o["total_usd"])
    out = {"offers": found, "count": len(found), "currency": "USD", "totals_include": "taxes and fees",
           "source": SOURCE, "fetched_at": _now()}
    if not found:
        out["note"] = (
            f"No pre-loaded sandbox {kind} offers matched {target_city}. "
            "Use places_search + venue_status + fetch_url / web search to verify live ticket prices or official booking links."
        )
    return out


def offer_get(offer_id):
    """Fresh quote for one offer. Used by the app before and after the traveler approves."""
    st = _load_state()
    base = _find(offer_id)
    if not base:
        raise ToolFailure(f"UNKNOWN_OFFER: {offer_id}")
    src = LIVE_HOTEL_SOURCE if str(offer_id).startswith("live_") else SOURCE
    st["offer_gets"][offer_id] = st["offer_gets"].get(offer_id, 0) + 1
    _save_state(st)
    return {"offer": _current(base, st), "source": src, "fetched_at": _now()}


def _confirmation(provider, key):
    prefix = "".join(c for c in provider if c.isupper())[:3] or "ORD"
    return f"{prefix}-{hashlib.sha1(key.encode()).hexdigest()[:5].upper()}"


def purchase(offer_id, quantity, idempotency_key, approved_total):
    """Buy an offer. Idempotent per key; refuses if the total differs from the approved one."""
    st = _load_state()
    src = LIVE_HOTEL_SOURCE if str(offer_id).startswith("live_") else SOURCE
    for o in st["orders"]:
        if o.get("idempotency_key") == idempotency_key:
            return {"order": o, "replayed": True, "source": src, "fetched_at": _now()}
    base = _find(offer_id)
    if not base:
        raise ToolFailure(f"UNKNOWN_OFFER: {offer_id}")
    cur = _current(base, st)
    quantity = max(1, int(quantity))
    total = round(cur["total_usd"] * quantity, 2)
    if abs(total - float(approved_total)) > 0.005:
        raise ToolFailure(f"PRICE_CHANGED: current total is ${total:.2f}, approved ${float(approved_total):.2f}. Nothing was charged.")
    order = {
        "order_id": f"ord_{hashlib.sha1(idempotency_key.encode()).hexdigest()[:8]}",
        "confirmation": _confirmation(cur["provider"], idempotency_key),
        "provider": cur["provider"], "item": cur["item"], "offer_id": offer_id, "kind": cur["kind"],
        "place_id": cur.get("place_id"), "lat": cur.get("lat"), "lon": cur.get("lon"),
        "address": cur.get("address"), "website": cur.get("website"),
        "date": cur.get("date") or cur.get("check_in"), "time": cur.get("time"),
        "check_in": cur.get("check_in"), "check_out": cur.get("check_out"),
        "quantity": quantity, "total_usd": total, "cancellation": cur["cancellation"],
        "status": "confirmed", "idempotency_key": idempotency_key, "created_at": _now(),
    }
    st["orders"].append(order)
    if _scenario() == "timeout" and idempotency_key not in st["timeouts_fired"]:
        st["timeouts_fired"].append(idempotency_key)
        _save_state(st)
        raise ToolFailure("TIMEOUT: the provider did not confirm within 10 s. The order may or may not exist. "
                          "Call order_lookup with the same idempotency_key before any retry.")
    _save_state(st)
    return {"order": order, "source": src, "fetched_at": _now()}


def order_lookup(idempotency_key=None, offer_id=None):
    st = _load_state()
    orders = [o for o in st["orders"]
              if (not idempotency_key or o.get("idempotency_key") == idempotency_key)
              and (not offer_id or o.get("offer_id") == offer_id)]
    return {"orders": orders, "count": len(orders), "source": SOURCE, "fetched_at": _now()}
