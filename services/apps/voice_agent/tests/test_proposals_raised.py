"""A question is asked once, not once per re-run of the backlog.

POST /intake/proposal does not deduplicate: every call creates another row in
a coordinator's queue. That is the right default for the CRM, which cannot
tell a correction from a repeat, and it makes the caller responsible.

Re-analysis is routine here. `orchestration` says so itself where it guards the
suggested case -- "a re-analysis of an old call must not demote a confirmed
case back to a guess, which is exactly what re-running the backlog would
otherwise do" -- and the same re-run would ask every unresolved question again.

All data is synthetic.

    .venv/Scripts/python.exe -m pytest tests/test_proposals_raised.py -q
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path

from app import proposal_log

AT = datetime(2026, 12, 23, 9, 0, tzinfo=timezone.utc)


# ── reading ─────────────────────────────────────────────────────────────────
def test_a_kind_already_raised_is_recognised():
    assert proposal_log.already_raised({"CASE_MATCH": AT.isoformat()}, "CASE_MATCH")


def test_a_kind_not_raised_is_not():
    assert not proposal_log.already_raised({"CALL_FOLLOW_UP": AT.isoformat()}, "CASE_MATCH")


def test_nothing_raised_yet_reads_as_nothing_raised():
    assert not proposal_log.already_raised(None, "CASE_MATCH")
    assert not proposal_log.already_raised({}, "CASE_MATCH")


def test_an_empty_value_does_not_count_as_raised():
    """A key written with no timestamp is not evidence that anything was sent."""
    assert not proposal_log.already_raised({"CASE_MATCH": ""}, "CASE_MATCH")
    assert not proposal_log.already_raised({"CASE_MATCH": None}, "CASE_MATCH")
    assert not proposal_log.already_raised({"CASE_MATCH": "   "}, "CASE_MATCH")


def test_an_unreadable_column_reads_as_nothing_raised():
    """The direction that keeps working. A row whose column holds a string or
    a list has no record of this kind being raised, and the worst that follows
    is one duplicate. Reading it as "already raised" would silently stop
    proposing altogether, and nothing would show that it had."""
    for stored in ("CASE_MATCH", ["CASE_MATCH"], 7, True):
        assert not proposal_log.already_raised(stored, "CASE_MATCH")


# ── writing ─────────────────────────────────────────────────────────────────
def test_raising_a_kind_records_it():
    assert proposal_log.with_raised(None, "CASE_MATCH", at=AT) == {
        "CASE_MATCH": AT.isoformat()
    }


def test_recording_one_kind_keeps_the_others():
    before = {"CALL_FOLLOW_UP": "2026-12-01T00:00:00+00:00"}
    after = proposal_log.with_raised(before, "CASE_MATCH", at=AT)
    assert after == {"CALL_FOLLOW_UP": "2026-12-01T00:00:00+00:00", "CASE_MATCH": AT.isoformat()}


def test_the_stored_value_is_not_mutated():
    """The caller holds a value loaded from the database and may not write it.
    A function that quietly edited its argument would be the wrong shape for
    something tested on what it returns."""
    before = {"CALL_FOLLOW_UP": "2026-12-01T00:00:00+00:00"}
    proposal_log.with_raised(before, "CASE_MATCH", at=AT)
    assert before == {"CALL_FOLLOW_UP": "2026-12-01T00:00:00+00:00"}


def test_raising_the_same_kind_twice_just_moves_the_timestamp():
    once = proposal_log.with_raised(None, "CASE_MATCH", at=AT)
    twice = proposal_log.with_raised(once, "CASE_MATCH", at=datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert list(twice) == ["CASE_MATCH"]
    assert twice["CASE_MATCH"] != once["CASE_MATCH"]


def test_an_unreadable_column_is_replaced_rather_than_extended():
    assert proposal_log.with_raised("nonsense", "CASE_MATCH", at=AT) == {
        "CASE_MATCH": AT.isoformat()
    }


def test_non_string_entries_are_dropped_on_the_way_through():
    """Only this module writes the column, so these cannot arrive from correct
    behaviour -- but it is written on every re-analysis, and a value that grew
    junk would keep it forever."""
    after = proposal_log.with_raised({"CASE_MATCH": 7, "CALL_FOLLOW_UP": "x"}, "OTHER", at=AT)
    assert "CASE_MATCH" not in after
    assert after["CALL_FOLLOW_UP"] == "x"


def test_the_record_cannot_grow_without_bound():
    """A malformed stored value must not grow on a column written every run.
    Unreachable from correct behaviour: the CRM has four kinds and a machine
    may raise three."""
    stored = {f"KIND_{n}": f"2026-12-{n + 1:02d}T00:00:00+00:00" for n in range(40)}
    after = proposal_log.with_raised(stored, "CASE_MATCH", at=AT)
    assert len(after) <= proposal_log.MAX_KINDS
    assert "CASE_MATCH" in after


def test_what_is_written_is_what_is_then_read():
    """The two halves agree, which is the only thing the column is for."""
    stored = proposal_log.with_raised(None, "CASE_MATCH", at=AT)
    assert proposal_log.already_raised(stored, "CASE_MATCH")
    assert not proposal_log.already_raised(stored, "CALL_FOLLOW_UP")


# ── the two copies ──────────────────────────────────────────────────────────
def test_the_mail_agent_carries_the_same_module():
    """Deployed separately, sharing no library, so the guard is duplicated --
    as `crm_sync`, `case_review` and `commitments` are. A coordinator reading
    one queue and then the other must not find one of them asking twice."""
    import pytest

    here = Path(__file__).resolve().parent.parent / "app" / "proposal_log.py"
    there = here.parent.parent.parent / "mail_agent" / "app" / "proposal_log.py"
    if not there.exists():
        pytest.skip("the mail agent is not in this checkout")

    def code(path: Path) -> str:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        first = tree.body[0] if tree.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(getattr(first, "value", None), ast.Constant)
            and isinstance(first.value.value, str)
        ):
            tree.body = tree.body[1:]
        return ast.dump(tree)

    assert code(here) == code(there), (
        "app/proposal_log.py has drifted between the two services; apply the "
        "change to both copies"
    )
