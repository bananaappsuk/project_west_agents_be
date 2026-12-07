"""Replying to an email more than once: what `POST /emails/{id}/reply` answers.

`test_workflow_reply.py` drives `orch.start(...)` directly, with
`idempotency_key=email_id` written out in the test. That covers the workflow but
skips the two pieces that actually decide what a *resubmission* does --
`submit_for_approval` and `_attempt_key` -- which is why the fault these tests
describe shipped with a green suite.

The fault: `_attempt_key` listed the states a reply could be queued again after
as "the terminal states, minus SUCCEEDED". That is not the complement of "an
attempt is still live", so two states ended up holding the idempotency key with
nothing able to move them -- `SUCCEEDED`, and the non-terminal-but-parked
`EXCEPTION`. Every later reply to that email was answered with the stale run, and
in the `SUCCEEDED` case with no reason at all, because the engine clears
`last_error` on the way into `succeeded`. An email that had been replied to once
could never be replied to again, and the screen said only "this reply cannot be
sent".

So these tests are mostly about what the *route* answers, not what the engine
does. `route_answer` is the two lines of `api.send_reply` that read the run, kept
here rather than going through the ASGI app because the suite has no database and
the route's dependencies (token verification, mailbox scope) are not what is under
test. `test_reply_route_answers` covers that mapping directly.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app import api, orchestration
from app.mailbox_scope import MailboxScope
from platform_orchestration import (
    InMemoryAuditSink,
    InMemoryWorkflowRepository,
    Principal,
    WorkflowRun,
    WorkflowState,
)
from platform_orchestration.repository import utcnow

S = WorkflowState
ALICE = Principal(user_id="alice")


def scope():
    return MailboxScope(
        user_id="alice",
        readable=frozenset({"mbx-1"}),
        sendable=frozenset({"mbx-1"}),
        approvable=frozenset({"mbx-1"}),
        safeguarding=False,
    )


@pytest.fixture
def repo(monkeypatch):
    """One store shared by every orchestrator built during the test.

    `submit_for_approval` builds its own orchestrator per call (the authorization
    port is bound to the caller's scope), so a resubmission only sees the first
    attempt if the repository is shared -- which is what it is in production, and
    what the module seam `workflow_repository()` exists to allow substituting.
    """
    r = InMemoryWorkflowRepository()
    monkeypatch.setattr(orchestration, "workflow_repository", lambda: r)
    monkeypatch.setattr(orchestration, "audit_sink", lambda: InMemoryAuditSink())
    return r


@pytest.fixture
def sent(monkeypatch):
    """Capture outbound sends. Patched at the single chooser both reply paths go
    through, so a test that sees nothing here is one where nothing could have
    gone out by any route."""
    calls: list[dict] = []
    monkeypatch.setattr(
        orchestration.pipeline,
        "_send_fn_for",
        lambda provider: (lambda **kw: calls.append(kw)),
    )
    return calls


def route_answer(run) -> tuple[int, str | None]:
    """What `api.send_reply` answers for this run: (status, detail)."""
    if run.state is not WorkflowState.AWAITING_APPROVAL:
        exc = api._reply_not_queued(run)
        return exc.status_code, exc.detail
    return 202, None


async def submit(body="hello", email_id="email-1"):
    return await orchestration.submit_for_approval(
        email_id=email_id, body=body, principal=ALICE, scope=scope()
    )


async def approve_and_send(run):
    orch = orchestration.build_orchestrator(
        orchestration.MailboxAuthorizationPort(scope())
    )
    run = await orch.submit_approval(run.id, principal=ALICE, approved=True)
    return await orch.run_to_completion(run.id, principal=ALICE)


# ── the behaviour that must not regress ──────────────────────────────────────

@pytest.mark.asyncio
async def test_a_first_submission_reaches_the_gate(patched_sessions, repo, sent, store):
    run = await submit()
    assert run.state is S.AWAITING_APPROVAL
    assert route_answer(run) == (202, None)
    assert sent == []


@pytest.mark.asyncio
async def test_a_double_clicked_send_makes_one_review_item(
    patched_sessions, repo, sent, store
):
    """The property the idempotency key exists for, and the one most at risk from
    rotating it more eagerly: two clicks must not produce two things to approve."""
    first = await submit()
    second = await submit(body="hello again")

    assert second.id == first.id
    assert route_answer(second) == (202, None)
    runs = [r for r in repo._runs.values() if r.definition == orchestration.REPLY_APPROVAL]
    assert len(runs) == 1, [r.state for r in runs]


@pytest.mark.asyncio
async def test_a_rejected_reply_can_be_queued_again(patched_sessions, repo, sent, store):
    run = await submit()
    orch = orchestration.build_orchestrator(
        orchestration.MailboxAuthorizationPort(scope())
    )
    await orch.submit_approval(run.id, principal=ALICE, approved=False)

    again = await submit(body="second attempt")
    assert again.id != run.id
    assert route_answer(again) == (202, None)


# ── the fault ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_replying_after_a_sent_reply_says_why(
    patched_sessions, repo, sent, store, patched_crypto
):
    """The reported symptom. A reply goes out; the Reply button is still on the
    screen (it is rendered unconditionally); the next submission used to be
    answered with the first run and a 422 carrying no reason whatsoever.

    It is still refused -- `prepare_reply` does not permit a second reply while
    the row reads `sent` -- but the refusal now reaches the user as the sentence
    written for it, instead of "this reply cannot be sent".
    """
    first = await submit()
    first = await approve_and_send(first)
    assert first.state is S.SUCCEEDED
    assert len(sent) == 1

    again = await submit(body="a second reply")

    assert again.id != first.id, "the key must rotate off a succeeded run"
    status_code, detail = route_answer(again)
    assert detail == "a reply has already been sent for this email"
    assert status_code == 422
    assert len(sent) == 1, "nothing further may go out"


@pytest.mark.asyncio
async def test_a_reply_is_sendable_again_once_the_row_is_no_longer_sent(
    patched_sessions, repo, sent, store, patched_crypto
):
    """That the key rotates at all, isolated from `prepare_reply`'s own rule.

    With the row back to `draft` -- which is where `_release_from_pending` puts a
    reply whose delivery failed -- a succeeded earlier run must not stand in the
    way of a fresh attempt. This is the case that was permanently unsendable.
    """
    first = await approve_and_send(await submit())
    assert first.state is S.SUCCEEDED

    store.rows[("Email", "email-1")].reply_status = "draft"

    again = await submit(body="a genuinely new reply")
    assert again.id != first.id
    assert again.state is S.AWAITING_APPROVAL
    assert route_answer(again) == (202, None)
    assert len(sent) == 1, "queued, not sent -- the gate still holds"


@pytest.mark.asyncio
async def test_a_reply_parked_in_exception_can_be_queued_again(
    patched_sessions, repo, sent, store
):
    """`EXCEPTION` is not terminal, and no sweep advances it: `recover_stale`
    looks for lapsed leases on `running` runs and `resume_due` for scheduled
    retries. So a run parked there held the key with nothing able to release it.
    """
    run = await submit()
    parked = repo._runs[run.id]
    parked.state = S.EXCEPTION
    parked.last_error = None

    again = await submit(body="after the exception")
    assert again.id != run.id
    assert route_answer(again) == (202, None)


# ── the in-flight cases: a conflict, not a refusal ───────────────────────────

@pytest.mark.asyncio
async def test_a_run_stranded_mid_step_reads_as_in_flight(
    patched_sessions, repo, sent, store
):
    """A worker killed mid-step leaves a `running` run holding a live lease. That
    is a real "come back in a moment" -- `recover_stale` reclaims it on the next
    workflow tick -- and it used to be reported as an unexplained refusal.
    """
    run = await submit()
    stranded = repo._runs[run.id]
    stranded.state = S.RUNNING
    stranded.last_error = None
    stranded.lease_expires_at = utcnow() + timedelta(seconds=300)

    again = await submit()
    assert route_answer(again) == (409, "this reply is already being processed")
    assert sent == []


@pytest.mark.asyncio
async def test_resubmitting_over_a_recorded_approval_sends_nothing(
    patched_sessions, repo, sent, store, patched_crypto
):
    """Queueing a reply must never release one.

    `start` answers a repeat submission with the run that already exists, and
    `run_to_completion` advances whatever it is handed -- including a run sitting
    at a gate it was already approved at, whose handler then runs and sends. The
    text that went out was the previously approved one, not this caller's, since a
    suppressed duplicate does not take the new payload; and the route reported the
    result as a refusal. A reply that had just left the mailbox was reported as one
    that could not be sent.
    """
    run = await submit()
    orch = orchestration.build_orchestrator(
        orchestration.MailboxAuthorizationPort(scope())
    )
    run = await orch.submit_approval(run.id, principal=ALICE, approved=True)
    # Parked at the gated step with the approval on record: a process killed
    # between the decision and the send, or an orchestration error in between.
    parked = repo._runs[run.id]
    parked.state = S.EXCEPTION
    parked.step_index = 1
    parked.last_error = None
    assert sent == []

    again = await orchestration.submit_for_approval(
        email_id="email-1", body="a DIFFERENT body", principal=ALICE, scope=scope()
    )

    assert sent == [], "queueing a reply released an approved one"
    assert again.id != run.id, "a new attempt, not a resumption of the approved run"


# ── the route's own mapping ──────────────────────────────────────────────────

@pytest.mark.parametrize(
    "state,last_error,expected",
    [
        (S.SUCCEEDED, None, (409, "a reply has already been sent for this email")),
        (S.RUNNING, None, (409, "this reply is already being processed")),
        (S.CREATED, None, (409, "this reply is already being processed")),
        (S.APPROVED, None, (409, "this reply is already being processed")),
        (S.RETRY_SCHEDULED, None, (409, "this reply is already being processed")),
        (S.FAILED, "no_mailbox", (422, "no_mailbox")),
        (S.REJECTED, "rejected at step 'send'", (422, "rejected at step 'send'")),
        (S.EXCEPTION, "needs a look", (422, "needs a look")),
    ],
)
def test_reply_route_answers(state, last_error, expected):
    run = WorkflowRun(
        definition=orchestration.REPLY_APPROVAL,
        capability=orchestration.CAPABILITY,
        subject_ref="email-1",
        state=state,
        last_error=last_error,
    )
    exc = api._reply_not_queued(run)
    assert (exc.status_code, exc.detail) == expected


def test_a_refusal_with_no_reason_names_the_run():
    """The fallback must never again be a sentence that says nothing. A missing
    reason is a bug, and the next one should be diagnosable from the response."""
    run = WorkflowRun(
        definition=orchestration.REPLY_APPROVAL,
        capability=orchestration.CAPABILITY,
        subject_ref="email-1",
        state=S.FAILED,
        last_error=None,
    )
    exc = api._reply_not_queued(run)
    assert exc.status_code == 422
    assert run.id in exc.detail
    assert "failed" in exc.detail
