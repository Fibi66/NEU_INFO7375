# Group 8 trip agent: Assignment 4 prototype

A chat app that plans a trip, books after approval and helps on site. LangGraph runs the
workflow, two local MCP servers provide the tools, and Claude writes the replies.

```
Streamlit chat UI ──► LangGraph state graph ──► Claude Sonnet 5.5 (agent) + Haiku 5.5 (router)
                            │
                            └─ MCPAdapter ─► MCP server "travel":  places_search, route, weather, venue_status
                                         └─► MCP server "booking": offers_search, offer_get*, purchase*, order_lookup
                                             (* only graph nodes call these; the model never gets them)
```

## Run it

Needs Python 3.10+. An Anthropic API key is optional.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

**Demo mode (no key).** Without `ANTHROPIC_API_KEY` the app starts in demo mode: a rule-based
stand-in (`agent/demo_model.py`) plays both Claude models. Everything else is the real code: the
LangGraph graph, both MCP servers and their tools, the approval interrupt, re-check, idempotent
purchase and the output check. The stand-in chooses tool calls with fixed rules and writes every
reply from tool results, so the validator checks it like a Claude reply. It handles the demo
scenarios below; it matches keywords and does not understand free text like a model does.
The page caption and sidebar say which mode is running.

**Full mode (Claude).** `cp .env.example .env`, put your key in `.env`, restart. `DEMO_MODE=1`
forces demo mode even with a key.

Tests that need no key or network:

* `python tests/test_core.py`: 11 unit tests for the MCP server logic, validator, stores and context.
* `python tests/offline/run_scenarios.py`: the real graph code with test doubles and a scripted model; 8 flows (book, price rise, timeout, cancel, typed reply during approval, on site, intake then plan, off-scope). It tests orchestration logic, not model quality.
* `python tests/run_demo_mode.py`: demo mode end to end with the real LangGraph and both MCP servers over stdio; use cases 1-5, price rise, timeout, cancel, typed reply during approval and off-scope. Every reply must pass the output check without a send-back.

## Demo script (the three use cases in the UI)

Pick a scenario in the sidebar, then send the suggested message.

| Scenario | Message | What to look for |
|---|---|---|
| Use case 1: plan a trip | "Plan a 4-day trip to Boston for the two of us…" | Router sends it to **intake**: at most 3 questions, profile defaults stated. Reply with dates and budget, e.g. "Nov 19 to 22, budget $2,000". The agent saves the trip details and builds a day table with costs and a Verified line. |
| Use case 3: buy after approval | "Just book the cheapest hotel for our dates." | "The cheapest" is not approval: a **Please confirm** card appears. Confirm, then the offer is re-checked and bought; the trip record in the sidebar updates. |
| Use case 5: help on site | "The aquarium is closed?? What now?" | Clock is Sat 13:05 with location shared at the Aquarium. The agent checks the venue page (closed, although the map index says open), the rain forecast, indoor places within the 10-minute walking limit, and the latest departure that keeps the 15:35 MFA tickets. |

Tests from the sidebar ("Provider behaviour"), each with use case 3:

* **Price rises at re-check**: after you confirm, the re-check finds a higher total and the card comes back with the change. Nothing is bought until you confirm again.
* **Purchase times out**: the first purchase call times out after the provider created the order. The graph calls order_lookup, finds it and does not retry, so there is no double booking.

Every reply has a "How the agent got here" panel: router decision, each ReAct step, each tool call and result, the approval path and the output check.

## What is real and what is demo data

* Real: the LangGraph workflow, MCP servers and protocol, Claude calls (full mode), approval interrupt, re-check, idempotent purchase, output checks, trip record and profile files.
* Stand-in: in demo mode the replies come from `agent/demo_model.py`, not from Claude.
* Demo data: the Boston places index, venue pages, forecast and provider offers in `data/`. Landmark names are real, but hours and prices are sample values; hotels, restaurants and providers are fictional. Nothing is purchased. `WEATHER_LIVE=1` switches the forecast to the Open-Meteo API.

## Files

| Path | What it does |
|---|---|
| `app.py` | Streamlit UI: scenarios, demo controls, trip record, approval card, agent trace |
| `agent/graph.py` | The LangGraph graph: router, context, ReAct loop, approval gate, re-check, purchase, validator |
| `agent/prompts.py` | System prompt (A2 v4 adapted), router prompt, app notes |
| `agent/context.py` | Builds the per-turn state block (time, location, budget, profile, trip record) |
| `agent/validator.py` | Checks each reply: numbers vs tool results, questions, length, Verified line, booking claims |
| `agent/demo_model.py` | Demo mode: rule-based stand-in for the router and agent models when there is no API key |
| `agent/app_tools.py` | In-process tools: calculate, request_booking, save_itinerary, set_trip_details |
| `agent/store.py` | Trip record, profile and demo session (JSON files in `demo_state/`) |
| `agent/runner.py` | Opens the MCP servers, builds the graph and runs or resumes it |
| `servers/*_server.py` | FastMCP servers; logic in `servers/*_core.py` |
| `tests/offline/` | Test doubles for LangGraph, LangChain and the MCP adapter, plus the scripted runs |
| `docs/graph.mmd` | Graph diagram (Mermaid); `python -m agent.export_graph` regenerates it from the code |

## Screenshots for the slides

Demo-mode screenshots of the list below are in `docs/screenshots/` (`uc1_plan.png`, `uc3_card.png`,
`uc3_booked.png`, `uc5_onsite.png`).

1. Use case 1: the intake reply, then the itinerary table.
2. Use case 3: the Please confirm card; then the Booked reply with the trip record updated.
3. Use case 5: the two options with the leave-by time, with "How the agent got here" expanded.
4. Optional: the price-rise card and the timeout trace.

## If something fails

* `ImportError: langchain.mcp` → `pip install -U "langchain[mcp]"` (the MCP adapter needs langchain 1.4 or later and is in beta).
* `400` mentioning temperature → do not set temperature; Claude 5.5 models reject it.
* Slow replies → set `AGENT_EFFORT=medium` in `.env`.
