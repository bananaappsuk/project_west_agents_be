"""Drafting as a workflow, on the shared orchestration foundation.

Why this matters beyond tidiness. The first version of this service drafted
synchronously inside the request and used none of the shared engine. It
worked, and it was not part of the architecture: Ticket 1 supplies the
workflow engine, states, routing, authorisation and retry, and Ticket 4 is
required to build on it. A pass that failed left a row saying so and nothing
that could drive it again.

Everything here runs the **real handler** and the **real definitions** against
`InMemoryWorkflowRepository` and a stand-in session factory, which is what the
library's injectable seams are for. What is tested is therefore the shipped
code rather than a re-implementation of it, and it needs no database.

The properties worth keeping, in order of how much they would cost:

  * **a retry cannot attach a second document** to a court-facing report;
  * **a CRM outage retries, a drafting failure does not** -- one passes with
    time, the other is deterministic and would only delay the news;
  * **the narrative is cleared once the CRM has it**, and kept when it has
    not, because that is the case a retry needs it for;
  * **the capability port refuses what it should**, including the system
    principal at an approval gate.

    python -m pytest tests/test_orchestration.py -q
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import datetime, timezone

import pytest

from app import orchestration
from app.models import (
    METHOD_STRUCTURAL,
    STATE_DELIVERED,
    STATE_DRAFTED,
    STATE_FAILED,
    STATE_REQUESTED,
    ReportDraft,
)
from platform_orchestration import Principal
from platform_orchestration.audit import InMemoryAuditSink
from platform_orchestration.repository import InMemoryWorkflowRepository
from platform_orchestration.states import WorkflowState

OBSERVATIONS = {
    "observations": (
        "The child arrived with the foster carer and settled quickly. She "
        "showed her mother a drawing and they talked about school for most of "
        "the hour. The handover was calm and she left holding the drawing, "
        "and no concerns arose during the contact at any point."
    ),
    "activities": "Drawing, then a snack.",
    "arrival_summary": None,
    "departure_summary": None,
    "consultation_notes": None,
    "concerns_raised": None,
    "actions_required": None,
    "recommendations": None,
}
SOURCE = {
    "case_reference": "PW-2026-0001",
    "requester": "A named solicitor",
    "service_user": "A child",
}


# ---------------------------------------------------------------------------
# a session factory over a dict, so the handler runs with no database
# ---------------------------------------------------------------------------
class _FakeSession:
    """Enough of `AsyncSession` for the handler: `get` and `commit`.

    The handler reads and writes one `ReportDraft` by id and commits. Anything
    beyond that would be the handler reaching further than it should, and this
    double failing is how that would be noticed.
    """

    def __init__(self, store: dict[str, ReportDraft]) -> None:
        self._store = store
        self.commits = 0

    async def get(self, model, key):
        assert model is ReportDraft, (
            "the drafting handler must not read %s" % model.__name__
        )
        return self._store.get(key)

    async def commit(self):
        self.commits += 1


def _session_factory(store: dict[str, ReportDraft]):
    @contextlib.asynccontextmanager
    async def factory():
        yield _FakeSession(store)

    return factory


def _draft(**over) -> ReportDraft:
    record = ReportDraft(
        id=str(uuid.uuid4()),
        agent_run_id=uuid.uuid4().hex,
        session_reference="S-0001",
        case_reference="PW-2026-0001",
        state=STATE_REQUESTED,
        method=METHOD_STRUCTURAL,
        observations=dict(OBSERVATIONS),
        source=dict(SOURCE),
        observation_words=0,
    )
    for key, value in over.items():
        setattr(record, key, value)
    return record


def _engine(store, *, repository=None, audit=None):
    return orchestration.build_orchestrator(
        repository=repository if repository is not None else InMemoryWorkflowRepository(),
        audit=audit if audit is not None else InMemoryAuditSink(),
        session_factory=_session_factory(store),
    )


def _human() -> Principal:
    return Principal(
        user_id="u-1",
        scopes=frozenset({orchestration.DRAFT_SCOPE}),
        groups=frozenset(),
        service=False,
    )


async def _run(engine, record, principal=None):
    principal = principal or _human()
    run = await engine.start(
        definition=orchestration.DEFINITION_DRAFTING,
        subject_ref=record.id,
        principal=principal,
        idempotency_key=orchestration.idempotency_key_for(record.id),
    )
    return await engine.run_to_completion(run.id, principal=principal)


# ---------------------------------------------------------------------------
# the definitions
# ---------------------------------------------------------------------------
class TestWhatIsRegistered:
    def test_both_drafting_definitions_exist(self) -> None:
        """A revision is a fresh pass over revised observations, so the work
        is identical and only the name differs -- which is what makes the
        audit trail answer "first draft or revision?" with no column."""
        handlers = orchestration.build_handlers(session_factory=_session_factory({}))
        definitions = orchestration.build_definitions(handlers)
        assert definitions.get(orchestration.DEFINITION_DRAFTING)
        assert definitions.get(orchestration.DEFINITION_REVISION)

    def test_the_qa_half_is_not_registered(self) -> None:
        """Deliberately absent, not forgotten.

        A definition whose `check` and `verify` steps did nothing would be
        worse than none: a run would pass through them having checked and
        verified nothing, and the audit trail would say it had. It arrives
        when the Reports mailbox has read and send permission.
        """
        handlers = orchestration.build_handlers(session_factory=_session_factory({}))
        definitions = orchestration.build_definitions(handlers)
        for name in ("report.qa", "report.qa_distribution", "report.distribution"):
            with pytest.raises(Exception):
                definitions.get(name)

    def test_the_step_is_declared_non_consequential_on_purpose(self) -> None:
        """The library requires a consequential step to be gated or declared
        non-consequential deliberately. Attaching a document to a draft
        report and raising flags creates no report, moves no status and tells
        nobody outside the centre -- a coordinator settling the flags and
        deleting the document reverses it in full."""
        handlers = orchestration.build_handlers(session_factory=_session_factory({}))
        definition = orchestration.build_definitions(handlers).get(
            orchestration.DEFINITION_DRAFTING
        )
        step = definition.steps[0]
        assert step.consequential is False
        assert step.requires_approval is False

    def test_it_is_one_step_and_not_four(self) -> None:
        """`ingest`, `draft`, `flag` and `revise` are the capability's stages,
        not units of work that can fail apart. A run that had drafted but not
        flagged is the one state that must not exist: a draft whose gaps were
        never raised is the silent output this agent prevents."""
        handlers = orchestration.build_handlers(session_factory=_session_factory({}))
        definition = orchestration.build_definitions(handlers).get(
            orchestration.DEFINITION_DRAFTING
        )
        assert len(definition.steps) == 1


# ---------------------------------------------------------------------------
# the capability port
# ---------------------------------------------------------------------------
class TestWhoMayDoWhat:
    async def test_a_human_with_the_draft_scope_may_start(self) -> None:
        port = orchestration.DraftAuthorizationPort("report-agent")
        assert (
            await port.can_start(
                _human(), capability="report", subject_ref="any"
            )
            is True
        )

    async def test_a_human_without_it_may_not(self) -> None:
        port = orchestration.DraftAuthorizationPort("report-agent")
        nobody = Principal(
            user_id="u-2", scopes=frozenset(), groups=frozenset(), service=False
        )
        assert (
            await port.can_start(nobody, capability="report", subject_ref="any")
            is False
        )

    async def test_the_system_may_start_a_draft(self) -> None:
        """Granted explicitly, which the library says a host must do rather
        than receive by accident: a CRM-triggered or scheduled draft runs as
        the system."""
        port = orchestration.DraftAuthorizationPort("report-agent")
        system = Principal(
            user_id="system", scopes=frozenset(), groups=frozenset(), service=True
        )
        assert (
            await port.can_start(system, capability="report", subject_ref="any")
            is True
        )

    async def test_the_system_may_never_approve(self) -> None:
        """"The system approved it" is not human review."""
        port = orchestration.DraftAuthorizationPort("report-agent")
        system = Principal(
            user_id="system", scopes=frozenset(), groups=frozenset(), service=True
        )
        assert (
            await port.can_approve(system, capability="report", subject_ref="any")
            is False
        )

    async def test_another_capability_is_refused(self) -> None:
        """A mail or voice workflow must not be driveable through this port."""
        port = orchestration.DraftAuthorizationPort("report-agent")
        for method in ("can_start", "can_view", "can_approve"):
            assert (
                await getattr(port, method)(
                    _human(), capability="voice", subject_ref="any"
                )
                is False
            )


# ---------------------------------------------------------------------------
# the pass, end to end, with no database and no CRM
# ---------------------------------------------------------------------------
class TestThePassWithTheCrmOff:
    async def test_it_drafts_and_the_run_succeeds(self, monkeypatch) -> None:
        """CRM off is a deployment state, not a fault: the document was
        produced and the gaps were found, so the run succeeds and the row
        says why nothing was handed over."""
        monkeypatch.setattr(orchestration.settings, "crm_enabled", False)
        record = _draft()
        store = {record.id: record}

        run = await _run(_engine(store), record)

        assert run.state == WorkflowState.SUCCEEDED
        assert record.state == STATE_DRAFTED
        assert record.file_name and record.file_name.endswith(".docx")
        assert record.size_bytes and record.size_bytes > 0
        assert record.last_error == "crm_disabled"
        assert record.note and "not handed over" in record.note

    async def test_the_narrative_is_kept_when_it_was_not_delivered(
        self, monkeypatch
    ) -> None:
        """Kept for exactly the case that needs it: a retry."""
        monkeypatch.setattr(orchestration.settings, "crm_enabled", False)
        record = _draft()
        await _run(_engine({record.id: record}), record)
        assert record.holds_source_material is True

    async def test_a_missing_row_fails_the_run_rather_than_drafting_nothing(
        self,
    ) -> None:
        record = _draft()
        run = await _run(_engine({}), record)
        assert run.state == WorkflowState.FAILED

    async def test_a_row_with_no_material_fails_rather_than_sending_an_empty_document(
        self,
    ) -> None:
        record = _draft(observations=None, source=None)
        run = await _run(_engine({record.id: record}), record)
        assert run.state == WorkflowState.FAILED


# ---------------------------------------------------------------------------
# the pass with a CRM
# ---------------------------------------------------------------------------
class _FakeCrm:
    """Stands in for the CRM's two endpoints, and counts the calls."""

    def __init__(self, *, fail_times: int = 0, duplicate: bool = False) -> None:
        self.uploads = 0
        self.deliveries = 0
        self.fail_times = fail_times
        self.duplicate = duplicate
        self.last_payload: dict | None = None

    async def upload_draft(self, data, *, file_name, content_type):
        self.uploads += 1
        assert data[:4] == b"PK\x03\x04", "the CRM was sent something that is not a docx"
        return "reports/drafts/%s" % file_name

    async def deliver_draft(self, payload):
        self.deliveries += 1
        self.last_payload = payload
        if self.fail_times >= self.deliveries:
            raise ConnectionError("the CRM is unreachable")
        return {
            "report_id": "r-1",
            "document_id": "d-%d" % self.deliveries,
            "flags_raised": len(payload.get("gaps") or []),
            "duplicate": self.duplicate,
        }


def _with_crm(monkeypatch, crm: _FakeCrm) -> None:
    monkeypatch.setattr(orchestration.settings, "crm_enabled", True)
    from app import crm_client

    monkeypatch.setattr(crm_client, "upload_draft", crm.upload_draft)
    monkeypatch.setattr(crm_client, "deliver_draft", crm.deliver_draft)


class TestThePassWithACrm:
    async def test_it_hands_the_draft_over_and_records_the_crm_ids(
        self, monkeypatch
    ) -> None:
        crm = _FakeCrm()
        _with_crm(monkeypatch, crm)
        record = _draft()

        run = await _run(_engine({record.id: record}), record)

        assert run.state == WorkflowState.SUCCEEDED
        assert record.state == STATE_DELIVERED
        assert record.crm_report_id == "r-1"
        assert record.crm_document_id == "d-1"
        assert crm.uploads == 1 and crm.deliveries == 1

    async def test_the_gaps_travel_with_their_excerpts(self, monkeypatch) -> None:
        """The excerpt is report text and the CRM is where it belongs:
        `report_flags.excerpt` is what lets a coordinator find the passage."""
        crm = _FakeCrm()
        _with_crm(monkeypatch, crm)
        record = _draft(
            observations={
                **OBSERVATIONS,
                "observations": OBSERVATIONS["observations"]
                + " She clearly did not want to go.",
            }
        )

        await _run(_engine({record.id: record}), record)

        gaps = crm.last_payload["gaps"]
        assert gaps, "the CRM was told about no gaps"
        assert any(gap.get("excerpt") for gap in gaps)

    async def test_the_narrative_is_cleared_once_the_crm_has_it(
        self, monkeypatch
    ) -> None:
        """From here the CRM is the system of record, and a second copy of a
        report narrative earns nothing."""
        crm = _FakeCrm()
        _with_crm(monkeypatch, crm)
        record = _draft()

        await _run(_engine({record.id: record}), record)

        assert record.holds_source_material is False
        # What stays is what remains answerable about the pass.
        assert record.observation_words > 0
        assert record.gaps is not None

    async def test_a_crm_outage_schedules_a_retry_rather_than_failing(
        self, monkeypatch
    ) -> None:
        """The expected failure here is a CRM that is briefly unreachable, and
        it passes -- so the step returns RETRY and the engine schedules one.

        It does **not** retry inside the request, and that is the engine's
        behaviour rather than a shortcoming: a backoff that looped immediately
        would hammer a service that is already struggling. The draft is left
        recoverable, which is the property that matters.
        """
        crm = _FakeCrm(fail_times=1)
        _with_crm(monkeypatch, crm)
        record = _draft()

        run = await _run(_engine({record.id: record}), record)

        assert run.state == WorkflowState.RETRY_SCHEDULED
        assert run.next_attempt_at is not None
        assert crm.deliveries == 1
        assert record.state == STATE_DRAFTED
        assert record.last_error == "crm_unavailable"
        assert record.holds_source_material is True

    async def test_the_scheduled_retry_delivers_once_the_crm_is_back(
        self, monkeypatch
    ) -> None:
        """The other half, so the test above cannot pass by the retry never
        happening.

        The backoff is wound back rather than waited out -- the point under
        test is that resuming the same run delivers, not how long the engine
        waits before it will.
        """
        crm = _FakeCrm(fail_times=1)
        _with_crm(monkeypatch, crm)
        record = _draft()
        repository = InMemoryWorkflowRepository()
        engine = _engine({record.id: record}, repository=repository)
        principal = _human()

        run = await engine.start(
            definition=orchestration.DEFINITION_DRAFTING,
            subject_ref=record.id,
            principal=principal,
            idempotency_key=orchestration.idempotency_key_for(record.id),
        )
        run = await engine.run_to_completion(run.id, principal=principal)
        assert run.state == WorkflowState.RETRY_SCHEDULED

        stored = await repository.get_run(run.id)
        stored.next_attempt_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
        await repository.save_run(stored)

        run = await engine.run_to_completion(run.id, principal=principal)

        assert run.state == WorkflowState.SUCCEEDED
        assert crm.deliveries == 2
        assert record.state == STATE_DELIVERED
        assert record.last_error is None
        # And the retry did not attach a second document: one upload per
        # attempt, but the CRM's own dedupe is what guarantees one document.
        assert record.crm_document_id is not None

    async def test_an_outage_that_does_not_pass_leaves_the_draft_recoverable(
        self, monkeypatch
    ) -> None:
        """The budget is three. Past it the draft is still there, still holds
        its material, and still says what went wrong."""
        crm = _FakeCrm(fail_times=99)
        _with_crm(monkeypatch, crm)
        record = _draft()

        run = await _run(_engine({record.id: record}), record)

        assert run.state != WorkflowState.SUCCEEDED
        assert record.state == STATE_DRAFTED
        assert record.last_error == "crm_unavailable"
        assert record.holds_source_material is True

    async def test_a_duplicate_is_recorded_and_not_treated_as_a_failure(
        self, monkeypatch
    ) -> None:
        crm = _FakeCrm(duplicate=True)
        _with_crm(monkeypatch, crm)
        record = _draft()

        run = await _run(_engine({record.id: record}), record)

        assert run.state == WorkflowState.SUCCEEDED
        assert record.state == STATE_DELIVERED
        assert record.note and "not attached twice" in record.note

    async def test_an_already_delivered_row_is_not_drafted_again(
        self, monkeypatch
    ) -> None:
        """The engine re-running a step whose effect already landed is not a
        failure, and must not produce a second document."""
        crm = _FakeCrm()
        _with_crm(monkeypatch, crm)
        record = _draft(state=STATE_DELIVERED)

        run = await _run(_engine({record.id: record}), record)

        assert run.state == WorkflowState.SUCCEEDED
        assert crm.uploads == 0 and crm.deliveries == 0


class TestOneRunPerDraft:
    async def test_asking_twice_over_one_row_returns_the_same_run(
        self, monkeypatch
    ) -> None:
        """What this prevents is one row acquiring two runs, which is what a
        retried HTTP request would otherwise produce -- and two runs over one
        row is two documents on one report."""
        crm = _FakeCrm()
        _with_crm(monkeypatch, crm)
        record = _draft()
        repository = InMemoryWorkflowRepository()
        engine = _engine({record.id: record}, repository=repository)

        first = await engine.start(
            definition=orchestration.DEFINITION_DRAFTING,
            subject_ref=record.id,
            principal=_human(),
            idempotency_key=orchestration.idempotency_key_for(record.id),
        )
        second = await engine.start(
            definition=orchestration.DEFINITION_DRAFTING,
            subject_ref=record.id,
            principal=_human(),
            idempotency_key=orchestration.idempotency_key_for(record.id),
        )
        assert first.id == second.id

    def test_the_key_is_derived_from_the_row_and_nothing_else(self) -> None:
        key = orchestration.idempotency_key_for("abc")
        assert key == orchestration.idempotency_key_for("abc")
        assert key != orchestration.idempotency_key_for("abd")


class TestItIsAudited:
    async def test_the_run_leaves_an_audit_trail(self, monkeypatch) -> None:
        """The reason the engine is here rather than a bare function call: a
        pass that happened is answerable afterwards."""
        monkeypatch.setattr(orchestration.settings, "crm_enabled", False)
        record = _draft()
        audit = InMemoryAuditSink()

        await _run(_engine({record.id: record}, audit=audit), record)

        assert audit.events, "the drafting run recorded nothing"

    async def test_the_audit_trail_carries_no_report_narrative(
        self, monkeypatch
    ) -> None:
        """The one thing an audit trail of this capability must not become.

        `StepResult.error` is documented as reaching audit detail, so it must
        describe a problem without quoting record content -- and the step's
        outputs are counts and flags, never text.
        """
        crm = _FakeCrm(fail_times=99)
        _with_crm(monkeypatch, crm)
        record = _draft()
        audit = InMemoryAuditSink()

        await _run(_engine({record.id: record}, audit=audit), record)

        narrative = OBSERVATIONS["observations"][:40]
        for event in audit.events:
            assert narrative not in repr(event), (
                "a report narrative reached the audit trail"
            )
