"""Settings. Override any of these with environment variables (see .env.example)."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
STATE_DIR = Path(os.environ.get("TRIP_AGENT_STATE_DIR", ROOT / "demo_state"))

# Demo mode: no API key needed. A rule-based stand-in (agent/demo_model.py) plays both Claude
# models; the graph, MCP servers, tools, approval gate and checks stay the real code.
# On by default when ANTHROPIC_API_KEY is missing; DEMO_MODE=1 forces it, DEMO_MODE=0 turns it off.
_demo = os.environ.get("DEMO_MODE", "").strip().lower()
DEMO_MODE = _demo in ("1", "true", "yes") or (_demo not in ("0", "false", "no") and not os.environ.get("ANTHROPIC_API_KEY"))

GOOGLE_MAPS_API_KEY = (os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()
_live = os.environ.get("LIVE_DATA", "").strip().lower()
LIVE_DATA_AVAILABLE = bool(GOOGLE_MAPS_API_KEY) and _live not in ("0", "false", "no")

_ws = os.environ.get("ENABLE_WEB_SEARCH", "1").strip().lower()
ENABLE_WEB_SEARCH = (not DEMO_MODE) and _ws not in ("0", "false", "no")

AGENT_MODEL = os.environ.get("AGENT_MODEL", "claude-sonnet-5-5")
ROUTER_MODEL = os.environ.get("ROUTER_MODEL", "claude-haiku-5-5")
AGENT_EFFORT = os.environ.get("AGENT_EFFORT") or None      # e.g. "medium" for faster replies
AGENT_MAX_TOKENS = int(os.environ.get("AGENT_MAX_TOKENS", "16000"))
MAX_TOOL_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "15"))     # generous ReAct budget for live multi-day planning
MAX_CHECK_RETRIES = int(os.environ.get("MAX_CHECK_RETRIES", "1"))  # validator send-backs per turn
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "12"))         # traveler turns kept in the prompt


def mcp_config():
    """MCPConfig for LangChain's MCPAdapter: two local stdio servers.

    FastMCP prefixes each tool with its server key, e.g. travel_places_search, booking_purchase.
    """
    env = {
        "TRIP_AGENT_STATE_DIR": str(STATE_DIR),
        "WEATHER_LIVE": os.environ.get("WEATHER_LIVE", "1" if LIVE_DATA_AVAILABLE else "0"),
        "LIVE_DATA": os.environ.get("LIVE_DATA", "1" if LIVE_DATA_AVAILABLE else "0"),
        "GOOGLE_MAPS_API_KEY": GOOGLE_MAPS_API_KEY,
        "PYTHONIOENCODING": "utf-8",
    }
    return {
        "mcpServers": {
            "travel": {"command": sys.executable, "args": [str(ROOT / "servers" / "travel_server.py")], "env": env},
            "booking": {"command": sys.executable, "args": [str(ROOT / "servers" / "booking_server.py")], "env": env},
        }
    }
