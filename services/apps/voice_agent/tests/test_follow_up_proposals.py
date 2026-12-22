"""A promise made on a call becomes something a coordinator decides.

Scenario 03 of the case management pack -- "a coordinator promises to confirm
arrangements by Friday" -- end to end on our side of it. The commitment is
extracted by the factory, stored on the row, and then put to the CRM as a
`CALL_FOLLOW_UP` proposal: an agent saying "this looks like work we owe",
never an agent creating work.

What these tests are really guarding is the set of things the proposal must
NOT carry. A case reference we guessed, a confidence we invented, a batch of
commitments a coordinator can only accept or reject as one lump -- each would
be a way for the agent to make a decision that belongs to a person, and each
is cheap to reintroduce by accident.

All data is synthetic.

    .venv/Scripts/python.exe -m pytest tests/test_follow_up_proposals.py -q
"""

from __future__ import annotations

import pytest

from app import crm_sync
from tests.test_intent_routing import CALL, analysis, crm  # noqa: F401  (fixture)

ACTIVITY = "PW-A-0001"


def commitment(**overrides) -> dict:
    base = {
        "what": "email the updated session times",
        "owner": "US",
        "owner_name": "Priya Nandakumar",
        "due": "2026-12-04",
        "quote": "I'll email the updated times over to you by Friday.",
    }
    base.update(overrides)
    return base


def built(*commitments, activity_ref: str | None = ACTIVITY) -> list[dict]:
    return crm_sync.follow_up_proposals(
        {"commitments": list(commitments)}, activity_ref=activity_ref
    )


# ── which commitments become proposals ──────────────────────────────────────
def test_a_promise_we_made_becomes_one_proposal():
    [proposal] = built(commitment())
    assert proposal["kind"] == "CALL_FOLLOW_UP"
    assert proposal["summary"] == "Email the updated session times"
    assert proposal["activity_ref"] == ACTIVITY


def test_a_promise_someone_else_made_does_not():
    """A parent saying they will send a letter is worth recording and worth a
    coordinator seeing. It is not work this centre can assign to anybody, and
    a task queue full of other people's promises stops being a list of what we
    owe -- which is the only thing it is useful for."""
    assert built(commitment(owner="THEM")) == []


def test_an_unclear_owner_does_not_either():
    """UNCLEAR means the model could not tell who promised. Turning that into
    our task guesses the answer in the direction that creates work."""
    assert built(commitment(owner="UNCLEAR")) == []


def test_a_call_with_nothing_promised_proposes_nothing():
    """The ordinary answer for most calls, and it must cost no queue rows."""
    assert built() == []
    assert crm_sync.follow_up_proposals({}, activity_ref=ACTIVITY) == []


def test_each_promise_gets_its_own_proposal():
    """One proposal, one decision, one task.

    Batched into a single row a coordinator could only take or leave the lot,
    and the common case is exactly the one that breaks: two real follow-ups
    and a third the model misheard.
    """
    proposals = built(
        commitment(what="email the updated session times"),
        commitment(what="send the contact centre address"),
        commitment(what="call the social worker back"),
    )
    assert [p["summary"] for p in proposals] == [
        "Email the updated session times",
        "Send the contact centre address",
        "Call the social worker back",
    ]


def test_the_soonest_promise_is_proposed_first():
    """`open_commitments` orders them and this inherits that, deliberately.

    A coordinator working down the queue meets the nearest deadline first,
    and an undated promise sorts last rather than being dropped -- undated is
    unmeasured, not unimportant.
    """
    proposals = built(
        commitment(what="send the address", due=""),
        commitment(what="call the social worker", due="2026-12-09"),
        commitment(what="email the times", due="2026-12-04"),
    )
    assert [p["summary"] for p in proposals] == [
        "Email the times",
        "Call the social worker",
        "Send the address",
    ]


# ── what must never be on it ────────────────────────────────────────────────
def test_no_case_reference_is_ever_sent():
    """Even when the call quoted one.

    The agent cannot search the CRM, so any reference it holds came out of
    what somebody said. `/intake/proposal` answers an unknown or restricted
    reference with a 404, which would lose the proposal entirely -- and
    proposing a case we guessed is the exact thing this mechanism exists to
    stop. The activity reference is the CRM's own, issued seconds earlier.
    """
    [proposal] = crm_sync.follow_up_proposals(
        {"commitments": [commitment()], "case_ref": "PW-2026-0075"},
        activity_ref=ACTIVITY,
    )
    assert "case_ref" not in proposal


def test_no_confidence_is_invented():
    """We have no calibrated number for "did they really promise this", and
    the CRM reads an absent confidence as "Needs a decision" -- which is the
    honest state. A fabricated 0.8 would read as "Likely match, check"."""
    [proposal] = built(commitment())
    assert "confidence" not in proposal


def test_the_proposal_cannot_arrive_already_decided():
    """Nothing in the payload could set a status or a decision. The CRM's
    schema has no field for either, and this asserts we are not trying."""
    [proposal] = built(commitment())
    forbidden = {"status", "decided_by", "decided_at", "proposed_by", "owner_id"}
    assert forbidden.isdisjoint(proposal)


# ── the due date, and saying so when there is none ──────────────────────────
def test_a_missing_due_date_is_said_out_loud():
    """The measured weakness of extraction, surfaced rather than papered over.

    `_tidy_commitments` blanks a date it could not read because blank is
    recoverable and wrong is not. The person who can supply it is the
    coordinator reading this row, and they can only do that if told.
    """
    [proposal] = built(commitment(due=""))
    assert "No due date could be read" in proposal["uncertainty_note"]


def test_a_due_date_that_resolved_raises_no_doubt():
    [proposal] = built(commitment(due="2026-12-04"))
    assert proposal["uncertainty_note"] is None


def test_the_date_travels_in_the_options_for_the_task():
    [proposal] = built(commitment(due="2026-12-04"))
    assert proposal["options"]["commitment"]["due"] == "2026-12-04"


# ── the evidence a coordinator reads ────────────────────────────────────────
def test_the_verbatim_quote_is_what_they_are_shown():
    """The quote is the whole reason this can be decided without listening to
    the call again. `_tidy_commitments` has already refused any commitment
    whose quote is not in the transcript."""
    [proposal] = built(commitment())
    assert "I'll email the updated times over to you by Friday." in proposal["detail"]


def test_who_said_it_is_named_when_known():
    [proposal] = built(commitment(owner_name="Priya Nandakumar"))
    assert "Priya Nandakumar" in proposal["detail"]


def test_an_unnamed_speaker_is_not_invented():
    [proposal] = built(commitment(owner_name=""))
    assert "Attributed to" not in proposal["detail"]


def test_the_commitment_travels_whole_for_the_executor():
    """The CRM builds its task from `options["commitment"]`, so the shape it
    reads is stated here rather than left to be inferred."""
    [proposal] = built(commitment())
    assert set(proposal["options"]["commitment"]) == {
        "what", "owner", "owner_name", "due", "quote",
    }


# ── bounds and junk ─────────────────────────────────────────────────────────
def test_a_long_promise_is_trimmed_rather_than_refused():
    """The CRM caps a summary at 255 and 422s a longer one.

    Two bounds sit between a rambling promise and that refusal, and the inner
    one binds first: `commitments_of` already holds `what` to 200. So the
    summary cap is a second belt that this path cannot reach -- which is the
    point of checking, because the day `what` grows is the day it matters.
    """
    [proposal] = built(commitment(what="x" * 400))
    assert len(proposal["summary"]) == 200
    assert len(proposal["summary"]) <= crm_sync._SUMMARY_MAX


def test_a_commitment_with_no_words_is_dropped():
    assert built(commitment(what="")) == []
    assert built(commitment(what="   ")) == []


def test_a_commitment_with_no_quote_is_dropped():
    """Without the quote there is no evidence, and the row would ask a
    coordinator to take the model's word for it."""
    assert built(commitment(quote="")) == []


# ── the anchor ──────────────────────────────────────────────────────────────
def test_nothing_is_proposed_without_an_activity_reference():
    """A proposal with nothing to anchor it to is a queue row nobody can trace
    back to the call it came from. The activity log is best-effort, so this is
    a state that really happens."""
    assert built(commitment(), activity_ref=None) == []
    assert built(commitment(), activity_ref="") == []


# ── sending ─────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_the_proposals_reach_the_crm(crm):  # noqa: F811
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", commitments=[commitment()])
    )
    # Selected by kind rather than taken as the only one. This call is a
    # CASE_COMMUNICATION the CRM matched nothing for, so it now also raises a
    # CASE_MATCH asking which case it belongs to -- see
    # `test_case_match_proposals`. Both are correct and they are different
    # questions; this test is about the follow-up.
    [sent] = [p for p in crm.bodies("proposal") if p["kind"] == "CALL_FOLLOW_UP"]
    assert sent["activity_ref"] == "PW-A-0001"


@pytest.mark.asyncio
async def test_they_are_raised_after_the_activity_log(crm):  # noqa: F811
    """Order, not decoration: the proposal carries the activity reference, so
    it cannot be raised before the activity log has returned one."""
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", commitments=[commitment()])
    )
    kinds = crm.kinds()
    assert kinds.index("activity") < kinds.index("proposal")


@pytest.mark.asyncio
async def test_a_refused_proposal_does_not_fail_the_call(crm, monkeypatch):  # noqa: F811
    """The submission has already happened by this point. A CRM that is down,
    or one that refuses the proposal, must not turn a call that was filed
    successfully into a failed one -- the promise is still on our row and
    still on our screen."""
    async def boom(payload):
        raise RuntimeError("CRM said no")

    monkeypatch.setattr(crm.__class__, "submit_proposal", staticmethod(boom))
    status, _, activity_ref, _ = await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", commitments=[commitment()])
    )
    assert status == "pending_approval"
    assert activity_ref == "PW-A-0001"


@pytest.mark.asyncio
async def test_one_refusal_does_not_cost_the_others(crm, monkeypatch):  # noqa: F811
    """Each proposal is sent on its own, so a single bad one is a single loss."""
    seen: list[dict] = []
    calls = {"n": 0}

    async def flaky(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("CRM said no")
        seen.append(payload)
        return {"status": "AWAITING_DECISION"}

    monkeypatch.setattr(crm.__class__, "submit_proposal", staticmethod(flaky))
    sent = await crm_sync._propose_follow_ups(
        built(commitment(what="first thing"), commitment(what="second thing")),
        ext_id="e1",
    )
    assert sent == 1
    assert [p["summary"] for p in seen] == ["Second thing"]


@pytest.mark.asyncio
async def test_nothing_is_proposed_while_crm_sync_is_off(monkeypatch):
    """The switch is checked once, at the top of `after_call_analysis`, and
    this path is inside it."""
    from tests.test_intent_routing import _Crm

    double = _Crm()
    monkeypatch.setattr(crm_sync, "crm_client", double)
    monkeypatch.setattr(crm_sync.settings, "crm_enabled", False, raising=False)
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", commitments=[commitment()])
    )
    assert double.calls == []
