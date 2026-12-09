import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "servers"))
import travel_core, booking_core
from langchain_core.messages import ToolMessage
SPEC = {"travel": (travel_core, ["places_search", "route", "weather", "venue_status"]),
        "booking": (booking_core, ["offers_search", "offer_get", "purchase", "order_lookup"])}
class FakeMCPTool:
    def __init__(self, server, name, fn):
        self.name, self.fn, self.server = f"{server}_{name}", fn, server
        self.metadata = {"mcp": {"server": {"name": server}}}
    async def ainvoke(self, call):
        try:
            out = self.fn(**call["args"])
            return ToolMessage(content=json.dumps(out), tool_call_id=call["id"], artifact={"structured_content": out})
        except (travel_core.ToolFailure, booking_core.ToolFailure) as exc:
            return ToolMessage(content=str(exc), tool_call_id=call["id"], status="error")
class MCPAdapter:
    def __init__(self, config):
        assert "mcpServers" in config and set(config["mcpServers"]) == {"travel", "booking"}
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def list_tools(self):
        return [FakeMCPTool(s, n, getattr(mod, n)) for s, (mod, names) in SPEC.items() for n in names]
