"""Runs one graph step for the UI: a new traveler message, or the answer to an approval.

Per call: open the two MCP servers (one session each, reused for every tool call in the
run), discover their tools, build the graph and run it. State lives in the checkpointer,
keyed by thread_id, so a run that paused at the approval gate resumes where it stopped.
"""
import asyncio

from langchain.mcp import MCPAdapter
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from . import config
from .graph import build_graph


def new_checkpointer():
    return InMemorySaver()


async def _run(payload, thread_id: str, checkpointer):
    async with MCPAdapter(config.mcp_config()) as adapter:
        tools = await adapter.list_tools()
        graph = build_graph(tools, checkpointer)
        run_config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 80}
        return await graph.ainvoke(payload, run_config)


def send_message(text: str, thread_id: str, checkpointer) -> dict:
    return asyncio.run(_run({"user_text": text}, thread_id, checkpointer))


def resume(decision: dict, thread_id: str, checkpointer) -> dict:
    return asyncio.run(_run(Command(resume=decision), thread_id, checkpointer))


def pending_interrupt(result: dict):
    """The approval payload if the run paused at the gate, else None."""
    items = result.get("__interrupt__") or []
    if not items:
        return None
    first = items[0]
    return getattr(first, "value", first)
