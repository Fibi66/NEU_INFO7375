"""Tests for live global city-free data (Google Places, Google Routes, Open-Meteo, Hotels) and Map view.

Run: python tests/test_live_global.py
Skips live API assertions cleanly if GOOGLE_MAPS_API_KEY is not set; always tests map rendering & polyline decoding.
"""
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Load local .env if present (without requiring python-dotenv)
env_path = ROOT / ".env"
if env_path.exists():
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

TMP = tempfile.mkdtemp(prefix="trip-agent-live-test-")
os.environ["TRIP_AGENT_STATE_DIR"] = TMP
sys.path[:0] = [str(ROOT), str(ROOT / "servers")]

import booking_core  # noqa: E402
import travel_core  # noqa: E402
from agent import map_view, store  # noqa: E402


def test_map_html_and_polyline_decoder():
    pts = map_view.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
    assert len(pts) == 3
    assert abs(pts[0][0] - 38.5) < 0.01 and abs(pts[0][1] - (-120.2)) < 0.01

    stops = [
        {"date": "2026-12-14", "time": "10:00", "activity": "Kiyomizu-dera", "lat": 34.9949, "lon": 135.7850, "status": "planned", "cost_usd": 4.0},
        {"date": "2026-12-14", "time": "12:30", "activity": "Nishiki Market", "lat": 35.0050, "lon": 135.7649, "status": "planned"},
        {"date": "2026-12-14", "time": "15:00", "activity": "Check in: Thousand Kyoto", "kind": "hotel", "lat": 34.9866, "lon": 135.7606, "status": "booked", "cost_usd": 420.0},
    ]
    html = map_view.build_map_html(stops, routes=[{"polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@", "mode": "walk"}])
    assert "Kiyomizu-dera" in html
    assert "Nishiki Market" in html
    assert "World_Street_Map" in html
    assert "Open in Google Maps" in html


def test_live_global_kyoto_no_city_registry():
    if not os.environ.get("GOOGLE_MAPS_API_KEY"):
        print("skip test_live_global_kyoto_no_city_registry (no GOOGLE_MAPS_API_KEY)")
        return

    store.reset_live()
    tomorrow = (date.today() + timedelta(days=2)).isoformat()
    checkout = (date.today() + timedelta(days=4)).isoformat()
    store.set_details(city="Kyoto", start_date=tomorrow, end_date=checkout, travelers=2, budget_usd=2500)

    # 1. Global Places Search (zero hardcoded city registry!)
    res = travel_core.places_search("temples and shrines", city="Kyoto", limit=5)
    assert res["source"] == travel_core.PLACES_LIVE_SOURCE
    assert len(res["results"]) >= 3
    p0, p1 = res["results"][0], res["results"][1]
    assert p0["place_id"].startswith("gplace:") and p0["lat"] is not None

    # 2. Live Venue Status
    vs = travel_core.venue_status(p0["place_id"], tomorrow)
    assert vs["source"] == travel_core.PLACES_LIVE_SOURCE
    assert vs["name"]

    # 3. Live Route with real Google Routes API + polyline cached
    rt = travel_core.route(p0["place_id"], p1["place_id"], mode="transit")
    assert rt["minutes"] >= 1 and rt["directions_url"].startswith("https://www.google.com/maps/dir/")

    # 4. Global Open-Meteo Weather for Kyoto
    w = travel_core.weather(tomorrow, city="Kyoto")
    assert w["source"] == travel_core.WEATHER_LIVE_SOURCE
    assert "Kyoto" in (w.get("location") or "")

    # 5. Live Global Hotel Offers + booking carry-over of lat/lon
    hres = booking_core.offers_search("hotel", city="Kyoto", check_in=tomorrow, check_out=checkout, guests=2)
    assert hres["count"] >= 2
    first_offer = hres["offers"][0]
    assert first_offer["offer_id"].startswith("live_htl_") and first_offer["lat"] is not None

    # 6. Save itinerary auto-hydrates coordinates for the Map!
    saved = store.save_itinerary([
        {"date": tomorrow, "time": "09:30", "activity": p0["name"], "place_id": p0["place_id"]},
        {"date": tomorrow, "time": "13:00", "activity": p1["name"], "place_id": p1["place_id"]},
    ])
    assert all(s.get("lat") is not None and s.get("lon") is not None for s in saved["itinerary"])
    html = map_view.build_map_html(saved["itinerary"], routes=store.live_routes_cache())
    assert p0["name"] in html


if __name__ == "__main__":
    for fn in (test_map_html_and_polyline_decoder, test_live_global_kyoto_no_city_registry):
        fn()
        print("ok ", fn.__name__)
    print("live global & map tests passed")
