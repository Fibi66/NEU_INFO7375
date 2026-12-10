"""Self-contained interactive Leaflet map builder for Streamlit (zero extra pip dependencies).

Renders:
- Numbered itinerary stop markers colored per day (with hotel 'H' marker & booked badges)
- Actual decoded Google Routes polylines when available, or clean dashed day-route polylines
- Optional shared 'You' location marker & recently discovered candidate pins
- Clickable popups with address, cost, and direct Google Maps links
"""
from __future__ import annotations

import json
from typing import Any

DAY_COLORS = ["#17695A", "#24539C", "#B45309", "#7C3AED", "#BE123C", "#0F766E"]


def decode_polyline(encoded: str) -> list[list[float]]:
    """Decode a Google Routes encoded polyline string into [[lat, lon], ...]."""
    if not encoded:
        return []
    coords: list[list[float]] = []
    idx, lat, lon = 0, 0, 0
    length = len(encoded)
    while idx < length:
        for is_lon in (False, True):
            shift, result = 0, 0
            while idx < length:
                b = ord(encoded[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += delta
            else:
                lat += delta
        coords.append([round(lat / 1e5, 6), round(lon / 1e5, 6)])
    return coords


def build_map_html(
    stops: list[dict[str, Any]],
    *,
    selected_date: str | None = None,
    candidates: list[dict[str, Any]] | None = None,
    routes: list[dict[str, Any]] | None = None,
    current_location: dict[str, Any] | None = None,
    height_px: int = 440,
) -> str:
    """Return an embeddable HTML snippet containing an interactive Leaflet map."""
    dates = sorted({s.get("date") for s in stops if s.get("date")})
    date_color = {d: DAY_COLORS[i % len(DAY_COLORS)] for i, d in enumerate(dates)}

    visible_stops = [
        s for s in stops
        if s.get("lat") is not None and s.get("lon") is not None
        and (not selected_date or s.get("date") == selected_date)
    ]

    markers = []
    day_paths: dict[str, list[list[float]]] = {}
    pin_num = 1
    for s in visible_stops:
        lat, lon = float(s["lat"]), float(s["lon"])
        d = s.get("date") or "day"
        is_hotel = s.get("kind") == "hotel" or str(s.get("activity", "")).lower().startswith("check in:")
        color = "#1D4ED8" if is_hotel else date_color.get(d, DAY_COLORS[0])
        label = "H" if is_hotel else str(pin_num)
        if not is_hotel:
            pin_num += 1
            day_paths.setdefault(d, []).append([lat, lon])

        gmaps_url = s.get("google_maps_url") or f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"
        markers.append({
            "lat": lat,
            "lon": lon,
            "label": label,
            "color": color,
            "is_hotel": is_hotel,
            "title": s.get("activity") or "Stop",
            "date": s.get("date") or "",
            "time": s.get("time") or "",
            "status": s.get("status") or "planned",
            "cost": s.get("cost_usd"),
            "address": s.get("address") or "",
            "notes": s.get("notes") or "",
            "url": gmaps_url,
        })

    # Candidate markers (excluding already-plotted itinerary stops)
    stop_coords = {(round(m["lat"], 4), round(m["lon"], 4)) for m in markers}
    cand_markers = []
    for c in (candidates or []):
        if c.get("lat") is None or c.get("lon") is None:
            continue
        lat, lon = float(c["lat"]), float(c["lon"])
        if (round(lat, 4), round(lon, 4)) in stop_coords:
            continue
        cand_markers.append({
            "lat": lat,
            "lon": lon,
            "name": c.get("name") or "Candidate",
            "kind": c.get("kind") or "",
            "address": c.get("address") or "",
            "rating": c.get("rating"),
            "url": f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}",
        })

    # Decoded real polylines (if any match visible stops)
    decoded_routes = []
    for r in (routes or []):
        poly = r.get("polyline")
        if poly:
            pts = decode_polyline(poly)
            if len(pts) >= 2:
                decoded_routes.append({"pts": pts, "mode": r.get("mode", "walk")})

    payload = {
        "markers": markers,
        "day_paths": [{"date": d, "color": date_color.get(d, DAY_COLORS[0]), "pts": pts} for d, pts in day_paths.items() if len(pts) >= 2],
        "decoded_routes": decoded_routes,
        "candidates": cand_markers,
        "current_location": current_location,
    }
    data_json = json.dumps(payload)

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css" />
<style>
  html, body, #map {{ margin: 0; padding: 0; width: 100%; height: {height_px}px; border-radius: 12px; overflow: hidden; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  .pin {{
    width: 28px; height: 28px; border-radius: 999px; color: #fff; border: 2.5px solid #fff;
    font-size: 12px; font-weight: 800; display: flex; align-items: center; justify-content: center;
    box-shadow: 0 3px 8px rgba(0,0,0,0.28);
  }}
  .pin.hotel {{ border-radius: 8px; }}
  .pin.you {{
    width: 18px; height: 18px; background: #DC2626; border: 3px solid #fff;
    box-shadow: 0 0 0 6px rgba(220,38,38,0.25);
  }}
  .pin.cand {{
    width: 14px; height: 14px; background: #64748B; border: 2px solid #fff; opacity: 0.85;
  }}
  .pop-title {{ font-weight: 700; font-size: 13px; color: #1C2321; margin-bottom: 2px; }}
  .pop-meta {{ font-size: 11.5px; color: #5E6763; margin-bottom: 4px; }}
  .pop-link {{ font-size: 11.5px; font-weight: 600; color: #17695A; text-decoration: none; }}
</style>
</head>
<body>
<div id="map"></div>
<script src="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
  const DATA = {data_json};
  const map = L.map("map", {{ zoomControl: true }});
  L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{{z}}/{{y}}/{{x}}", {{
    maxZoom: 19,
    attribution: "&copy; Esri"
  }}).addTo(map);

  const bounds = [];

  function esc(s) {{
    return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
  }}

  // 1. Real decoded route polylines (soft solid) or dashed per-day connectors
  if (DATA.decoded_routes.length && DATA.markers.length) {{
    for (const r of DATA.decoded_routes) {{
      L.polyline(r.pts, {{ color: "#17695A", weight: 3.5, opacity: 0.65 }}).addTo(map);
    }}
  }}
  for (const dp of DATA.day_paths) {{
    L.polyline(dp.pts, {{ color: dp.color, weight: 3, opacity: 0.72, dashArray: "6 6" }}).addTo(map);
  }}

  // 2. Discovered candidate pins (subtle)
  for (const c of DATA.candidates) {{
    const icon = L.divIcon({{ className: "", html: `<div class="pin cand"></div>`, iconSize: [14,14], iconAnchor: [7,7] }});
    const rating = c.rating ? ` · ★ ${{c.rating}}` : "";
    const html = `<div class="pop-title">${{esc(c.name)}}</div>`
      + `<div class="pop-meta">${{esc(c.kind)}}${{rating}}</div>`
      + (c.address ? `<div class="pop-meta">${{esc(c.address)}}</div>` : "")
      + `<a class="pop-link" href="${{esc(c.url)}}" target="_blank" rel="noopener">Open in Google Maps ↗</a>`;
    L.marker([c.lat, c.lon], {{ icon }}).bindPopup(html).addTo(map);
    if (!DATA.markers.length) bounds.push([c.lat, c.lon]);
  }}

  // 3. Shared current location pin
  if (DATA.current_location && DATA.current_location.lat != null) {{
    const cl = DATA.current_location;
    const icon = L.divIcon({{ className: "", html: `<div class="pin you"></div>`, iconSize: [18,18], iconAnchor: [9,9] }});
    L.marker([cl.lat, cl.lon], {{ icon }}).bindPopup(`<div class="pop-title">📍 You are here</div><div class="pop-meta">${{esc(cl.label || "")}}</div>`).addTo(map);
    bounds.push([cl.lat, cl.lon]);
  }}

  // 4. Numbered itinerary stop pins
  for (const m of DATA.markers) {{
    const cls = m.is_hotel ? "pin hotel" : "pin";
    const icon = L.divIcon({{
      className: "",
      html: `<div class="${{cls}}" style="background:${{m.color}}">${{esc(m.label)}}</div>`,
      iconSize: [28,28],
      iconAnchor: [14,14]
    }});
    const costStr = m.cost != null ? ` · $${{Number(m.cost).toFixed(2)}}` : "";
    const statusStr = m.status === "booked" ? " · ✓ Booked" : "";
    const html = `<div class="pop-title">${{esc(m.title)}}</div>`
      + `<div class="pop-meta">${{esc(m.date)}} ${{esc(m.time)}}${{costStr}}${{statusStr}}</div>`
      + (m.address ? `<div class="pop-meta">📍 ${{esc(m.address)}}</div>` : "")
      + (m.notes ? `<div class="pop-meta">${{esc(m.notes)}}</div>` : "")
      + `<a class="pop-link" href="${{esc(m.url)}}" target="_blank" rel="noopener">Open in Google Maps ↗</a>`;
    L.marker([m.lat, m.lon], {{ icon }}).bindPopup(html).addTo(map);
    bounds.push([m.lat, m.lon]);
  }}

  if (bounds.length >= 2) {{
    map.fitBounds(bounds, {{ padding: [36, 36], maxZoom: 15 }});
  }} else if (bounds.length === 1) {{
    map.setView(bounds[0], 14);
  }} else {{
    map.setView([39.5, -98.35], 3);
  }}
</script>
</body>
</html>"""
