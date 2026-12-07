"""The endpoint the CRM uses to tell us what a coordinator decided.

It is the one route that can change a recording's CRM state without a signed-in
user, so the secret check is the whole security of it. These call the handler
directly with a fake session: the suite has no database, and the behaviour
worth pinning is the authorisation and the status mapping, neither of which
needs one.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api import crm_callback
from app.config import settings
from app.models import Recording

pytestmark = pytest.mark.asyncio

SECRET = "a-test-callback-secret"


class FakeSession:
    """Answers `.scalar()` with one call, and records whether we committed."""

    def __init__(self, recording: Recording | None):
        self._recording = recording
        self.committed = False

    async def scalar(self, _stmt):
        return self._recording

    async def commit(self):
        self.committed = True


def a_recording(**over) -> Recording:
    recording = Recording()
    recording.ext_id = over.get("ext_id", "AIq4w4SPYA__3o1A")
    recording.crm_status = over.get("crm_status", "pending_approval")
    recording.crm_reference = over.get("crm_reference", None)
    return recording


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(settings, "crm_callback_secret", SECRET)


def body(**over) -> dict:
    return {
        "activity_ref": "PW-A-2026-0001",
        "external_ref": "AIq4w4SPYA__3o1A",
        "review_status": "APPLIED",
        "applied_reference": "PW-R-2026-0123",
        **over,
    }


class TestItRefusesAnythingButTheCrm:
    async def test_a_wrong_secret_is_refused(self):
        session = FakeSession(a_recording())
        with pytest.raises(HTTPException) as caught:
            await crm_callback(body(), x_callback_secret="not-it", session=session)
        assert caught.value.status_code == 401
        assert not session.committed

    async def test_no_secret_is_refused(self):
        session = FakeSession(a_recording())
        with pytest.raises(HTTPException) as caught:
            await crm_callback(body(), x_callback_secret="", session=session)
        assert caught.value.status_code == 401
        assert not session.committed

    async def test_an_unconfigured_service_refuses_everyone(self, monkeypatch):
        """Fails closed. An empty configured secret must not mean "any secret
        will do" -- this endpoint can change what a recording's CRM state says,
        so a deployment that has not been wired up has to refuse rather than
        wave callers through, including a caller sending an empty secret."""
        monkeypatch.setattr(settings, "crm_callback_secret", "")
        session = FakeSession(a_recording())
        for attempt in ("", "anything"):
            with pytest.raises(HTTPException) as caught:
                await crm_callback(body(), x_callback_secret=attempt, session=session)
            assert caught.value.status_code == 401
        assert not session.committed


class TestItRecordsTheDecision:
    @pytest.mark.parametrize(
        "review_status,expected",
        [
            ("APPLIED", "sent"),
            ("REJECTED", "rejected"),
            ("APPLY_FAILED", "failed"),
            ("PENDING_REVIEW", "pending_approval"),
        ],
    )
    async def test_each_decision_maps_to_a_status(self, review_status, expected):
        recording = a_recording()
        session = FakeSession(recording)
        await crm_callback(
            body(review_status=review_status), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_status == expected
        assert session.committed

    async def test_approval_records_the_reference_the_crm_created(self):
        recording = a_recording()
        session = FakeSession(recording)
        await crm_callback(body(), x_callback_secret=SECRET, session=session)
        assert recording.crm_reference == "PW-R-2026-0123"

    async def test_a_decision_without_a_reference_keeps_the_one_we_had(self):
        recording = a_recording(crm_reference="PW-A-2026-0001")
        session = FakeSession(recording)
        await crm_callback(
            body(applied_reference=None), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_reference == "PW-A-2026-0001"

    async def test_an_unknown_status_changes_nothing(self):
        """Never guess -- in either direction.

        This used to set `pending_approval` for any status it did not
        recognise, reasoning that the safe reading of an unfamiliar ack is
        that no decision has been taken. Half of that still holds: an unknown
        status must never be read as success. But applying it to a recording
        the CRM has already told us was APPLIED is equally a guess, and it
        retracts something we were told plainly.

        It also stopped being theoretical once the CRM gained a retry sweep.
        Re-delivery means duplicate and late callbacks are now expected
        traffic, and under the old rule one malformed retry could show a real
        referral as still awaiting review.
        """
        recording = a_recording(crm_status="sent")
        session = FakeSession(recording)
        await crm_callback(
            body(review_status="SOMETHING_NEW"), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_status == "sent"
        assert not session.committed

    async def test_an_unknown_status_does_not_invent_success(self):
        """The half of the old rule that was right."""
        recording = a_recording(crm_status="pending_approval")
        session = FakeSession(recording)
        await crm_callback(
            body(review_status="SOMETHING_NEW"), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_status == "pending_approval"

    async def test_nothing_proposed_is_acknowledged_without_a_change(self):
        """NOT_REQUIRED is a contact that asked for nothing -- a wrong number.
        No decision is pending on it, so it is not awaiting approval either."""
        recording = a_recording(crm_status="not_submitted")
        session = FakeSession(recording)
        response = await crm_callback(
            body(review_status="NOT_REQUIRED"), x_callback_secret=SECRET, session=session
        )
        assert response.status_code == 204
        assert recording.crm_status == "not_submitted"
        assert not session.committed


class TestDuplicateAndLateDelivery:
    """The CRM retries undelivered callbacks, so the same decision can arrive
    more than once and an older one can arrive after a newer one."""

    @pytest.mark.parametrize(
        "review_status,expected",
        [("APPLIED", "sent"), ("REJECTED", "rejected"), ("APPLY_FAILED", "failed")],
    )
    async def test_the_same_decision_twice_is_idempotent(self, review_status, expected):
        recording = a_recording()
        for _ in range(2):
            session = FakeSession(recording)
            await crm_callback(
                body(review_status=review_status),
                x_callback_secret=SECRET,
                session=session,
            )
        assert recording.crm_status == expected

    async def test_a_repeated_approval_keeps_the_first_reference(self):
        recording = a_recording()
        session = FakeSession(recording)
        await crm_callback(body(), x_callback_secret=SECRET, session=session)
        session = FakeSession(recording)
        await crm_callback(
            body(applied_reference=None), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_reference == "PW-R-2026-0123"

    @pytest.mark.parametrize("decided", ["sent", "rejected", "failed"])
    @pytest.mark.parametrize("late", ["PENDING_REVIEW", "APPROVED"])
    async def test_a_late_still_waiting_callback_never_reverts_a_decision(
        self, decided, late
    ):
        """A retry of an older callback must not walk a finished submission
        backwards. This is the case the retry sweep makes likely."""
        recording = a_recording(crm_status=decided)
        session = FakeSession(recording)
        response = await crm_callback(
            body(review_status=late), x_callback_secret=SECRET, session=session
        )
        assert response.status_code == 204
        assert recording.crm_status == decided
        assert not session.committed

    async def test_still_waiting_does_apply_to_an_undecided_call(self):
        """The guard above is about not reverting, not about ignoring."""
        recording = a_recording(crm_status="not_submitted")
        session = FakeSession(recording)
        await crm_callback(
            body(review_status="APPROVED"), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_status == "pending_approval"


class TestTheSecretComparison:
    async def test_a_non_ascii_secret_is_refused_not_a_crash(self):
        """`hmac.compare_digest` raises TypeError on a str holding any
        non-ASCII character. Comparing the header directly turned a malformed
        request into a 500, which reads as "the endpoint is broken" rather
        than "you are not authorised"."""
        session = FakeSession(a_recording())
        with pytest.raises(HTTPException) as caught:
            await crm_callback(
                body(), x_callback_secret="nope-éè", session=session
            )
        assert caught.value.status_code == 401
        assert not session.committed

    async def test_a_secret_of_a_different_length_is_refused(self):
        session = FakeSession(a_recording())
        with pytest.raises(HTTPException) as caught:
            await crm_callback(body(), x_callback_secret=SECRET[:-1], session=session)
        assert caught.value.status_code == 401

    async def test_the_right_secret_is_accepted(self):
        recording = a_recording()
        session = FakeSession(recording)
        await crm_callback(body(), x_callback_secret=SECRET, session=session)
        assert session.committed


class TestItCoversEveryStatusTheCrmCanSend:
    """The map has to be exhaustive over the CRM's own enum.

    Written as a literal because the CRM is a separate service and this
    package cannot import `app.core.enums.IntakeReviewStatus` from it. If the
    CRM adds a status, this fails and somebody decides what it means here
    instead of the endpoint quietly doing nothing with it.

    Source of truth: pw-crm-be `app/core/enums.py`, class IntakeReviewStatus.
    """

    CRM_REVIEW_STATUSES = frozenset(
        {
            "NOT_REQUIRED",
            "PENDING_REVIEW",
            "APPROVED",
            "APPLIED",
            "REJECTED",
            "APPLY_FAILED",
        }
    )

    async def test_every_crm_status_is_mapped(self):
        from app.api import CRM_STATUS_MAP

        missing = self.CRM_REVIEW_STATUSES - set(CRM_STATUS_MAP)
        assert not missing, f"the CRM can send these and we would ignore them: {missing}"

    async def test_nothing_is_mapped_that_the_crm_cannot_send(self):
        from app.api import CRM_STATUS_MAP

        extra = set(CRM_STATUS_MAP) - self.CRM_REVIEW_STATUSES
        assert not extra, f"mapped but not a CRM status: {extra}"

    async def test_only_applied_is_treated_as_success(self):
        """The one mapping that must never widen by accident."""
        from app.api import CRM_STATUS_MAP

        assert [k for k, v in CRM_STATUS_MAP.items() if v == "sent"] == ["APPLIED"]


class TestItCreatesNothing:
    """The endpoint may change one recording's CRM state and nothing else: it
    creates no recording, and it starts no workflow run."""

    async def test_an_unknown_reference_adds_nothing(self):
        session = FakeSession(None)
        await crm_callback(body(), x_callback_secret=SECRET, session=session)
        assert not session.committed
        assert not hasattr(session, "added")

    async def test_the_handler_never_starts_a_workflow(self, monkeypatch):
        """A callback is an inbound fact, not a reason to run a workflow. If
        this ever started one, a CRM rejection would re-analyse the call."""
        from app import orchestration

        def explode(*_a, **_k):
            raise AssertionError("the callback must not start a workflow")

        monkeypatch.setattr(orchestration, "start_intake", explode)
        monkeypatch.setattr(orchestration, "start_retry", explode)
        recording = a_recording()
        session = FakeSession(recording)
        await crm_callback(body(), x_callback_secret=SECRET, session=session)
        assert recording.crm_status == "sent"


class TestItIsQuietAboutWhatIsNotOurs:
    async def test_a_call_we_do_not_have_is_not_an_error(self):
        """The CRM holds submissions from both agents and only one of them
        owns any given external_ref, so the other must not fail the callback
        and have the CRM retry it for ever."""
        session = FakeSession(None)
        response = await crm_callback(body(), x_callback_secret=SECRET, session=session)
        assert response.status_code == 204
        assert not session.committed

    async def test_a_callback_naming_nothing_is_rejected(self):
        session = FakeSession(a_recording())
        with pytest.raises(HTTPException) as caught:
            await crm_callback(
                body(external_ref=""), x_callback_secret=SECRET, session=session
            )
        assert caught.value.status_code == 400
        assert not session.committed


CASE_ID = "587be4f6-4f16-4109-ac89-9b867d8364e6"


class TestTheConfirmedCase:
    """What the screen links to once a coordinator has filed the call.

    A *confirmation* is the one claim worth clicking through on: following a
    suggestion would send a reader to a family's record on the strength of
    arithmetic nobody has checked. So the id is stored only on an approval,
    and only when the CRM sent one.
    """

    async def test_an_approval_records_the_case_and_its_id(self):
        recording = a_recording()
        recording.crm_case = None
        session = FakeSession(recording)
        await crm_callback(
            body(case_ref="PW-2026-0075", case_id=CASE_ID),
            x_callback_secret=SECRET,
            session=session,
        )
        assert recording.crm_case["status"] == "confirmed"
        assert recording.crm_case["case_ref"] == "PW-2026-0075"
        assert recording.crm_case["case_id"] == CASE_ID

    async def test_a_crm_that_sends_no_id_leaves_the_key_out(self):
        """Not stored as None. The screen offers a link when the key is there,
        so a null would be a link to nowhere."""
        recording = a_recording()
        recording.crm_case = None
        session = FakeSession(recording)
        await crm_callback(
            body(case_ref="PW-2026-0075"), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_case["case_ref"] == "PW-2026-0075"
        assert "case_id" not in recording.crm_case

    async def test_an_explicit_null_id_is_treated_as_absent(self):
        """Which is what a referral sends: approved, but no case to point at."""
        recording = a_recording()
        recording.crm_case = None
        session = FakeSession(recording)
        await crm_callback(
            body(case_ref="PW-2026-0075", case_id=None),
            x_callback_secret=SECRET,
            session=session,
        )
        assert "case_id" not in recording.crm_case

    async def test_an_approval_with_no_case_leaves_a_suggestion_alone(self):
        """A referral is approved and carries no case reference. The call may
        still have had a suggestion against it, and discarding it here would
        lose something nobody asked to lose."""
        recording = a_recording()
        suggestion = {"status": "suggested", "case_ref": "PW-2026-0075"}
        recording.crm_case = suggestion
        session = FakeSession(recording)
        await crm_callback(
            body(case_ref=None, case_id=None), x_callback_secret=SECRET, session=session
        )
        assert recording.crm_case == suggestion

    async def test_a_confirmation_replaces_a_suggestion(self):
        """The whole point: from here the screen says a coordinator decided
        this, not that the CRM guessed it -- so no confidence or band survives
        into the confirmed value."""
        recording = a_recording()
        recording.crm_case = {
            "status": "suggested",
            "case_ref": "PW-2026-0075",
            "confidence": 90,
            "band": "likely",
        }
        session = FakeSession(recording)
        await crm_callback(
            body(case_ref="PW-2026-0075", case_id=CASE_ID),
            x_callback_secret=SECRET,
            session=session,
        )
        assert recording.crm_case["status"] == "confirmed"
        assert "confidence" not in recording.crm_case
        assert "band" not in recording.crm_case

    async def test_a_rejection_records_no_case_at_all(self):
        recording = a_recording()
        recording.crm_case = None
        session = FakeSession(recording)
        await crm_callback(
            body(review_status="REJECTED", case_ref="PW-2026-0075", case_id=CASE_ID),
            x_callback_secret=SECRET,
            session=session,
        )
        assert recording.crm_case is None
