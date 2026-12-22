"""An uncertain case match becomes a question a coordinator answers.

The other half of the case management pack's "understand" capability. An email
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

import inspect

import pytest

from app import case_review, crm_sync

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


def test_a_close_email_is_asked_about():
    """87 against 81 is the worked example the CRM's own comment uses. Both are
    in the settled band; neither is a winner."""
    proposal = built(candidate(), candidate(case_ref="PW-2026-0081", family_name="Okafor-Smith", confidence=81))
    assert proposal is not None
    assert proposal["options"]["reason"] == case_review.REVIEW_UNVERIFIED


def test_nothing_at_all_on_a_case_bound_email_is_asked_about():
    """An email about an existing case that matched nothing is a gap, not a
    normal outcome -- either the case is there and nothing in the email reached
    it, or it is not there and this needs a referral."""
    proposal = built(intent="CASE_COMMUNICATION", crm_status="pending_approval")
    assert proposal is not None
    assert proposal["options"]["reason"] == case_review.REVIEW_UNMATCHED
    assert proposal["options"]["candidates"] == []


@pytest.mark.parametrize("intent", ["REFERRAL", "GENERAL_ENQUIRY", "NONE"])
def test_a_email_with_no_case_to_match_asks_nothing(intent):
    """A referral has no case yet by definition and an enquiry may never have
    one. Listing these as unmatched would bury the real gaps under routine
    traffic."""
    assert built(intent=intent) is None


def test_a_email_the_crm_never_saw_asks_nothing():
    """Not submitted is not unmatched. A deployment with the integration off
    would otherwise report its own configuration as a backlog."""
    assert built(intent="CASE_COMMUNICATION", crm_status="none") is None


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


def test_an_unmatched_email_says_so_rather_than_naming_a_guess():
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


# ── wiring, which is where a builder quietly does nothing ───────────────────
def test_the_builder_is_called_from_the_submission_path():
    """A builder nothing calls is the quietest way for this feature to be
    present and have no effect at all."""
    source = inspect.getsource(crm_sync.after_email_analysis)
    assert "case_match_proposal(" in source
    assert "_propose_case_match(" in source


def test_it_is_raised_after_the_activity_log():
    """It is anchored to the activity reference, so it cannot be raised before
    the activity log has returned one."""
    source = inspect.getsource(crm_sync.after_email_analysis)
    assert source.index("_log_activity(") < source.index("_propose_case_match(")


def test_the_question_is_guarded_against_being_asked_twice():
    """The guard that matters most. An unresolved match stays unresolved, so
    without this every re-run of the backlog adds another copy of a question
    nobody has answered yet."""
    source = inspect.getsource(crm_sync.after_email_analysis)
    assert "proposal_log.already_raised(already_raised, CASE_MATCH_KIND)" in source


def test_the_two_guards_are_separate():
    """One kind already raised must not suppress the other. They are different
    questions, and a coordinator answering one says nothing about the other."""
    source = inspect.getsource(crm_sync.after_email_analysis)
    assert "proposal_log.already_raised(already_raised, FOLLOW_UP_KIND)" in source
    assert "proposal_log.already_raised(already_raised, CASE_MATCH_KIND)" in source


def test_only_a_proposal_that_landed_is_recorded_as_raised():
    """So a refused one is tried again rather than marked done and lost. A row
    remembering a proposal the CRM never received would silence the question
    permanently."""
    source = inspect.getsource(crm_sync._propose_case_match)
    assert "return False" in source
    assert "return True" in source
