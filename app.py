"""Streamlit UI for the Group 8 Trip Agent — Global Live Data + Interactive Map + Assignment 4 Scenarios.

Run:  streamlit run app.py
"""
import os
import traceback
import uuid

from dotenv import load_dotenv

load_dotenv()

import streamlit as st  # noqa: E402
import streamlit.components.v1 as components  # noqa: E402

from agent import config, map_view, runner, store  # noqa: E402
from agent.text import message_text, strip_analysis  # noqa: E402

st.set_page_config(page_title="Trip Agent · Group 8", page_icon="🧭", layout="wide")

AQUARIUM = {"label": "outside the New England Aquarium", "lat": 42.3591, "lon": -71.0498}
SCENARIOS = {
    "live": {
        "button": "🌍 Live Global Mode (Any City)",
        "preset": None,
        "suggestions": [
            "Plan a 3-day trip to Kyoto next week for 2 people, $2,400 budget — temples, ramen, and scenic walks.",
            "Plan a 3-day coastal road trip in Monterey, Carmel & Big Sur for 2 adults ($2,000), Aquarium & seafood.",
            "Plan a 4-day trip to Paris for 2 people ($3,200) — Louvre, cafés, hidden gems, and compare central hotels.",
        ],
    },
    "plan": {
        "button": "🧪 UC1: Plan a trip (Boston demo)",
        "preset": "new",
        "session": {"now": "2026-11-04T10:00", "share_location": False, "location": None, "data_mode": "demo"},
        "suggestions": [
            "Plan a 4-day trip to Boston for the two of us. We like museums and good food, and we don't want to walk much.",
        ],
    },
    "book": {
        "button": "🧪 UC3: Buy after approval (Boston demo)",
        "preset": "boston",
        "session": {"now": "2026-11-04T10:00", "share_location": False, "location": None, "data_mode": "demo"},
        "suggestions": [
            "Just book the cheapest hotel for our dates.",
        ],
    },
    "onsite": {
        "button": "🧪 UC5: Help on site (Boston demo)",
        "preset": "boston",
        "session": {"now": "2026-11-21T13:05", "share_location": True, "location": AQUARIUM, "data_mode": "demo"},
        "suggestions": [
            "The aquarium is closed?? What now?",
        ],
    },
}
PROVIDER_MODES = {"Normal": "normal", "Price rises at re-check": "price_change", "Purchase times out": "timeout"}


@st.cache_resource
def checkpointer():
    return runner.new_checkpointer()


def start_scenario(key: str):
    sc = SCENARIOS[key]
    if key == "live":
        store.reset_live({"provider_scenario": "normal"})
    else:
        store.reset_demo(sc["preset"], {**sc["session"], "provider_scenario": "normal"})
    st.session_state.update(
        thread_id=uuid.uuid4().hex,
        log=[],
        pending=None,
        trace_len=0,
        scenario=key,
        shown_ai=None,
        map_day_filter="All Days",
    )


if "thread_id" not in st.session_state:
    start_scenario("live" if config.LIVE_DATA_AVAILABLE else "onsite")


# ---------- running the graph ---------------------------------------------------------

def record_result(result: dict):
    trace = result.get("trace", [])
    new_trace = trace[st.session_state.trace_len:]
    st.session_state.trace_len = len(trace)
    pending = runner.pending_interrupt(result)
    last_ai = next((m for m in reversed(result.get("messages", [])) if getattr(m, "type", "") == "ai"), None)
    text = strip_analysis(message_text(last_ai)) if last_ai is not None else ""
    if last_ai is not None and last_ai.id == st.session_state.shown_ai:
        text = ""
    if last_ai is not None:
        st.session_state.shown_ai = last_ai.id
    if text or new_trace:
        st.session_state.log.append({"role": "assistant", "text": text, "trace": new_trace,
                                     "check": None if pending else result.get("check")})
    st.session_state.pending = pending
    if pending:
        st.session_state.log.append({"role": "approval", "data": pending, "status": "waiting"})


def run(kind: str, payload):
    try:
        with st.spinner("Researching live places, routes, weather, and updating your map…"):
            if kind == "message":
                result = runner.send_message(payload, st.session_state.thread_id, checkpointer())
            else:
                result = runner.resume(payload, st.session_state.thread_id, checkpointer())
        record_result(result)
    except Exception as exc:
        st.session_state.log.append({"role": "error", "text": f"{type(exc).__name__}: {exc}",
                                     "detail": traceback.format_exc()})


def close_waiting_approval(status: str):
    for entry in reversed(st.session_state.log):
        if entry["role"] == "approval" and entry["status"] == "waiting":
            entry["status"] = status
            break


def handle_user_text(text: str):
    st.session_state.log.append({"role": "user", "text": text})
    if st.session_state.pending:
        is_confirm = text.strip().lower().strip(" .!") in ("confirm", "confirmed", "i confirm", "confirmar")
        close_waiting_approval("approved" if is_confirm else "not approved (new message)")
        run("resume", {"action": "message", "text": text})
    else:
        run("message", text)


def handle_decision(action: str):
    close_waiting_approval("approved" if action == "confirm" else "cancelled")
    run("resume", {"action": action})


# ---------- sidebar: mode switcher, controls, profile --------------------------------

with st.sidebar:
    st.subheader("Mode & Scenarios")
    for key, sc in SCENARIOS.items():
        if st.button(sc["button"], use_container_width=True,
                     type="primary" if st.session_state.scenario == key else "secondary"):
            start_scenario(key)
            st.rerun()

    sess = store.session()
    is_live_mode = sess.get("data_mode") == "live" and config.LIVE_DATA_AVAILABLE

    st.divider()
    st.subheader("Session Controls")
    data_mode_choice = st.radio(
        "Data source",
        ["Live Global APIs", "Boston Demo Sandbox"],
        index=0 if is_live_mode else 1,
        disabled=not config.LIVE_DATA_AVAILABLE,
        help="Live Global APIs use Google Places, Google Routes, and Open-Meteo for any destination worldwide.",
    )
    chosen_mode = "live" if (data_mode_choice == "Live Global APIs" and config.LIVE_DATA_AVAILABLE) else "demo"

    now_val = st.text_input("Local clock (YYYY-MM-DDTHH:MM)", value=sess.get("now") or "2026-11-04T10:00")
    share = st.toggle("Share location", value=bool(sess.get("share_location")))
    named = [AQUARIUM] + [{"label": p["name"], "lat": p["lat"], "lon": p["lon"]}
                          for p in store.places() if p["kind"] in ("museum", "hotel", "market")]
    labels = [x["label"] for x in named]
    current_label = (sess.get("location") or AQUARIUM).get("label")
    where = st.selectbox("Location pin (when shared)", labels,
                         index=labels.index(current_label) if current_label in labels else 0,
                         disabled=not share)
    mode_label = next((k for k, v in PROVIDER_MODES.items() if v == sess.get("provider_scenario")), "Normal")
    mode = st.radio("Booking provider simulation", list(PROVIDER_MODES),
                    index=list(PROVIDER_MODES).index(mode_label))
    store.save_session({
        "now": now_val.strip(),
        "share_location": share,
        "location": next(x for x in named if x["label"] == where) if share else None,
        "provider_scenario": PROVIDER_MODES[mode],
        "data_mode": chosen_mode,
    })

    st.divider()
    st.subheader("Traveler Profile")
    prof = store.profile()
    with st.form("profile"):
        walk = st.number_input("Max comfortable walk (min)", 5, 60, int(prof.get("walking_limit_min") or 15))
        diets = ["none", "vegetarian", "vegan", "halal", "kosher"]
        diet = st.selectbox("Diet", diets, index=diets.index(prof.get("diet")) if prof.get("diet") in diets else 0)
        refundable = st.checkbox("Prefer refundable bookings", value=bool(prof.get("refundable_preferred")))
        if st.form_submit_button("Save profile"):
            store.save_profile({
                **prof,
                "walking_limit_min": int(walk),
                "diet": None if diet == "none" else diet,
                "refundable_preferred": refundable,
            })
            st.toast("Profile saved")

    st.divider()
    st.caption(
        f"LLM: {'Demo stand-in (no ANTHROPIC_API_KEY)' if config.DEMO_MODE else f'{config.AGENT_MODEL} + {config.ROUTER_MODEL}'}\n\n"
        f"Data: {'🌍 Live Google Places/Routes + Open-Meteo' if chosen_mode == 'live' else '🧪 Boston Demo JSON'}"
        + (" · 🌐 Web Search ON" if config.ENABLE_WEB_SEARCH else "")
    )


# ---------- helper renderers ---------------------------------------------------------

def render_trace(steps):
    lines = []
    for s in steps:
        node = s.get("node")
        if node == "router":
            lines.append(f"Router: stage **{s.get('stage')}**" + (f", missing {', '.join(s['missing'])}" if s.get("missing") else "")
                         + (f" ({s['reason']})" if s.get("reason") else ""))
        elif node == "load_context":
            lines.append(f"Context: {s.get('detail')}")
        elif node in ("agent", "intake"):
            label = "Intake" if node == "intake" else f"Agent step {s.get('step')}"
            lines.append(f"{label}: {s.get('action', 'reply')}" + (f"  \n  _Thought: {s['thought']}_" if s.get("thought") else ""))
        elif node == "tools":
            args = ", ".join(f"{k}={v}" for k, v in (s.get("args") or {}).items())
            lines.append(f"Tool ({s.get('server')}) `{s.get('tool')}`({args}) → {'ok' if s.get('ok') else 'error'}: {s.get('result')}")
        elif node == "validate":
            if s.get("ok"):
                lines.append(f"Check: passed ({s.get('facts_checked', 0)} facts matched tool results)")
            else:
                lines.append("Check: " + "; ".join(s.get("problems", [])) + (f" → {s['action']}" if s.get("action") else ""))
        else:
            detail = {k: v for k, v in s.items() if k not in ("turn", "node")}
            lines.append(f"{node.replace('_', ' ').capitalize()}: " + ", ".join(f"{k} {v}" for k, v in detail.items()))
    st.markdown("\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines)))


def render_approval(entry, active: bool):
    p = entry["data"]
    with st.container(border=True):
        st.markdown("**Please confirm**")
        if p.get("note"):
            st.warning(p["note"])
        st.markdown(
            f"| | |\n|---|---|\n| Provider | {p.get('provider')} |\n| Item | {p.get('item')} |\n| When | {p.get('when')} |\n"
            f"| Quantity | {p.get('quantity')} |\n| Total incl. taxes | **${p.get('total', 0):,.2f}** |\n"
            f"| Cancellation | {p.get('cancellation')} |")
        if p.get("over_budget_by"):
            st.error(f"This is ${p['over_budget_by']:,.2f} over the remaining budget (${p['remaining_budget']:,.2f}).")
        if p.get("fetched_at"):
            st.caption(f"Quote fetched {p['fetched_at']}. Re-checked after you confirm.")
        if active:
            b1, b2 = st.columns(2)
            if b1.button("Confirm", type="primary", use_container_width=True):
                handle_decision("confirm")
                st.rerun()
            if b2.button("Cancel", use_container_width=True):
                handle_decision("cancel")
                st.rerun()
        else:
            st.caption(f"Status: {entry['status']}")


# ---------- main 2-column workspace: Chat | Live Interactive Map + Timeline ----------

st.title("🧭 Trip Agent")
mode_badge = "🌍 **Live Global Mode** (any destination · Google Places/Routes + Open-Meteo + Map)" if chosen_mode == "live" else "🧪 **Boston Demo Sandbox**"
model_badge = "⚠️ Demo stand-in model (add `ANTHROPIC_API_KEY` to `.env` for live Claude)" if config.DEMO_MODE else f"✨ Claude (`{config.AGENT_MODEL}`)"
st.caption(f"{mode_badge}  ·  {model_badge}")

if not config.DEMO_MODE and not os.environ.get("ANTHROPIC_API_KEY"):
    st.error("Set `ANTHROPIC_API_KEY` in `.env` next to `app.py`, then restart.")
elif chosen_mode == "live" and config.DEMO_MODE:
    st.info("Live Google Maps/Weather data is ready! Add `ANTHROPIC_API_KEY` to `.env` and restart to run live Claude for any city worldwide.")

col_chat, col_map = st.columns([1.15, 1.0], gap="large")

with col_chat:
    log = st.session_state.log
    if not log:
        sc = SCENARIOS[st.session_state.scenario]
        st.info("Type any destination & trip idea below, or click a starter prompt:")
        for idx, sug in enumerate(sc["suggestions"]):
            if st.button(sug, key=f"sug_{st.session_state.scenario}_{idx}", use_container_width=True):
                handle_user_text(sug)
                st.rerun()

    for i, entry in enumerate(log):
        if entry["role"] == "user":
            with st.chat_message("user"):
                st.markdown(entry["text"])
        elif entry["role"] == "assistant":
            with st.chat_message("assistant"):
                if entry["text"]:
                    st.markdown(entry["text"])
                if entry.get("check"):
                    chk = entry["check"]
                    if chk.get("ok"):
                        st.caption(f"✓ Checked: {chk.get('facts_checked', 0)} facts grounded in tool results.")
                    else:
                        st.caption("⚠️ Check notes: " + "; ".join(chk.get("problems", [])))
                if entry.get("trace"):
                    with st.expander("How the agent got here"):
                        render_trace(entry["trace"])
        elif entry["role"] == "approval":
            with st.chat_message("assistant"):
                render_approval(entry, active=entry["status"] == "waiting" and i == len(log) - 1)
        elif entry["role"] == "error":
            with st.chat_message("assistant"):
                st.error(entry["text"])
                with st.expander("Details"):
                    st.code(entry.get("detail", ""))

with col_map:
    trip = store.trip()
    stops = trip.get("itinerary") or []
    candidates = store.recent_candidates()
    routes = store.live_routes_cache()
    budget, spent, remaining = store.budget_summary(trip)

    st.subheader("🗺️ Live Trip Map & Plan")
    if trip.get("city"):
        st.caption(
            f"**{trip['city']}** · {trip.get('start_date') or 'TBD'} to {trip.get('end_date') or 'TBD'} · "
            f"{trip.get('travelers') or 2} traveler(s)"
        )
    else:
        st.caption("Ask Claude to plan a trip to any city worldwide — stops and routes appear here live.")

    m1, m2, m3 = st.columns(3)
    m1.metric("Budget", f"${budget:,.0f}" if budget else "—")
    m2.metric("Booked", f"${spent:,.0f}")
    m3.metric("Remaining", f"${remaining:,.0f}" if remaining is not None else "—")

    # Day filter for map + timeline
    day_list = sorted({s.get("date") for s in stops if s.get("date")})
    filter_opts = ["All Days"] + [f"Day {i + 1} · {d}" for i, d in enumerate(day_list)]
    f_col, c_col = st.columns([1.6, 1.0])
    chosen_day_label = f_col.selectbox("Filter map by day", filter_opts, label_visibility="collapsed")
    show_candidates = c_col.checkbox("Show search pins", value=True)
    selected_date = None if chosen_day_label == "All Days" else chosen_day_label.split(" · ", 1)[1]

    # Hydrate any legacy stops missing lat/lon from Boston demo or live cache for display
    hydrated_stops = []
    for s in stops:
        item = dict(s)
        if item.get("lat") is None or item.get("lon") is None:
            meta = store._lookup_place_coords(item.get("place_id"), item.get("activity"))
            if meta:
                item["lat"] = meta.get("lat")
                item["lon"] = meta.get("lon")
                item.setdefault("address", meta.get("address"))
        hydrated_stops.append(item)

    cur_loc = sess.get("location") if sess.get("share_location") else None
    html_map = map_view.build_map_html(
        hydrated_stops,
        selected_date=selected_date,
        candidates=candidates if show_candidates else [],
        routes=routes if chosen_day_label == "All Days" else [],
        current_location=cur_loc,
        height_px=410,
    )
    components.html(html_map, height=420)

    # Booked orders summary
    if trip.get("orders"):
        with st.expander(f"Confirmed bookings ({len(trip['orders'])})", expanded=True):
            for order in trip["orders"]:
                st.markdown(
                    f"**{order['confirmation']}** · {order['item']}  \n"
                    f"{order.get('check_in') or order.get('date') or ''} {order.get('time') or ''} · "
                    f"**${float(order['total_usd']):,.2f}** ({order['cancellation']})"
                )

    # Structured itinerary timeline
    shown_stops = [s for s in hydrated_stops if not selected_date or s.get("date") == selected_date]
    if shown_stops:
        with st.expander(f"Itinerary timeline ({len(shown_stops)} stops)", expanded=True):
            for idx, s in enumerate(shown_stops, 1):
                badge = "✅ Booked" if s.get("status") == "booked" else "📍 Planned"
                cost_s = f" · **${float(s['cost_usd']):,.2f}**" if s.get("cost_usd") not in (None, "") else ""
                link = ""
                if s.get("lat") is not None and s.get("lon") is not None:
                    gurl = s.get("google_maps_url") or f"https://www.google.com/maps/search/?api=1&query={s['lat']},{s['lon']}"
                    link = f" · [Maps ↗]({gurl})"
                st.markdown(f"**{idx}. {s.get('date') or ''} {s.get('time') or ''}** — {s.get('activity')} ({badge}){cost_s}{link}")
                if s.get("notes"):
                    st.caption(s["notes"])

prompt = st.chat_input(
    "Reply “confirm” to approve, or type a message" if st.session_state.pending else "Plan a trip anywhere in the world…"
)
if prompt:
    handle_user_text(prompt)
    st.rerun()
