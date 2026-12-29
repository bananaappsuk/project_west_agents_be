"""report-agent typed-notes agent — native LangGraph.

Given the observation notes a supervisor typed into the report's boxes
({boxes: {box: text}, report_type}), suggest a written-up version of each box
that would change. A suggestion only: the CRM shows it beside the supervisor's
own text and they choose; nothing is saved until they press Save.

Payload and answer use the factory's generic slots, as `notes.py` explains.
"""

from __future__ import annotations

from typing import TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from ...base import BaseAgent
from ...registry import register
from ...report_typed import draft_from_typed


class TypedState(TypedDict, total=False):
    email: dict     # the typed boxes (generic input slot from the invoke API)
    analysis: dict  # TypedDraft as a dict


def _draft(state: TypedState) -> dict:
    return {"analysis": draft_from_typed(state.get("email") or {}).model_dump()}


@register
class TypedAgent(BaseAgent):
    app = "report-agent"
    key = "typed"

    def build(self):
        graph = StateGraph(TypedState)
        graph.add_node("draft", _draft)
        graph.set_entry_point("draft")
        graph.add_edge("draft", END)
        return graph.compile(checkpointer=MemorySaver())
