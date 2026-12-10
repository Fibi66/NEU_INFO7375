"""LangGraph orchestration for the Group 8 trip agent.

    START -> router -> load_context -> { redirect | intake | agent }
    agent <-> tools                      (ReAct loop over MCP + app tools)
    agent -> prepare_approval -> approval_gate (interrupt) -> recheck -> purchase -> agent
    agent / intake -> validate -> { agent (send back once) | END }

The model can only *request* a purchase (request_booking). The side-effecting MCP tool
(booking purchase) is never bound to the model; only the purchase node calls it, after
the traveler approves and the offer has been re-checked.
"""
import json
import re
import uuid
from datetime import date

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import config, store
from .app_tools import APP_TOOLS
from .context import known_fields, on_trip, state_block, trip_missing
from .prompts import BUDGET_NOTE, CHECK_NOTE, INTAKE_NOTE, REDIRECT_TEXT, ROUTER_PROMPT, SYSTEM_PROMPT
from .state import TripState
from .text import analysis_of, message_text, parse_json_object, short, strip_analysis
from .validator import check_reply, collect_evidence

STAGES = {"intake", "plan", "compare", "book", "monitor", "onsite", "other"}
GRAPH_ONLY = {"offer_get", "purchase"}      # never given to the model
CONFIRM_WORDS = {"confirm", "confirmed", "i confirm", "yes confirm", "confirmar"}
PREFIX = re.compile(r"^(travel|booking)_+")


# ---------- tool helpers -------------------------------------------------------------

def base_name(name: str) -> str:
    return PREFIX.sub("", name or "")


def server_of(name: str) -> str:
    m = PREFIX.match(name or "")
    return m.group(1) if m else "app"


def find_tool(tools, base: str):
    for t in tools:
        if base_name(t.name) == base:
            return t
    raise KeyError(f"MCP tool '{base}' not found. Loaded: {[t.name for t in tools]}")


def tool_text(msg) -> str:
    if isinstance(msg, str):
        return msg
    return message_text(msg)


def tool_data(msg):
    """Structured MCP content (artifact) if present, else JSON parsed from the text."""
    art = getattr(msg, "artifact", None)
    sc = art.get("structured_content") if isinstance(art, dict) else getattr(art, "structured_content", None)
    if isinstance(sc, dict):
        if set(sc) == {"result"} and isinstance(sc["result"], (dict, list)):
            return sc["result"]
        return sc
    return parse_json_object(tool_text(msg))


async def call_tool(tool, args: dict):
    """Call a tool from a graph node (not via the model). Returns (ok, data, text)."""
    call = {"name": tool.name, "args": args, "id": "app_" + uuid.uuid4().hex[:10], "type": "tool_call"}
    try:
        msg = await tool.ainvoke(call)
    except Exception as exc:  # transport or session failure
        return False, None, f"{type(exc).__name__}: {exc}"
    if not isinstance(msg, ToolMessage):
        text = msg if isinstance(msg, str) else json.dumps(msg, default=str)
        return True, parse_json_object(text), text
    ok = getattr(msg, "status", "success") != "error"
    return ok, tool_data(msg), tool_text(msg)


def as_tool_call(call: dict) -> dict:
    return {"name": call["name"], "args": call.get("args", {}), "id": call["id"], "type": "tool_call"}


def model_window(messages, turns: int = config.HISTORY_TURNS):
    """Keep the last N traveler turns. Cuts only at a turn start, so tool_use/tool_result pairs stay intact."""
    starts = [i for i, m in enumerate(messages)
              if getattr(m, "type", "") == "human" and (getattr(m, "additional_kwargs", {}) or {}).get("turn_start")]
    if len(starts) > turns:
        return messages[starts[-turns]:]
    return messages


def offer_when(o: dict) -> str:
    if o.get("check_in"):
        nights = o.get("nights")
        if not nights:  # orders carry dates but not the night count
            try:
                nights = (date.fromisoformat(o["check_out"]) - date.fromisoformat(o["check_in"])).days
            except (KeyError, TypeError, ValueError):
                nights = "?"
        return f"{o['check_in']} to {o['check_out']} ({nights} nights)"
    return f"{o.get('date')} {o.get('time') or ''}".strip()


def make_pending(offer: dict, qty: int, tool_call_id: str, fetched_at=None, note=None) -> dict:
    t = store.trip()
    _, _, remaining = store.budget_summary(t)
    total = round(float(offer["total_usd"]) * qty, 2)
    over = round(total - remaining, 2) if remaining is not None and total > remaining else None
    when = offer_when(offer)
    summary = (f"Please confirm: {offer['provider']} · {offer['item']} · {when} · quantity {qty} · "
               f"${total:,.2f} incl. taxes · {offer['cancellation']}")
    return {"offer_id": offer["offer_id"], "quantity": qty, "tool_call_id": tool_call_id,
            "idempotency_key": f"{t.get('trip_id', 'trip')}-{offer['offer_id']}-{qty}",
            "provider": offer["provider"], "item": offer["item"], "when": when, "total": total,
            "cancellation": offer["cancellation"], "summary": summary, "note": note,
            "over_budget_by": over, "remaining_budget": remaining, "fetched_at": fetched_at}


def parse_decision(d):
    if d is True:
        return "confirm", ""
    if isinstance(d, str):
        text = d.strip()
        return ("confirm" if text.lower().strip(" .!") in CONFIRM_WORDS else "message"), text
    if isinstance(d, dict):
        action, text = d.get("action"), (d.get("text") or "").strip()
        if action == "message" and text.lower().strip(" .!") in CONFIRM_WORDS:
            return "confirm", text
        if action in ("confirm", "cancel", "message"):
            return action, text
    return "cancel", ""


# ---------- graph ----------------------------------------------------------------------

def build_graph(mcp_tools, checkpointer=None):
    agent_tools = [t for t in mcp_tools if base_name(t.name) not in GRAPH_ONLY] + APP_TOOLS
    by_name = {t.name: t for t in agent_tools}
    offer_get = find_tool(mcp_tools, "offer_get")
    purchase_tool = find_tool(mcp_tools, "purchase")
    order_lookup = find_tool(mcp_tools, "order_lookup")

    if config.DEMO_MODE:   # no API key: a rule-based stand-in plays both models (agent/demo_model.py)
        from .demo_model import DemoChat as ChatModel
    else:
        from langchain_anthropic import ChatAnthropic as ChatModel
    llm_kwargs = {"model": config.AGENT_MODEL, "max_tokens": config.AGENT_MAX_TOKENS}
    if config.AGENT_EFFORT:
        llm_kwargs["effort"] = config.AGENT_EFFORT
    agent_llm = ChatModel(**llm_kwargs)          # no temperature: Claude 5.5 models reject it
    router_llm = ChatModel(model=config.ROUTER_MODEL, max_tokens=4000)

    bound_tools = list(agent_tools)
    # Only bind Anthropic's server-side web_search_20250305 on a real langchain_anthropic.ChatAnthropic instance
    if config.ENABLE_WEB_SEARCH and hasattr(agent_llm, "anthropic_api_url"):
        bound_tools.append({"type": "web_search_20250305", "name": "web_search", "max_uses": 5})
    try:
        with_tools = agent_llm.bind_tools(bound_tools)
    except Exception:
        with_tools = agent_llm.bind_tools(agent_tools)

    try:  # final-answer mode: tools stay declared (history has tool blocks) but cannot be called
        no_tool_calls = agent_llm.bind_tools(agent_tools, tool_choice={"type": "none"})
    except Exception:
        no_tool_calls = with_tools

    async def answer_only(messages):
        try:
            return await no_tool_calls.ainvoke(messages)
        except Exception:  # older API versions without tool_choice "none"
            return await with_tools.ainvoke(messages)

    def tr(state, node, **info):
        return {"turn": state.get("turn", 0), "node": node, **info}

    # -- routing and context ----------------------------------------------------------

    async def router(state: TripState):
        turn = state.get("turn", 0) + 1
        t, s = store.trip(), store.session()
        recent = [m.additional_kwargs.get("display", "") for m in state.get("messages", [])
                  if getattr(m, "type", "") == "human" and (m.additional_kwargs or {}).get("turn_start")][-4:]
        prompt = ROUTER_PROMPT.format(
            known=known_fields(t), missing=", ".join(trip_missing(t)) or "none", now=s.get("now"),
            location="shared" if s.get("share_location") else "not shared",
            recent="\n".join(f"- {short(r, 160)}" for r in recent) or "- (none)",
            latest=state.get("user_text", ""))
        try:
            reply = await router_llm.ainvoke([HumanMessage(content=prompt)])
            data = parse_json_object(message_text(reply)) or {}
        except Exception as exc:
            data = {"stage": "plan", "reason": f"router unavailable ({type(exc).__name__}); default plan"}
        stage = data.get("stage") if data.get("stage") in STAGES else "plan"
        if stage == "plan" and on_trip(t, s.get("now")) and s.get("share_location") and not data.get("stage"):
            stage = "onsite"
        missing = [m for m in data.get("missing", []) if isinstance(m, str)] if stage == "intake" else []
        # In Live Global Mode, give Claude maximum autonomy: if the traveler already named a city or gave a concrete prompt,
        # skip the rigid intake gate and let Claude either plan immediately or ask naturally with live tools!
        if s.get("data_mode") == "live" and stage == "intake":
            latest_txt = (state.get("user_text") or "").strip()
            if t.get("city") or "city" not in missing or len(latest_txt.split()) >= 5:
                stage = "plan"
                missing = []
        route = {"stage": stage, "missing": missing, "reason": short(str(data.get("reason", "")), 120)}
        return {"turn": turn, "route": route, "steps": 0, "retries": 0, "check": None, "pending": None,
                "decision": None, "next_hop": None,
                "trace": [{"turn": turn, "node": "router", "stage": stage, "missing": missing,
                           "reason": route["reason"]}]}

    async def load_context(state: TripState):
        stage = (state.get("route") or {}).get("stage", "plan")
        text = state.get("user_text", "")
        msg = HumanMessage(content=f"{state_block(stage)}\n\n{text}",
                           additional_kwargs={"turn_start": True, "display": text})
        return {"messages": [msg],
                "trace": [tr(state, "load_context", detail="state block: time, location, budget, profile, trip record")]}

    def after_context(state: TripState):
        route = state.get("route") or {}
        if route.get("stage") == "other":
            return "redirect"
        if route.get("stage") == "intake" and route.get("missing"):
            return "intake"
        return "agent"

    async def redirect(state: TripState):
        return {"messages": [AIMessage(content=REDIRECT_TEXT)],
                "check": {"ok": True, "problems": [], "facts_checked": 0, "note": "fixed scope reply"},
                "trace": [tr(state, "redirect", detail="out of scope; fixed reply, no tools")]}

    async def intake(state: TripState):
        missing = (state.get("route") or {}).get("missing") or []
        note = HumanMessage(content=INTAKE_NOTE.format(missing=", ".join(missing)),
                            additional_kwargs={"app_note": True})
        reply = await answer_only([SystemMessage(content=SYSTEM_PROMPT)] + model_window(state["messages"] + [note]))
        return {"messages": [note, reply],
                "trace": [tr(state, "intake", missing=missing, thought=analysis_of(reply))]}

    # -- ReAct loop --------------------------------------------------------------------

    async def agent(state: TripState):
        steps = state.get("steps", 0)
        new = []
        if steps >= config.MAX_TOOL_ROUNDS:
            new.append(HumanMessage(content=BUDGET_NOTE, additional_kwargs={"app_note": True}))
            reply = await answer_only([SystemMessage(content=SYSTEM_PROMPT)] + model_window(state["messages"] + new))
        else:
            reply = await with_tools.ainvoke([SystemMessage(content=SYSTEM_PROMPT)] + model_window(state["messages"]))
        new.append(reply)
        calls = [base_name(c["name"]) for c in (getattr(reply, "tool_calls", None) or [])]
        return {"messages": new, "steps": steps + 1,
                "trace": [tr(state, "agent", step=steps + 1, action=("call " + ", ".join(calls)) if calls else "reply",
                             thought=analysis_of(reply))]}

    def after_agent(state: TripState):
        calls = getattr(state["messages"][-1], "tool_calls", None) or []
        if not calls:
            return "validate"
        if any(base_name(c["name"]) == "request_booking" for c in calls):
            return "prepare_approval"
        return "tools"

    async def tools(state: TripState):
        out, steps = [], []
        for call in state["messages"][-1].tool_calls:
            tool = by_name.get(call["name"])
            if tool is None:
                msg = ToolMessage(content=f"Unknown tool: {call['name']}", tool_call_id=call["id"], status="error")
            else:
                try:
                    msg = await tool.ainvoke(as_tool_call(call))
                    if not isinstance(msg, ToolMessage):
                        msg = ToolMessage(content=str(msg), tool_call_id=call["id"])
                except Exception as exc:
                    msg = ToolMessage(content=f"Tool error: {type(exc).__name__}: {exc}",
                                      tool_call_id=call["id"], status="error")
            out.append(msg)
            steps.append(tr(state, "tools", server=server_of(call["name"]), tool=base_name(call["name"]),
                            args=call.get("args", {}), ok=getattr(msg, "status", "success") != "error",
                            result=short(tool_text(msg))))
        return {"messages": out, "trace": steps}

    # -- booking path: approval gate, re-check, idempotent purchase ---------------------

    async def prepare_approval(state: TripState):
        calls = state["messages"][-1].tool_calls
        first = next(c for c in calls if base_name(c["name"]) == "request_booking")
        msgs = [ToolMessage(content="Not run: the purchase request is handled on its own first. Call again if still needed.",
                            tool_call_id=c["id"], status="error") for c in calls if c["id"] != first["id"]]
        args = first.get("args") or {}
        offer_id = str(args.get("offer_id", "")).strip()
        qty = max(1, int(args.get("quantity") or 1))
        ok, data, text = await call_tool(offer_get, {"offer_id": offer_id})
        offer = (data or {}).get("offer") if ok else None
        if not offer:
            msgs.append(ToolMessage(content=f"NOT PURCHASED: offer {offer_id!r} could not be loaded ({short(text, 160)}).",
                                    tool_call_id=first["id"], status="error"))
            return {"messages": msgs, "pending": None, "next_hop": "agent",
                    "trace": [tr(state, "prepare_approval", result="offer not found")]}
        _, found, _ = await call_tool(order_lookup, {"offer_id": offer_id})
        confirmed = [o for o in (found or {}).get("orders", []) if o.get("status") == "confirmed"]
        if confirmed:
            msgs.append(ToolMessage(content=f"NOT PURCHASED: already booked, confirmation {confirmed[0].get('confirmation')}. "
                                            "Nothing new was bought.", tool_call_id=first["id"]))
            return {"messages": msgs, "pending": None, "next_hop": "agent",
                    "trace": [tr(state, "prepare_approval", result="existing order found; no second purchase")]}
        pending = make_pending(offer, qty, first["id"], fetched_at=(data or {}).get("fetched_at"))
        return {"messages": msgs, "pending": pending, "next_hop": "approval_gate",
                "trace": [tr(state, "prepare_approval", result="summary built from a fresh quote",
                             total=pending["total"], over_budget_by=pending["over_budget_by"])]}

    async def approval_gate(state: TripState):
        pending = state.get("pending") or {}
        decision = interrupt({"type": "approval", **pending})   # pauses here until the traveler answers
        action, text = parse_decision(decision)
        if action == "confirm":
            return {"decision": "confirm", "trace": [tr(state, "approval_gate", decision="approved by the traveler")]}
        msgs = [ToolMessage(content="NOT PURCHASED: the traveler did not approve this summary. " + pending.get("summary", ""),
                            tool_call_id=pending.get("tool_call_id"))]
        if action == "message" and text:
            msgs.append(HumanMessage(content=f"{state_block('book')}\n\n{text}",
                                     additional_kwargs={"turn_start": False, "display": text}))
        return {"decision": "decline", "pending": None, "messages": msgs,
                "trace": [tr(state, "approval_gate", decision="not approved" + (": new message" if text else ""))]}

    def after_gate(state: TripState):
        return "recheck" if state.get("decision") == "confirm" else "agent"

    async def recheck(state: TripState):
        p = state.get("pending") or {}
        ok, data, text = await call_tool(offer_get, {"offer_id": p["offer_id"]})
        offer = (data or {}).get("offer") if ok else None
        if not offer or not offer.get("available", True):
            return {"messages": [ToolMessage(content=f"NOT PURCHASED: at re-check the offer was unavailable ({short(text, 160)}).",
                                             tool_call_id=p["tool_call_id"], status="error")],
                    "pending": None, "next_hop": "agent", "trace": [tr(state, "recheck", result="offer unavailable")]}
        _, found, _ = await call_tool(order_lookup, {"offer_id": p["offer_id"]})
        confirmed = [o for o in (found or {}).get("orders", []) if o.get("status") == "confirmed"]
        if confirmed:
            return {"messages": [ToolMessage(content=f"NOT PURCHASED: already booked, confirmation {confirmed[0].get('confirmation')}.",
                                             tool_call_id=p["tool_call_id"])],
                    "pending": None, "next_hop": "agent", "trace": [tr(state, "recheck", result="already booked")]}
        new_total = round(float(offer["total_usd"]) * p["quantity"], 2)
        if abs(new_total - p["total"]) > 0.005 or offer.get("cancellation") != p.get("cancellation"):
            note = f"Changed at re-check: total was ${p['total']:,.2f}, now ${new_total:,.2f}."
            if offer.get("cancellation") != p.get("cancellation"):
                note += f" Terms now: {offer.get('cancellation')}."
            newp = make_pending(offer, p["quantity"], p["tool_call_id"], fetched_at=(data or {}).get("fetched_at"), note=note)
            return {"pending": newp, "next_hop": "approval_gate",
                    "trace": [tr(state, "recheck", result="changed; asking again", note=note)]}
        return {"next_hop": "purchase", "trace": [tr(state, "recheck", result="unchanged; no existing order")]}

    async def purchase(state: TripState):
        p = state.get("pending") or {}
        args = {"offer_id": p["offer_id"], "quantity": p["quantity"],
                "idempotency_key": p["idempotency_key"], "approved_total": p["total"]}
        steps = []
        ok, data, text = await call_tool(purchase_tool, args)
        steps.append(tr(state, "purchase", attempt=1, ok=ok, result=short(text)))
        if not ok and "TIMEOUT" in text.upper():
            ok_l, found, _ = await call_tool(order_lookup, {"idempotency_key": p["idempotency_key"]})
            orders = (found or {}).get("orders", []) if ok_l else []
            steps.append(tr(state, "order_lookup", reason="timeout: look up before any retry", found=len(orders)))
            if orders:
                ok, data, text = True, {"order": orders[0]}, "order found by order_lookup"
            else:
                ok, data, text = await call_tool(purchase_tool, args)   # same key, so a retry cannot double-book
                steps.append(tr(state, "purchase", attempt=2, ok=ok, result=short(text)))
        if not ok and "PRICE_CHANGED" in text.upper():
            ok_o, d_o, _ = await call_tool(offer_get, {"offer_id": p["offer_id"]})
            offer = (d_o or {}).get("offer") if ok_o else None
            if offer:
                newp = make_pending(offer, p["quantity"], p["tool_call_id"], fetched_at=(d_o or {}).get("fetched_at"),
                                    note="The provider reported a new price at purchase time. Nothing was charged.")
                return {"pending": newp, "next_hop": "approval_gate", "trace": steps}
        order = (data or {}).get("order") if ok else None
        if order:
            store.add_order(order)
            when = offer_when(order) if order.get("check_in") else f"{order.get('date')} {order.get('time') or ''}".strip()
            content = (f"BOOKED. Confirmation {order['confirmation']}. {order['provider']} · {order['item']} · {when} · "
                       f"quantity {order['quantity']} · ${float(order['total_usd']):,.2f} incl. taxes · {order['cancellation']}. "
                       "Saved to the trip record.")
            return {"messages": [ToolMessage(content=content, tool_call_id=p["tool_call_id"])], "pending": None,
                    "next_hop": "agent", "trace": steps + [tr(state, "trip_record", update=f"order {order['confirmation']} saved")]}
        return {"messages": [ToolMessage(content=f"NOT PURCHASED: {short(text, 300)}", tool_call_id=p["tool_call_id"],
                                         status="error")],
                "pending": None, "next_hop": "agent", "trace": steps}

    def hop(state: TripState):
        return state.get("next_hop") or "agent"

    # -- output check ------------------------------------------------------------------

    async def validate(state: TripState):
        reply = strip_analysis(message_text(state["messages"][-1]))
        stage = (state.get("route") or {}).get("stage", "plan")
        report = check_reply(reply, collect_evidence(state["messages"][:-1]), stage=stage)
        retries = state.get("retries", 0)
        if not report["ok"] and retries < config.MAX_CHECK_RETRIES:
            feedback = HumanMessage(content=CHECK_NOTE.format(problems="; ".join(report["problems"])),
                                    additional_kwargs={"app_feedback": True})
            return {"messages": [feedback], "retries": retries + 1, "check": report, "next_hop": "agent",
                    "trace": [tr(state, "validate", ok=False, problems=report["problems"], action="sent back to the agent")]}
        return {"check": report, "next_hop": "end",
                "trace": [tr(state, "validate", ok=report["ok"], facts_checked=report["facts_checked"],
                             problems=report["problems"])]}

    def after_validate(state: TripState):
        return "agent" if state.get("next_hop") == "agent" else "end"

    g = StateGraph(TripState)
    for name, fn in [("router", router), ("load_context", load_context), ("redirect", redirect),
                     ("intake", intake), ("agent", agent), ("tools", tools),
                     ("prepare_approval", prepare_approval), ("approval_gate", approval_gate),
                     ("recheck", recheck), ("purchase", purchase), ("validate", validate)]:
        g.add_node(name, fn)
    g.add_edge(START, "router")
    g.add_edge("router", "load_context")
    g.add_conditional_edges("load_context", after_context, {"redirect": "redirect", "intake": "intake", "agent": "agent"})
    g.add_edge("redirect", END)
    g.add_edge("intake", "validate")
    g.add_conditional_edges("agent", after_agent, {"tools": "tools", "prepare_approval": "prepare_approval",
                                                   "validate": "validate"})
    g.add_edge("tools", "agent")
    g.add_conditional_edges("prepare_approval", hop, {"approval_gate": "approval_gate", "agent": "agent"})
    g.add_conditional_edges("approval_gate", after_gate, {"recheck": "recheck", "agent": "agent"})
    g.add_conditional_edges("recheck", hop, {"approval_gate": "approval_gate", "purchase": "purchase", "agent": "agent"})
    g.add_conditional_edges("purchase", hop, {"approval_gate": "approval_gate", "agent": "agent"})
    g.add_conditional_edges("validate", after_validate, {"agent": "agent", "end": END})
    return g.compile(checkpointer=checkpointer)
