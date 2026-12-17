"""The outgoing-summary backfill: the model is sent what a new call sends, and
only real, reviewed changes are saved."""

from __future__ import annotations

import ast
import os
from types import SimpleNamespace

import backfill_outgoing_summaries as bf
from app.orchestration import CALL_PAYLOAD_FIELDS

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "backfill_outgoing_summaries.py")


def _row(**over):
    base = dict(ext_id="E1", call_date="2026-12-11", caller="Gussie", phone="+44",
                agent="Pauline", duration="3:01", transcript="hello",
                direction="outbound", summary="old")
    base.update(over)
    return SimpleNamespace(**base)


def test_the_payload_is_the_live_payload_plus_direction():
    payload = bf.call_payload(_row())
    assert set(payload) == set(CALL_PAYLOAD_FIELDS) | {"direction"}
    assert payload["direction"] == "outbound"
    assert payload["transcript"] == "hello"
    # Nothing else from the row leaks into the prompt.
    assert "summary" not in payload


def test_a_missing_field_is_sent_as_empty():
    payload = bf.call_payload(_row(phone=None, direction=None))
    assert payload["phone"] == ""
    assert payload["direction"] == ""


def test_only_the_summary_is_taken_from_the_response():
    assert bf.new_summary({"analysis": {"summary": "  Project West called Gussie.  ",
                                        "category": "x"}}) == "Project West called Gussie."
    assert bf.new_summary({"analysis": {}}) == ""
    assert bf.new_summary({}) == ""
    assert bf.new_summary(None) == ""


def test_only_real_changes_are_applied():
    entries = [
        {"id": "1", "ext_id": "A", "old_summary": "old", "new_summary": "new"},
        {"id": "2", "ext_id": "B", "old_summary": "same", "new_summary": "same"},
        {"id": "3", "ext_id": "C", "old_summary": "old", "new_summary": "   "},
        {"id": "4", "ext_id": "D", "old_summary": "old", "new_summary": "other"},
    ]
    assert [e["id"] for e in bf.changes_to_apply(entries, set())] == ["1", "4"]
    assert [e["id"] for e in bf.changes_to_apply(entries, {"D"})] == ["4"]


def test_the_script_writes_only_the_summary_column():
    """Every `.values(...)` in the script sets `summary` and nothing else."""
    tree = ast.parse(open(SCRIPT, encoding="utf-8").read())
    value_calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "values"
    ]
    assert value_calls, "expected one update"
    for call in value_calls:
        assert [k.arg for k in call.keywords] == ["summary"]
        assert not call.args


def test_the_script_never_talks_to_the_crm():
    source = open(SCRIPT, encoding="utf-8").read()
    assert "crm_client" not in source
    assert "crm_sync" not in source
