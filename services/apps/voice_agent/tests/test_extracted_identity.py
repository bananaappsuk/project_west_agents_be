"""What the agent heard about who was calling: stored, sent, and shown.

The client's complaint was that a call from a family with an open case was
treated as unrelated and dropped. Two things caused it: identifying details
were only extracted from referrals, and a call with no spoken case number was
never submitted. `test_intent_routing.py` covers the second. This covers the
first -- that the identifiers travel, intact, to the two places that need them.

One rule runs through all of it: these are what a caller *said*, not what is
true. A transcript mishears names and digits. So nothing here asserts that a
value is correct, only that it is carried faithfully and that an empty one is
absent rather than blank -- because a blank row beside "Date of birth" reads as
"there isn't one", which is a claim the agent is not entitled to make.

No database and no network: `crm_sync.crm_client` is a recording double and the
row is a stand-in with only the fields the serializer reads.

    .venv/Scripts/python.exe -m pytest tests/test_extracted_identity.py -q
"""

from __future__ import annotations

import pytest

from app import crm_sync
from app.schemas import serialize_recording


CALL = {
    "ext_id": "SYNTH-CALL-9",
    "call_date": "2026-11-20",
    "caller": "Unknown Caller",
    "phone": "01000 000000",
    "agent": "Reception",
    "duration": "2:00",
    "transcript": "SYNTHETIC. No real call.",
}

#: Everything the model is asked for, all at once. Deliberately obvious fiction.
HEARD = {
    "caller_name_stated": "Invented Caller",
    "date_of_birth": "03/04/2015",
    "contact_number_stated": "07700 900000",
    "mentioned_names": ["Fictional Child", "Made-up Worker"],
    "mentioned_references": ["ZE25P00344", "LA-0000"],
}

STAGED = {"activity_ref": "PW-A-REVIEW-1", "applied": False, "reference": None,
          "duplicate": False, "missing_fields": [], "needs_completion": False}


class _Crm:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def _record(self, kind, payload, answer):
        self.calls.append((kind, payload))
        return answer

    async def submit_referral(self, payload):
        return await self._record("referral", payload, dict(STAGED))

    async def submit_communication(self, payload):
        return await self._record("communication", payload, dict(STAGED))

    async def submit_change_request(self, payload):
        return await self._record("change_request", payload, dict(STAGED))

    async def submit_activity(self, payload):
        self.calls.append(("activity", payload))
        return {"activity_ref": "PW-A-0001", "duplicate": False}

    def body(self, kind: str) -> dict:
        return next(p for k, p in self.calls if k == kind)


@pytest.fixture
def crm(monkeypatch):
    double = _Crm()
    monkeypatch.setattr(crm_sync, "crm_client", double)
    monkeypatch.setattr(crm_sync.settings, "crm_enabled", True, raising=False)
    return double


# ── identity_of ─────────────────────────────────────────────────────────────
def test_only_the_fields_with_something_in_them_survive():
    """A reviewer should see the two fields that were heard, not five rows of
    blanks among which the one real value is lost."""
    out = crm_sync.identity_of({
        "caller_name_stated": "  Invented Caller  ",
        "date_of_birth": "",
        "contact_number_stated": "   ",
        "mentioned_names": [],
        "mentioned_references": ["ZE25P00344"],
        "summary": "not an identifier",
    })
    assert out == {
        "caller_name_stated": "Invented Caller",
        "mentioned_references": ["ZE25P00344"],
    }


def test_nothing_identified_is_an_empty_dict_not_a_row_of_blanks():
    assert crm_sync.identity_of({"intent": "NONE", "summary": "s"}) == {}
    assert crm_sync.identity_of({}) == {}


def test_only_the_known_identifiers_are_carried():
    """A field added to the analysis upstream does not silently become
    something the CRM is sent and the UI shows."""
    out = crm_sync.identity_of({**HEARD, "something_new": "should not travel"})
    assert set(out) == set(HEARD)


def test_a_list_of_odd_values_cannot_break_the_submission():
    """This builds an HTTP body. A stray non-string from an upstream change
    should cost that entry, never the whole contact."""
    out = crm_sync.identity_of({"mentioned_names": ["Real Name", None, 42, "  "]})
    assert out["mentioned_names"] == ["Real Name", "42"]


# ── it reaches every endpoint ───────────────────────────────────────────────
@pytest.mark.parametrize(
    "intent,kind",
    [
        ("REFERRAL", "referral"),
        ("CASE_COMMUNICATION", "communication"),
        ("NONE", "communication"),
        ("RESCHEDULE", "change_request"),
        ("CANCEL", "change_request"),
    ],
)
@pytest.mark.asyncio
async def test_what_was_heard_is_sent_whatever_the_call_turned_out_to_be(
    crm, intent, kind
):
    """Identity is not a referral-only concern. A family ringing about a case
    they already have is exactly who needs recognising, and they are never a
    referral."""
    await crm_sync.after_call_analysis(
        CALL, {"intent": intent, "summary": "A synthetic summary.", **HEARD}
    )
    body = crm.body(kind)
    for key, value in HEARD.items():
        assert body[key] == value, key


@pytest.mark.asyncio
async def test_the_identifiers_are_top_level_and_not_buried_in_source_payload(crm):
    """`source_payload` is on the review screen's not-editable list, so a date
    of birth inside it would be stored and never seen by the coordinator it was
    extracted for."""
    await crm_sync.after_call_analysis(
        CALL, {"intent": "CASE_COMMUNICATION", "summary": "s", **HEARD}
    )
    body = crm.body("communication")
    assert "date_of_birth" in body
    assert "date_of_birth" not in (body.get("source_payload") or {})


@pytest.mark.asyncio
async def test_a_call_that_identified_nobody_adds_no_empty_keys(crm):
    await crm_sync.after_call_analysis(CALL, {"intent": "NONE", "summary": "s"})
    body = crm.body("communication")
    assert not any(k in body for k in HEARD)


# ── what the frontend is told ───────────────────────────────────────────────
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
            extracted=None,
        )
        defaults.update(kw)
        for k, v in defaults.items():
            setattr(self, k, v)


def test_the_key_is_absent_when_there_is_nothing_to_show():
    """Absent rather than `{}`, so the UI renders no panel at all instead of an
    empty one. Covers both a call that identified nobody and a call analysed
    before any of this existed."""
    assert "extracted" not in serialize_recording(_Row(extracted=None))
    assert "extracted" not in serialize_recording(_Row(extracted={}))


def test_what_was_heard_reaches_the_browser():
    body = serialize_recording(_Row(extracted=dict(HEARD)))
    assert body["extracted"] == HEARD


def test_empty_values_inside_are_dropped_rather_than_sent_as_blanks():
    body = serialize_recording(
        _Row(extracted={"caller_name_stated": "Invented Caller",
                        "date_of_birth": "   ", "mentioned_names": ["", "  "]})
    )
    assert body["extracted"] == {"caller_name_stated": "Invented Caller"}


def test_the_ui_is_shown_only_the_identifiers_it_was_designed_for():
    """The column is JSON written from a prompt that will change. A field added
    upstream must not appear on a screen nobody designed it for."""
    body = serialize_recording(
        _Row(extracted={"caller_name_stated": "Invented Caller",
                        "safeguarding_notes": "should never be rendered"})
    )
    assert body["extracted"] == {"caller_name_stated": "Invented Caller"}


@pytest.mark.parametrize("junk", ["a string", 42, ["a", "list"], True])
def test_an_unexpected_column_value_costs_the_panel_not_the_page(junk):
    """A row written by something other than this code must not 500 the
    recording that holds it."""
    assert "extracted" not in serialize_recording(_Row(extracted=junk))


def test_the_stored_identity_is_exactly_what_the_crm_was_sent():
    """One definition, so what a coordinator reviews and what the Voice Agent's
    own screen shows cannot drift apart."""
    analysis = {"intent": "CASE_COMMUNICATION", "summary": "s", **HEARD}
    stored = crm_sync.identity_of(analysis)
    assert serialize_recording(_Row(extracted=stored))["extracted"] == HEARD
