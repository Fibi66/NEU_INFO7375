"""MCP server "travel": places search, routes, weather, venue status, and official webpage fetch (read-only).

Run standalone for testing:  python servers/travel_server.py   (stdio transport)
The agent starts it automatically through LangChain's MCPAdapter.
"""
from pathlib import Path
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

import travel_core as core

mcp = FastMCP("travel")


def read_only():
    return {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except core.ToolFailure as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(annotations=read_only())
def places_search(query: str = "", near: str | None = None, open_at: str | None = None, kind: str | None = None,
                  indoor_only: bool = False, vegetarian: bool = False, wheelchair: bool = False,
                  max_walk_min: int | None = None, limit: int = 8, city: str | None = None) -> dict:
    """Search real places anywhere in the world (museums, landmarks, parks, restaurants, hotels, neighborhoods).

    query: free-form search text (e.g. "ramen in Shibuya", "scenic coastal overlooks in Big Sur", "museums").
    city: optional destination city/region name (defaults to the active trip's city; works globally for any city).
    near: place_id, place name, "lat,lon", or "current" (the traveler's shared location).
    open_at: optional local time "YYYY-MM-DDTHH:MM".
    kind: optional category such as museum, aquarium, market, restaurant, hotel, library, landmark, or park.
    max_walk_min: keep places within this many walking minutes of `near`.
    Returns real coordinates (lat, lon), ratings, addresses, hours, and websites.
    """
    return _run(
        core.places_search, query, near, open_at, kind, indoor_only, vegetarian, wheelchair, max_walk_min, limit, city
    )


@mcp.tool(annotations=read_only())
def route(origin: str, destination: str, mode: str = "walk", depart_at: str | None = None,
          arrive_by: str | None = None, buffer_min: int = 0) -> dict:
    """Real travel time, distance, transit lines, directions link, and fare between any two points.

    mode: "walk", "drive", "transit", or "taxi".
    origin/destination: place_id, place name, "lat,lon", or "current".
    depart_at "HH:MM" returns arrive_at. arrive_by "HH:MM" with buffer_min returns latest_departure,
    which protects a booked time slot.
    """
    return _run(core.route, origin, destination, mode, depart_at, arrive_by, buffer_min)


@mcp.tool(annotations=read_only())
def weather(date: str | None = None, hour: int | None = None, city: str | None = None) -> dict:
    """Global weather forecast for any destination city on a date ("YYYY-MM-DD"); hour (0-23) picks the closest hourly entry."""
    return _run(core.weather, date, hour, city)


@mcp.tool(annotations=read_only())
def venue_status(place_id: str, date: str | None = None) -> dict:
    """Check a venue's opening hours, business status, address, rating, and official website for a date."""
    return _run(core.venue_status, place_id, date)


@mcp.tool(annotations=read_only())
def fetch_url(url: str, max_chars: int = 3500) -> dict:
    """Fetch and extract readable text from a public official venue/tourism webpage (e.g. to verify ticket prices, timed entry, or closures)."""
    return _run(core.fetch_url, url, max_chars)


if __name__ == "__main__":
    mcp.run()
