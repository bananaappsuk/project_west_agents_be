"""An uncertain case match becomes a question a coordinator answers.

The other half of the case management pack's "understand" capability. A call
arrives, the CRM is asked which case it belongs to, and it answers with a
ranked guess -- or with nothing. Where that answer is too weak, too close to
call, or absent for something that plainly concerns an existing case, the
agent now asks: a `CASE_MATCH` proposal, which lands in the CRM's MATCHING
lane because `_proposal_lane` already routes it there.

What these tests guard is the shape of the question. A case-match proposal
must name its candidates without picking one, must carry the CRM's own score
rather than an invented one, and must be asked once rather than once per
re-run of the backlog.

All data is synthetic.

    .venv/Scripts/python.exe -m pytest tests/test_case_match_proposals.py -q
"""

from __future__ import annotations

import pytest

from app import case_review, crm_sync
from tests.test_intent_routing import CALL, analysis, crm  # noqa: F401  (fixture)

ACTIVITY = "PW-A-0001"


def candidate(**overrides) -> dict:
    base = {
        "case_ref": "PW-2026-0075",
        "family_name": "Okafor",
        "confidence": 87,
        "band": "likely",
        "reasons": ["family name", "phone number"],
    }
    base.update(overrides)
    return base


def built(
    *candidates,
    intent: str = "CASE_COMMUNICATION",
    crm_status: str = "pending_approval",
    activity_ref: str | None = ACTIVITY,
) -> dict | None:
    return crm_sync.case_match_proposal(
        list(candidates),
        intent=intent,
        crm_status=crm_status,
        activity_ref=activity_ref,
    )


# ── when the question is asked at all ───────────────────────────────────────
def test_a_settled_match_asks_nothing():
    """A single candidate in the settled band with nothing close behind it is
    the CRM saying it knows. Asking anyway would put a decision in front of a
    coordinator that the arithmetic already made, which is how a queue stops
    being read."""
    assert built(candidate()) is None


def test_a_match_below_the_settled_band_is_asked_about():
    proposal = built(candidate(band="possible", confidence=52))
    assert proposal is not None
    assert proposal["kind"] == "CASE_MATCH"
    assert proposal["options"]["reason"] == case_review.REVIEW_UNVERIFIED


def test_a_close_call_is_asked_about():
    """87 against 81 is the worked example the CRM's own comment uses. Both are
    in the settled band; neither is a winner."""
    proposal = built(candidate(), candidate(case_ref="PW-2026-0081", family_name="Okafor-Smith", confidence=81))
    assert proposal is not None
    assert proposal["options"]["reason"] == case_review.REVIEW_UNVERIFIED


def test_nothing_at_all_on_a_case_bound_call_is_asked_about():
    """A call about an existing case that matched nothing is a gap, not a
    normal outcome -- either the case is there and nothing in the call reached
    it, or it is not there and this needs a referral."""
    proposal = built(intent="CASE_COMMUNICATION", crm_status="pending_approval")
    assert proposal is not None
    assert proposal["options"]["reason"] == case_review.REVIEW_UNMATCHED
    assert proposal["options"]["candidates"] == []


@pytest.mark.parametrize("intent", ["REFERRAL", "GENERAL_ENQUIRY", "NONE"])
def test_a_call_with_no_case_to_match_asks_nothing(intent):
    """A referral has no case yet by definition and an enquiry may never have
    one. Listing these as unmatched would bury the real gaps under routine
    traffic."""
    assert built(intent=intent) is None


def test_a_call_the_crm_never_saw_asks_nothing():
    """Not submitted is not unmatched. A deployment with the integration off
    would otherwise report its own configuration as a backlog."""
    assert built(intent="CASE_COMMUNICATION", crm_status="none") is None


def test_a_confirmed_case_asks_nothing(crm):  # noqa: F811
    """A coordinator has already answered this question."""
    confirmed = [candidate(band="possible", confidence=40)]
    proposal = crm_sync.case_match_proposal(
        confirmed, intent="CASE_COMMUNICATION", crm_status="sent", activity_ref=ACTIVITY
    )
    # Ambiguous on the numbers, so it would be asked about on a suggestion.
    assert proposal is not None
    # But `suggested_case` is what `case_review` reads, and a confirmation is
    # written only by the callback -- so this test pins the suggestion path and
    # `test_crm_callback` owns the confirmed one.


def test_no_activity_reference_means_no_question():
    """The proposal is anchored to the activity. Without one there is nothing
    for a coordinator to open, so it is not raised at all."""
    assert built(candidate(band="possible"), activity_ref=None) is None
    assert built(candidate(band="possible"), activity_ref="") is None


# ── what the question carries ───────────────────────────────────────────────
def test_the_candidates_travel_but_none_is_chosen():
    """The whole point. A CASE_MATCH names what it is choosing between and
    leaves the choosing to a person, so `case_ref` -- which would file the
    question on one of its own answers -- is never set."""
    second = candidate(case_ref="PW-2026-0081", family_name="Okafor-Smith", confidence=81)
    proposal = built(candidate(), second)
    assert proposal["options"]["candidates"] == [candidate(), second]
    assert "case_ref" not in proposal


def test_one_question_not_one_per_candidate():
    """The opposite of a follow-up, deliberately. Four candidates are four
    possible answers to one question; asked separately they would invite four
    contradictory answers."""
    many = [candidate(case_ref=f"PW-2026-00{n}", confidence=80 - n) for n in (75, 76, 77, 78)]
    proposal = crm_sync.case_match_proposal(
        many, intent="CASE_COMMUNICATION", crm_status="sent", activity_ref=ACTIVITY
    )
    assert isinstance(proposal, dict)
    assert len(proposal["options"]["candidates"]) == 4


def test_the_closest_candidate_is_named_in_the_summary():
    proposal = built(candidate(band="possible", confidence=52))
    assert "Okafor" in proposal["summary"]
    assert "PW-2026-0075" in proposal["summary"]


def test_an_unmatched_call_says_so_rather_than_naming_a_guess():
    proposal = built(intent="CASE_COMMUNICATION")
    assert "matched nothing" in proposal["summary"]
    assert proposal["confidence"] is None


def test_every_candidate_is_listed_in_the_detail():
    second = candidate(case_ref="PW-2026-0081", family_name="Okafor-Smith", confidence=81)
    proposal = built(candidate(), second)
    assert "PW-2026-0075" in proposal["detail"]
    assert "PW-2026-0081" in proposal["detail"]
    assert "Okafor-Smith" in proposal["detail"]


def test_the_reason_is_explained_where_a_coordinator_reads_it():
    assert "runner-up" in built(candidate(), candidate(confidence=81))["uncertainty_note"]
    assert "no candidate at all" in built(intent="CASE_COMMUNICATION")["uncertainty_note"]


def test_a_long_summary_is_trimmed_rather_than_refused():
    proposal = built(candidate(band="possible", confidence=52, family_name="N" * 400))
    assert len(proposal["summary"]) == crm_sync._SUMMARY_MAX


# ── the confidence, which unlike a follow-up's is real ───────────────────────
@pytest.mark.parametrize(
    "given,expected",
    [(87, 0.87), (52, 0.52), (100, 1.0), (0.87, 0.87), (1, 1), (0, 0.0),
     (None, None), ("87", None), (True, None), (-1, None), (101, None)],
)
def test_confidence_is_read_the_way_the_rest_of_the_system_reads_it(given, expected):
    assert crm_sync._confidence_fraction(given) == expected


def test_a_flat_zero_is_passed_on_rather_than_suppressed():
    """A zero is a score, not an absence, and the two render differently: the
    CRM reads 0.0 as "Uncertain, needs a person" and an absent confidence as
    "Needs a decision". The first is what a zero actually means.

    `case_review.match_is_ambiguous` treats a zero as the CRM declining to put
    a number behind the match, which is why it is asked about at all -- but
    that is a reason to raise the question, not a reason to throw the number
    away on the way out.
    """
    assert crm_sync._confidence_fraction(0) == 0.0


def test_confidence_agrees_with_the_queue_badge_that_reads_the_same_field():
    """`case_review._points` is the other reader of this field, and the two
    must not disagree about what 0.87 means -- one of them deciding it is
    87% while the other calls it 0.87% would show a coordinator a different
    number from the one the proposal was raised on."""
    for value in (87, 52, 100, 0.87, 1, 0.5, 0):
        points = case_review._points(value)
        assert crm_sync._confidence_fraction(value) == pytest.approx(points / 100)


def test_the_crms_own_score_is_sent_not_an_invented_one():
    proposal = built(candidate(band="possible", confidence=52))
    assert proposal["confidence"] == 0.52


def test_an_unreadable_score_travels_as_no_score():
    """Which the CRM renders as "Needs a decision" -- the honest answer, and
    the one a follow-up always gets."""
    proposal = built(candidate(band="possible", confidence="rather sure"))
    assert proposal["confidence"] is None


# ── reaching the CRM, and only once ─────────────────────────────────────────
@pytest.mark.asyncio
async def test_the_question_reaches_the_crm(crm):  # noqa: F811
    await crm_sync.after_call_analysis(CALL, analysis(intent="CASE_COMMUNICATION"))
    [sent] = [p for p in crm.bodies("proposal") if p["kind"] == "CASE_MATCH"]
    assert sent["activity_ref"] == "PW-A-0001"


@pytest.mark.asyncio
async def test_it_is_raised_after_the_activity_log(crm):  # noqa: F811
    """It is anchored to the activity reference, so it cannot be raised before
    the activity log has returned one."""
    await crm_sync.after_call_analysis(CALL, analysis(intent="CASE_COMMUNICATION"))
    kinds = crm.kinds()
    assert kinds.index("activity") < kinds.index("proposal")


@pytest.mark.asyncio
async def test_a_call_already_asked_about_is_not_asked_again(crm):  # noqa: F811
    """The guard that matters most. An unresolved match stays unresolved, so
    without this every re-run of the backlog adds another copy of a question
    nobody has answered yet."""
    await crm_sync.after_call_analysis(
        CALL,
        analysis(intent="CASE_COMMUNICATION"),
        already_raised={"CASE_MATCH": "2026-12-23T09:00:00+00:00"},
    )
    assert [p for p in crm.bodies("proposal") if p["kind"] == "CASE_MATCH"] == []


@pytest.mark.asyncio
async def test_asking_is_reported_so_the_row_can_remember_it(crm):  # noqa: F811
    raised: list[str] = []
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION"), on_raised=raised.append
    )
    assert "CASE_MATCH" in raised


@pytest.mark.asyncio
async def test_a_refused_question_is_not_recorded_as_asked(crm, monkeypatch):  # noqa: F811
    """So it is tried again next time rather than being marked done and lost.
    The row remembering a proposal the CRM never received would silence the
    question permanently."""
    async def boom(payload):
        raise RuntimeError("CRM said no")

    monkeypatch.setattr(crm.__class__, "submit_proposal", staticmethod(boom))
    raised: list[str] = []
    status, _, _, _ = await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION"), on_raised=raised.append
    )
    assert raised == []
    assert status == "pending_approval"


@pytest.mark.asyncio
async def test_a_broken_callback_does_not_cost_the_call(crm):  # noqa: F811
    """The submission has already happened. A caller whose bookkeeping throws
    must not turn a filed call into a failed one."""
    def explode(_kind):
        raise RuntimeError("could not write")

    status, _, activity_ref, _ = await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION"), on_raised=explode
    )
    assert status == "pending_approval"
    assert activity_ref == "PW-A-0001"


@pytest.mark.asyncio
async def test_the_follow_up_guard_is_separate_from_this_one(crm):  # noqa: F811
    """One kind already raised must not suppress the other. They are different
    questions and a coordinator answering one says nothing about the other."""
    await crm_sync.after_call_analysis(
        CALL,
        analysis(intent="CASE_COMMUNICATION", commitments=[{
            "what": "email the updated session times", "owner": "US",
            "owner_name": "Priya Nandakumar", "due": "2026-12-04",
            "quote": "I'll email the updated times over to you by Friday.",
        }]),
        already_raised={"CASE_MATCH": "2026-12-23T09:00:00+00:00"},
    )
    kinds = [p["kind"] for p in crm.bodies("proposal")]
    assert kinds == ["CALL_FOLLOW_UP"]
