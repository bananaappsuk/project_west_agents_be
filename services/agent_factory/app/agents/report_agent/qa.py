"""report-agent QA agent — native LangGraph.

Given a supervisor's Family Time report, their original notes if any, and the
session record, answer with the supervisor-stage quality checklist: each check
pass, not applicable (with a reason) or issue (with detail and, where the
supervisor can answer it, a question). See `app.report_qa`.

A check, not an edit. The CRM shows the findings to the supervisor, who
corrects the report themselves; nothing here writes to the report.

The factory's generic invoke passes the payload under the shared "email" input
slot, so this graph reads state["email"] as the report payload, as the notes
agent does. The answer goes out under "analysis", the key the invoke route
returns.
"""

from __future__ import annotations

from typing import TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from ...base import BaseAgent
from ...registry import register
from ...report_qa import check_report_quality


class QaState(TypedDict, total=False):
    email: dict     # the report payload (generic input slot from the invoke API)
    analysis: dict  # ReportQaResult as a dict


def _check(state: QaState) -> dict:
    return {"analysis": check_report_quality(state.get("email") or {}).model_dump()}


@register
class QaAgent(BaseAgent):
    app = "report-agent"
    key = "qa"

    def build(self):
        graph = StateGraph(QaState)
        graph.add_node("check", _check)
        graph.set_entry_point("check")
        graph.add_edge("check", END)
        return graph.compile(checkpointer=MemorySaver())
