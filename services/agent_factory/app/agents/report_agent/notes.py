"""report-agent notes agent — native LangGraph.

Given a supervisor's own notes from a Family Time session ({notes, report_type}),
produce text for each of the session record's boxes (consultation_notes,
arrival_summary, observations, activities, departure_summary, concerns_raised,
actions_required, recommendations), an empty string where the notes say nothing.

A suggestion only. The CRM puts it into the form's empty boxes and nothing is
saved until the supervisor has read it and pressed Save.

The factory's generic invoke passes the payload under the shared "email" input
slot, so this graph reads state["email"] as the notes payload, as the call agent
does for its call record. The answer goes out under "analysis", the key the
invoke route returns.
"""

from __future__ import annotations

from typing import TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from ...base import BaseAgent
from ...llm import fill_report_from_notes
from ...registry import register


class NotesState(TypedDict, total=False):
    email: dict     # the notes payload (generic input slot from the invoke API)
    analysis: dict  # ReportNotesFill as a dict


def _fill(state: NotesState) -> dict:
    return {"analysis": fill_report_from_notes(state.get("email") or {}).model_dump()}


@register
class NotesAgent(BaseAgent):
    app = "report-agent"
    key = "notes"

    def build(self):
        graph = StateGraph(NotesState)
        graph.add_node("fill", _fill)
        graph.set_entry_point("fill")
        graph.add_edge("fill", END)
        return graph.compile(checkpointer=MemorySaver())
