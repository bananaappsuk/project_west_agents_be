"""Which communications need a coordinator to look at their case.

The requirement is Ticket 0.1's Case Matching section: ambiguous matches require
verification, and no communication is silently lost. Storing the CRM's opinion
satisfied neither on its own. A suggestion was visible only to somebody who
opened that one call's page, so a call filed against the wrong family, or
against none at all, was retained and unfindable -- which is lost in every sense
that matters to the family it concerns.

`app.case_review` is the one rule behind both the alert queue and the list, so a
count in one cannot disagree with the rows in the other. It deliberately imports
nothing: the API reads it, and the API is not allowed to reach the submission
decider.

Every reference below is invented.

    .venv/Scripts/python.exe -m pytest tests/test_case_review.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import case_review, crm_sync
from app.case_review import (
    CASE_BOUND_INTENTS,
    CLOSE_CALL_POINTS,
    REVIEW_UNMATCHED,
    REVIEW_UNVERIFIED,
    case_review_reason,
    is_suggestion,
    match_is_ambiguous,
)
from app.models import Recording
from app.schemas import _crm_case, serialize_recording

APP = Path(__file__).resolve().parent.parent / "app"

#: The set `crm_sync` submits against an existing case, reached from the test
#: rather than from `case_review` itself -- see TestTheIntentSetMatchesTheSubmissionRule.
SUBMISSION_INTENTS = frozenset(crm_sync._CHANGE_REQUEST_INTENTS | {"CASE_COMMUNICATION"})

#: Any submission state that means the CRM was actually asked, so a reason of
#: "unmatched" is a statement about its answer rather than about a submission
#: that never happened. See TestTheCrmHasToHaveBeenAsked.
SUBMITTED = "pending_approval"

#: The guard that keeps a restricted item out of the case queue.
RESTRICTED_GUARD = 'if row.route == "safeguarding_restricted":'


def _suggested(**extra) -> dict:
    """A suggestion the CRM might have sent, strong and unambiguous by default,
    so each test below changes only the one thing it is about."""
    return {"status": "suggested", "case_ref": "PW-2026-0001", "band": "likely",
            "confidence": 94, **extra}


class TestWhenACoordinatorIsNeeded:
    """`None` is three different satisfactory outcomes, not an error state: a
    coordinator has already decided, the CRM matched one case clearly enough to
    stand, or there was never a case to match."""

    def test_a_confirmed_case_needs_nobody(self):
        assert case_review_reason({"status": "confirmed", "case_ref": "PW-2026-0001"}, "NONE") is None

    def test_a_confirmation_settles_it_even_for_a_case_bound_intent(self):
        """The decision has been made. Asking for it again would send a
        coordinator back to work somebody has already done."""
        decided = {"status": "confirmed", "case_ref": "PW-2026-0001"}
        for intent in sorted(CASE_BOUND_INTENTS):
            assert case_review_reason(decided, intent) is None

    def test_a_strong_uncontested_match_stands(self):
        assert case_review_reason(_suggested(), "CASE_COMMUNICATION") is None

    @pytest.mark.parametrize("band", ["possible", "unlikely", "", None, "probably?", "LIKELY-ISH"])
    def test_anything_short_of_the_settled_band_needs_verifying(self, band):
        """"Possible" is the CRM saying it is unsure. Passing that on as a filed
        case is the silent mislinking the acceptance criterion forbids."""
        assert case_review_reason(_suggested(band=band), "NONE") == REVIEW_UNVERIFIED

    def test_the_settled_band_is_read_case_insensitively(self):
        assert case_review_reason(_suggested(band="Likely"), "NONE") is None

    def test_a_close_runner_up_makes_it_a_decision_not_a_result(self):
        """The worked example from `crm_sync.suggested_case`: 87 against 81. A
        coordinator shown only the 87 is being handed a choice as a conclusion."""
        case = _suggested(confidence=87, alternatives=[{"case_ref": "PW-2026-0002", "confidence": 81}])
        assert case_review_reason(case, "NONE") == REVIEW_UNVERIFIED

    def test_a_runner_up_far_enough_behind_leaves_a_clear_winner(self):
        case = _suggested(confidence=95, alternatives=[{"case_ref": "PW-2026-0002", "confidence": 40}])
        assert case_review_reason(case, "NONE") is None

    def test_the_boundary_itself_counts_as_close(self):
        """At exactly the threshold, the answer is a person. A rule about when
        something is too close to call should not be the thing that is too close
        to call."""
        case = _suggested(confidence=90, alternatives=[{"case_ref": "PW-2026-0002",
                                                       "confidence": 90 - CLOSE_CALL_POINTS}])
        assert case_review_reason(case, "NONE") == REVIEW_UNVERIFIED

    def test_the_second_runner_up_is_looked_at_too(self):
        """A clear gap to the runner-up says nothing about the one after it,
        and the CRM does not promise its list is sorted."""
        case = _suggested(confidence=95, alternatives=[
            {"case_ref": "PW-2026-0002", "confidence": 40},
            {"case_ref": "PW-2026-0003", "confidence": 93},
        ])
        assert case_review_reason(case, "NONE") == REVIEW_UNVERIFIED

    def test_a_runner_up_scored_zero_still_leaves_a_clear_winner(self):
        """The mirror of the test below, and the reason zero is not simply
        unreadable everywhere: zero against the top candidate is the CRM putting
        no number behind it, but zero against a runner-up is a real score, and
        it argues for the winner rather than against it."""
        case = _suggested(confidence=95, alternatives=[{"case_ref": "PW-2026-0002", "confidence": 0}])
        assert case_review_reason(case, "NONE") is None

    @pytest.mark.parametrize("confidence", [None, "", "high", True, 0, -5, 150, float("nan"), float("inf")])
    def test_a_confidence_it_cannot_read_needs_verifying(self, confidence):
        """Not treated as strong. Where the evidence does not establish a clear
        winner the answer is a person, not an assumption -- including when the
        reason it does not is that the number is missing or nonsense."""
        case = _suggested()
        case["confidence"] = confidence
        assert case_review_reason(case, "NONE") == REVIEW_UNVERIFIED

    def test_a_confidence_sent_as_a_fraction_is_read_as_a_percentage(self):
        """Both agent UIs already read a value in (0, 1] that way, and a reader
        and the queue disagreeing about what 0.94 means is worse than either
        convention."""
        assert case_review_reason(_suggested(confidence=0.94), "NONE") is None

    @pytest.mark.parametrize("alternatives", ["not a list", ["not a dict"], [None], [42]])
    def test_a_runner_up_it_cannot_read_needs_verifying(self, alternatives):
        """It may well be the close one. A list of candidates that cannot be
        compared is not evidence of a clear winner."""
        case = _suggested()
        case["alternatives"] = alternatives
        assert case_review_reason(case, "NONE") == REVIEW_UNVERIFIED

    @pytest.mark.parametrize("intent", sorted(CASE_BOUND_INTENTS))
    def test_nothing_matched_for_something_about_an_existing_case(self, intent):
        assert case_review_reason(None, intent, SUBMITTED) == REVIEW_UNMATCHED

    @pytest.mark.parametrize("intent", ["REFERRAL", "NONE", "", None, "SOMETHING_NEW"])
    def test_nothing_matched_is_the_normal_outcome_for_everything_else(self, intent):
        """A referral has no case yet by definition and a general enquiry may
        never have one. Alerting on these would bury the real gaps under routine
        traffic, which loses them as surely as not recording them."""
        assert case_review_reason(None, intent, SUBMITTED) is None

    def test_the_intent_is_read_case_insensitively(self):
        assert case_review_reason(None, "case_communication", SUBMITTED) == REVIEW_UNMATCHED

    def test_a_suggestion_naming_no_case_is_an_absent_opinion(self):
        """It names no case, so there is nothing to verify -- it falls through to
        the unmatched rule rather than demanding verification of a blank."""
        blank = {"status": "suggested", "case_ref": "   "}
        assert case_review_reason(blank, "CANCEL", SUBMITTED) == REVIEW_UNMATCHED
        assert case_review_reason(blank, "REFERRAL", SUBMITTED) is None

    @pytest.mark.parametrize(
        "raw", ["nonsense", 42, [], [{"case_ref": "PW-2026-0001"}], True,
                {"case_ref": "PW-2026-0001"}, {"status": "guessed", "case_ref": "PW-2026-0001"}],
    )
    def test_an_unreadable_column_never_raises(self, raw):
        """A malformed value costs the queue one entry, not the whole request.
        Anything without a status this module recognises is nothing at all."""
        assert case_review_reason(raw, "NONE", SUBMITTED) is None
        assert case_review_reason(raw, "CASE_COMMUNICATION", SUBMITTED) == REVIEW_UNMATCHED


class TestTheSameSuggestionBothSides:
    """What the queue calls a suggestion is what the screen will show.

    An alert about a suggestion the panel refuses to render would send a
    coordinator to a screen with nothing on it -- which is worse than no alert,
    because it teaches them the queue lies.
    """

    @pytest.mark.parametrize(
        "raw",
        [
            {"status": "suggested", "case_ref": "PW-2026-0001"},
            {"status": "suggested", "case_ref": "   "},
            {"status": "suggested"},
            {"status": "confirmed", "case_ref": "PW-2026-0001"},
            {"case_ref": "PW-2026-0001"},
            {"status": "guessed", "case_ref": "PW-2026-0001"},
            None,
            "nonsense",
            42,
            [],
        ],
    )
    def test_the_two_agree_on_what_counts(self, raw):
        served = _crm_case(SimpleNamespace(crm_case=raw))
        assert is_suggestion(raw) == (served.get("status") == "suggested")


class TestTheIntentSetMatchesTheSubmissionRule:
    """This module restates a set `crm_sync` also holds, rather than importing
    it: importing the submission decider from a module the API reads would undo
    the separation `test_single_crm_path` exists to keep. The duplication is
    only safe while something fails when the two drift."""

    def test_it_is_the_set_that_gets_submitted_against_a_case(self):
        assert CASE_BOUND_INTENTS == SUBMISSION_INTENTS


class TestNothingHereReachesTheSubmissionPath:
    def test_the_rule_module_imports_nothing_from_the_app(self):
        """The whole reason it exists. An import of `crm_sync` here would put
        the submission decider back within reach of the serializer and the alert
        queue, by one more hop."""
        tree = ast.parse((APP / "case_review.py").read_text(encoding="utf-8"))
        relative = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level and node.module != "__future__"
        ]
        assert not relative, f"case_review must not import from the app: {[n.module for n in relative]}"
        assert not [n for n in ast.walk(tree) if isinstance(n, ast.Import)]


class TestTheQueueIsBuiltFromTheSameRule:
    """Source inspection, because this service's suite has no database to drive
    the endpoint with. It proves the call sites exist and are in the right
    order, which is the part that would be silently wrong."""

    def test_both_the_queue_and_the_serializer_ask_this_module(self):
        for name in ("api.py", "schemas.py"):
            source = (APP / name).read_text(encoding="utf-8")
            assert "case_review.case_review_reason(" in source, (
                f"{name} must get the reason from the one rule module"
            )

    def test_the_dashboard_count_comes_from_the_same_rule(self):
        """A dashboard that counted the queue its own way is how a figure comes
        to disagree with the list it claims to summarise."""
        source = (APP / "api.py").read_text(encoding="utf-8")
        stats = source[source.index('@router.get("/stats")'):]
        assert "case_review.case_review_reason(" in stats

    def test_the_dashboard_says_how_many_calls_the_crm_answered_about(self):
        """Without it, a clear queue and an integration that was never switched
        on are the same two zeros. The acceptance criteria single this out:
        unavailable data must not be presented as a confirmed result."""
        source = (APP / "api.py").read_text(encoding="utf-8")
        stats = source[source.index('@router.get("/stats")'):]
        assert '"assessed"' in stats
        assert "NEVER_SUBMITTED" in stats

    def test_a_restricted_item_is_skipped_before_its_case_is_mentioned(self):
        """It already raises the restricted alert, so a coordinator is being sent
        to it either way. A second entry naming the family it may belong to would
        disclose by the back door what the clearance check exists to hold back.

        Order matters, not merely presence: a guard after the message is built is
        not a guard.
        """
        source = (APP / "api.py").read_text(encoding="utf-8")
        start = source.index("review_rows = ")
        guard = source.index(RESTRICTED_GUARD, start)
        reason = source.index("case_review.case_review_reason(", start)
        assert guard < reason, "the restricted check must come before the case is read"


class TestTheListIsToldEveryTime:
    """`caseReview` is always present, null included.

    An absent key cannot be told from a null one by a reader that has both an
    older call and a reviewed one in the same list -- and "nothing wanted" and
    "this predates the field" are not the same answer to give a coordinator who
    is deciding whether the queue is empty or broken.
    """

    def test_a_clean_call_still_carries_the_key(self):
        body = serialize_recording(Recording(intent="REFERRAL", crm_status=SUBMITTED))
        assert "caseReview" in body
        assert body["caseReview"] is None

    def test_an_unmatched_call_says_so(self):
        body = serialize_recording(Recording(intent="CASE_COMMUNICATION", crm_status=SUBMITTED))
        assert body["caseReview"] == REVIEW_UNMATCHED

    def test_an_ambiguous_match_says_so(self):
        body = serialize_recording(Recording(intent="CASE_COMMUNICATION", crm_status=SUBMITTED,
                             crm_case=_suggested(band="possible")))
        assert body["caseReview"] == REVIEW_UNVERIFIED

    def test_a_confirmed_case_wants_nothing(self):
        body = serialize_recording(Recording(
            intent="CASE_COMMUNICATION", crm_status=SUBMITTED,
            crm_case={"status": "confirmed", "case_ref": "PW-2026-0001"},
        ))
        assert body["caseReview"] is None


class TestTheCrmHasToHaveBeenAsked:
    """"No case matched" is a statement about the CRM's answer, so there has to
    be one. Reporting it for a submission that never happened would turn the
    integration being switched off into a backlog of unmatched communications --
    which is exactly the "unavailable data presented as a confirmed result" the
    acceptance criteria forbid.
    """

    @pytest.mark.parametrize("crm_status", ["none", "skipped", "", "NONE", " none "])
    def test_nothing_is_claimed_about_a_submission_that_never_happened(self, crm_status):
        assert case_review_reason(None, "CASE_COMMUNICATION", crm_status) is None

    def test_the_default_is_the_cautious_one(self):
        """A caller that has not got the submission state cannot accidentally be
        told something was unmatched."""
        assert case_review_reason(None, "CASE_COMMUNICATION") is None

    @pytest.mark.parametrize(
        "crm_status", ["pending_approval", "sent", "rejected", "failed"]
    )
    def test_anything_the_crm_answered_can_be_unmatched(self, crm_status):
        assert case_review_reason(None, "CASE_COMMUNICATION", crm_status) == REVIEW_UNMATCHED

    @pytest.mark.parametrize("crm_status", ["none", "skipped", ""])
    def test_a_stored_suggestion_outranks_the_submission_column(self, crm_status):
        """The opinion is evidence the CRM was asked, whatever the column says --
        a callback that has not landed, or a row written before one existed. A
        match nobody has verified is the single thing most in need of a person,
        so it is not hidden on the strength of a status field."""
        assert case_review_reason(
            _suggested(band="possible"), "NONE", crm_status
        ) == REVIEW_UNVERIFIED

    def test_a_confirmation_still_settles_it(self):
        assert case_review_reason(
            {"status": "confirmed", "case_ref": "PW-2026-0001"}, "CASE_COMMUNICATION", "none"
        ) is None
