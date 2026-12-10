"""In-process app tools (not MCP): arithmetic, booking request, trip-record writes."""
import ast
import json
import operator

from langchain_core.tools import tool
from typing_extensions import TypedDict

from . import store

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def safe_eval(expression: str) -> float:
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -ev(node.operand)
        raise ValueError("Only numbers, + - * / and parentheses are allowed.")
    cleaned = expression.replace("$", "").replace(",", "")
    return ev(ast.parse(cleaned, mode="eval"))


@tool
def calculate(expression: str) -> str:
    """Arithmetic for totals and budgets, e.g. "912.40 + 60 + 2*19.54" or "2000 - 972.40".
    Use it for every total, sum or remaining amount you state."""
    value = round(safe_eval(expression), 2)
    return json.dumps({"expression": expression, "result": value, "result_text": f"{value:,.2f}",
                       "source": "calculate (app tool)"})


@tool
def request_booking(offer_id: str, quantity: int = 1) -> str:
    """Ask to buy an offer (offer_id from offers_search). The app shows the traveler a "Please confirm"
    summary, waits for approval, re-checks the offer and existing orders, then buys. Call it on its own."""
    return "Handled by the app's approval gate."  # the graph intercepts this call; it never runs here


class Stop(TypedDict, total=False):
    date: str
    time: str
    activity: str
    place_id: str
    kind: str
    lat: float
    lon: float
    address: str
    notes: str
    mode: str
    travel_min: int
    cost_usd: float


@tool
def save_itinerary(stops: list[Stop]) -> str:
    """Save itinerary stops to the trip record and immediately update the live interactive map.

    Each stop: date "YYYY-MM-DD", time "HH:MM", activity, plus place_id and/or lat/lon so it plots on the map,
    and optional kind ("visit" | "meal" | "hotel"), address, notes, mode, travel_min, cost_usd.
    Call this whenever you draft or revise a trip plan so the traveler sees the pins & route live on the map.
    Booked stops are never overwritten.
    """
    t = store.save_itinerary([dict(s) for s in stops])
    mapped = sum(1 for s in t.get("itinerary", []) if s.get("lat") is not None and s.get("lon") is not None)
    return json.dumps({
        "saved_stops": len(stops),
        "itinerary_size": len(t.get("itinerary", [])),
        "mapped_stops_on_map": mapped,
        "source": "trip record",
    })


@tool
def set_trip_details(city: str | None = None, start_date: str | None = None, end_date: str | None = None,
                     travelers: int | None = None, budget_usd: float | None = None) -> str:
    """Save trip basics the traveler stated: city (any destination worldwide), dates ("YYYY-MM-DD"),
    number of travelers, and total budget in USD."""
    t = store.set_details(city=city, start_date=start_date, end_date=end_date, travelers=travelers,
                          budget_usd=budget_usd)
    budget, spent, remaining = store.budget_summary(t)
    return json.dumps({"trip_record": {k: t.get(k) for k in ("trip_id", "city", "start_date", "end_date",
                                                             "travelers", "budget_usd")},
                       "remaining_budget_usd": remaining, "source": "trip record"})


APP_TOOLS = [calculate, request_booking, save_itinerary, set_trip_details]
