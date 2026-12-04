"""The queue reference stays reachable after a coordinator decides.

`crm_reference` follows the outcome: it holds the activity reference while a
call waits for a decision, and is replaced by the case or referral reference
once one is made. That is the right thing for a field called "reference", and
it meant that after approval there was nowhere on screen saying which review
item the call had been -- which is exactly what somebody has to quote when
asking the CRM about it.

`activity_ref` is a separate column, written at submission and never
reassigned, so serialising it costs nothing and makes the queue item nameable
for the life of the call.
"""

from __future__ import annotations

from app.schemas import serialize_recording


class _Row:
    """Only the fields serialize_recording reads."""

    def __init__(self, **kw):
        defaults = dict(
            id="r1", ext_id="e1", source_type="bt_cloud", label=None, caller="A",
            phone="", agent="", call_date="2026-03-09", duration="1:00",
            transcript="", content_uri=None, audio_key=None, transcript_segments=None,
            summary="", category="unclassified", flags=[], route="", priority="Medium",
            risk="Low", sentiment="Neutral", needs_reply=False, ai_reply="",
            reply_status="none", analysis_status="done", intent="NONE",
            crm_status="none", crm_reference=None, activity_ref=None,
            status="new", created_at=None,
        )
        defaults.update(kw)
        for k, v in defaults.items():
            setattr(self, k, v)


def test_the_activity_reference_reaches_the_browser():
    body = serialize_recording(_Row(activity_ref="PW-A-2026-0550"))
    assert body["activityRef"] == "PW-A-2026-0550"


def test_a_call_that_never_reached_the_crm_has_none():
    """Not an empty string: the UI shows the row only when there is one, and
    "" would render an empty line rather than no line."""
    assert serialize_recording(_Row())["activityRef"] is None


def test_it_survives_the_decision_that_moves_the_other_reference():
    """The whole point. Once approved, `crmReference` is the case and the
    activity reference is only still available because it has its own key."""
    body = serialize_recording(
        _Row(
            activity_ref="PW-A-2026-0550",
            crm_reference="PW-2026-0075",
            crm_status="sent",
        )
    )
    assert body["crmReference"] == "PW-2026-0075"
    assert body["activityRef"] == "PW-A-2026-0550"


def test_while_waiting_the_two_agree():
    """Before a decision they are the same value, which is not a fault: one is
    the queue item and the other is "the reference that currently applies",
    and while it waits those are the same thing."""
    body = serialize_recording(
        _Row(
            activity_ref="PW-A-2026-0437",
            crm_reference="PW-A-2026-0437",
            crm_status="pending_approval",
        )
    )
    assert body["crmReference"] == body["activityRef"] == "PW-A-2026-0437"
