"""This service's workflows, on the shared orchestration foundation.

Why this module exists at all: Ticket 1 supplies the workflow engine, states,
routing, permission-aware context, human approval and retry, and Ticket 4 is
required to build on it rather than beside it. The first version of this
service drafted synchronously inside the request and used none of that -- it
worked, and it was not part of the architecture. A pass that failed left a row
saying so and nothing that could drive it again.

The capability and its two halves
---------------------------------
The architecture gives this agent one capability with two role-based entry
points:

  * **supervisor drafting**   -- ingest, draft, flag, revise
  * **coordinator QA and     -- check, flag, verify, monitor
    distribution**

Only the first is registered here. The second is not stubbed, and that is
deliberate: `WorkflowDefinition.validate` refuses a definition naming handlers
that do not exist, and a definition whose steps did nothing would be worse --
a run would pass through "check" and "verify" having checked and verified
nothing, and the audit trail would say it had. It arrives when the Reports
mailbox has read and send permission, which it does not have today. Until then
`GET /reports/capabilities` reports it as blocked rather than available.

One step, not four
------------------
`ingest`, `draft`, `flag` and `revise` are the capability's *stages* in the
architecture, not four units of work that can fail independently. Drafting and
flagging read the same observations and produce one document between them;
splitting them would mean a run that had drafted but not flagged, which is the
one state that must not exist -- a draft whose gaps were never raised is
exactly the silent output this agent is built to prevent.

So one step does the pass and hands it over, and it is safe to retry because
it is idempotent twice over: the draft is a pure function of the observations,
and the CRM dedupes on `agent_run_id`. A retry re-drafts identical bytes and
the CRM answers `duplicate` rather than attaching a second document.

`revise` is a second definition over the same handler, which is how a
supervisor's feedback produces a new pass without a second code path.

Not consequential, declared rather than assumed
-----------------------------------------------
The library requires a consequential step to be gated or declared
non-consequential on purpose. This one is declared non-consequential, and
accurately: `POST /intake/report-draft` attaches a document to a draft report
and raises flags. It creates no report, moves no status and writes no
narrative -- architecture row 13 -- and a coordinator settling the flags and
deleting the document reverses it in full. Nothing has been told to anybody
outside the centre. The irreversible acts in report management are approval
and release, and both happen in the CRM behind the CRM's own human gates.
"""

from __future__ import annotations

import logging

from platform_orchestration import (
    FanOutAuditSink,
    LoggingAuditSink,
    Orchestrator,
    Principal,
)
from platform_orchestration.sql import SqlAuditSink, SqlWorkflowRepository

from .config import settings
from .db import SessionLocal

log = logging.getLogger("report_agent.orchestration")

#: The capability name, shared with the CRM's own `report` capability so the
#: two services' runs are recognisable as the same kind of work.
CAPABILITY = "report"

DEFINITION_DRAFTING = "report.drafting"
DEFINITION_REVISION = "report.revision"

HANDLER_DRAFT = "report.draft_and_deliver"

#: Scopes, mirroring `app/api.py`. Mirrored rather than imported so this port
#: can be tested without a FastAPI dependency, and kept identical so
#: orchestration cannot become a second, differently-shaped answer to "may
#: this user act here".
DRAFT_SCOPE = "report-agent:draft"
READ_SCOPE = "report-agent:read"

#: The same two as *suffixes*, which is what `_has` takes -- it prefixes the
#: app key itself, so handing it a full scope builds
#: `report-agent:report-agent:draft` and refuses everybody. Named apart rather
#: than relying on remembering which form a call site wants.
SUFFIX_DRAFT = "draft"
SUFFIX_READ = "read"


def _scoped(app_key: str, suffix: str) -> str:
    return f"{app_key}:{suffix}"


def principal_from_claims(claims: dict) -> Principal:
    """A verified token's claims, as the orchestration layer sees them.

    `sub` only: no fallback to an email or a name, because a principal whose
    id can come from two places is a principal two tokens can share.
    """
    groups = claims.get("groups") or []
    return Principal(
        user_id=str(claims.get("sub") or ""),
        scopes=frozenset((claims.get("scope") or "").split()),
        groups=frozenset(str(g) for g in groups if g),
        service=False,
    )


class DraftAuthorizationPort:
    """`AuthorizationPort` over this service's drafting work.

    Every method fails closed: an unanswerable question returns False, which
    the engine treats as a refusal it does not retry.

    There is no restriction check here, and its absence is the point worth
    stating. This service never learns whether a case is restricted: it is
    handed the observations it is to draft from, and the CRM decides what to
    hand over -- `exclude_restricted` on the session lookup in
    `/intake/report-draft` means a restricted case's reference is simply not
    found. Adding a check here would be a second, weaker copy of a rule that
    is already enforced where the data is.
    """

    def __init__(self, app_key: str | None = None) -> None:
        self._app_key = app_key or settings.app_key

    def _has(self, principal: Principal, suffix: str) -> bool:
        granted = set(principal.scopes)
        return (
            _scoped(self._app_key, "admin") in granted
            or _scoped(self._app_key, suffix) in granted
        )

    def _wrong_capability(self, capability: str) -> bool:
        if capability != CAPABILITY:
            log.warning(
                "refusing a %r workflow through the report port", capability
            )
            return True
        return False

    async def can_start(
        self, principal: Principal, *, capability: str, subject_ref: str
    ) -> bool:
        """May this principal start a drafting run?

        A service principal is granted explicitly, which the library's own
        docstring says a host must do rather than receive by accident: a
        scheduled or CRM-triggered draft runs as the system. A human needs the
        draft scope, which is what `POST /reports/drafts` already requires.
        """
        if self._wrong_capability(capability):
            return False
        if principal.service:
            return True
        if not principal.is_human:
            return False
        return self._has(principal, SUFFIX_DRAFT)

    async def can_view(
        self, principal: Principal, *, capability: str, subject_ref: str
    ) -> bool:
        """May this principal know this run exists and read its context?"""
        if self._wrong_capability(capability):
            return False
        if principal.service:
            return True
        if not principal.is_human:
            return False
        # Either suffix. Somebody who may ask for a draft may see the run they
        # asked for, and requiring the read scope as well would mean a caller
        # could start work it could not then look at.
        return self._has(principal, SUFFIX_READ) or self._has(
            principal, SUFFIX_DRAFT
        )

    async def can_approve(
        self, principal: Principal, *, capability: str, subject_ref: str
    ) -> bool:
        """May this principal make a human approval decision on this run?

        No drafting step waits for one, and none should: the decisions in
        report management are submission, approval and release, and all three
        belong to the CRM behind its own human gates. This exists to be
        correct rather than to be used, and refuses a service principal
        outright -- "the system approved it" is not human review.

        If a drafting step is ever gated, this is the method to widen, and
        widening it is then a deliberate act with a test to change.
        """
        if self._wrong_capability(capability):
            return False
        if principal.service:
            return False
        if not principal.is_human:
            return False
        return self._has(principal, SUFFIX_DRAFT)


def workflow_repository() -> SqlWorkflowRepository:
    """This service's workflow store.

    A named function rather than an expression inside `build_orchestrator`, so
    the storage port has one seam a test can substitute
    `InMemoryWorkflowRepository` at -- which is how this service's suite runs
    the real handler and the real definitions with no database.

    The rows land in the four `workflow_*` tables, which already exist in this
    database: the mail and voice agents share it and their `create_all` made
    them. Nothing here creates or alters a table.
    """
    return SqlWorkflowRepository(session_factory=SessionLocal)


def audit_sink() -> FanOutAuditSink:
    """Where workflow events go. Durable sink first, so a failure in the log
    sink cannot cost the canonical row."""
    return FanOutAuditSink(
        [SqlAuditSink(session_factory=SessionLocal), LoggingAuditSink(log)]
    )


def build_handlers(*, session_factory=None):
    """The registry for this capability. One handler, registered by key."""
    from platform_orchestration import HandlerRegistry, StepResult

    from . import crm_client, drafting
    from .models import (
        METHOD_STRUCTURAL,
        STATE_DELIVERED,
        STATE_DRAFTED,
        STATE_FAILED,
        ReportDraft,
    )

    sessions = session_factory or SessionLocal
    handlers = HandlerRegistry()

    @handlers.handler(HANDLER_DRAFT)
    async def draft_and_deliver(ctx):
        """Draft one report and hand it to the CRM.

        `subject_ref` is the `ReportDraft` id and the observations are read
        from that row, not from the run payload. The library is explicit about
        why: a handler loads what it needs through its own service's data
        access, and `payload` is non-sensitive parameters only because it is
        persisted on the run.

        Safe to retry. The document is a pure function of the observations, so
        a second attempt produces identical bytes, and the CRM dedupes on
        `agent_run_id` -- so a retry after a half-completed delivery answers
        `duplicate` rather than attaching a second document to a court-facing
        report.
        """
        async with sessions() as session:
            record = await session.get(ReportDraft, ctx.subject_ref)
            if record is None:
                return StepResult.fail("no draft %s" % ctx.subject_ref)
            if record.state == STATE_DELIVERED:
                # Nothing to do, and not a failure: the engine is re-running a
                # step whose effect already landed.
                return StepResult.ok(already_delivered=True)
            observations = dict(record.observations or {})
            source = dict(record.source or {})
            session_reference = record.session_reference
            agent_run_id = record.agent_run_id

        if not observations:
            # The material was cleared, which happens only after a successful
            # delivery -- so this is a re-run of work that is already done, or
            # a row somebody emptied. Either way, re-drafting from nothing
            # would attach an empty document to a report.
            return StepResult.fail("the draft's source material is no longer held")

        facts = drafting.SourceFacts(
            case_reference=source.get("case_reference"),
            session_reference=session_reference,
            requester=source.get("requester"),
            service_user=source.get("service_user"),
        )

        try:
            result = await drafting.draft(
                observations, facts, session_reference=session_reference
            )
        except Exception:  # noqa: BLE001
            log.exception("drafting failed for %s", ctx.subject_ref)
            async with sessions() as session:
                record = await session.get(ReportDraft, ctx.subject_ref)
                if record is not None:
                    record.state = STATE_FAILED
                    record.last_error = "draft_failed"
                    await session.commit()
            # FAIL, not RETRY: drafting is deterministic, so the same inputs
            # fail the same way and a retry budget would only delay the news.
            return StepResult.fail("the draft could not be produced")

        async with sessions() as session:
            record = await session.get(ReportDraft, ctx.subject_ref)
            record.state = STATE_DRAFTED
            record.method = result.method
            record.file_name = result.file_name
            record.size_bytes = len(result.data)
            record.observation_words = result.observation_words
            record.gaps = [gap.as_payload() for gap in result.gaps]
            record.drafted_at = _now()
            await session.commit()

        if not settings.crm_enabled:
            # A deployment state, not a fault, and the run succeeds: the
            # document was produced and the gaps were found. Said on the row
            # so a reader is not left wondering why it never reached the CRM.
            async with sessions() as session:
                record = await session.get(ReportDraft, ctx.subject_ref)
                record.last_error = "crm_disabled"
                record.note = (
                    "CRM delivery is off for this service, so the draft was "
                    "produced and not handed over."
                )
                await session.commit()
            return StepResult.ok(
                drafted=True,
                delivered=False,
                method=result.method,
                gaps=len(result.gaps),
            )

        try:
            storage_key = await crm_client.upload_draft(
                result.data,
                file_name=result.file_name,
                content_type=result.content_type,
            )
            ack = await crm_client.deliver_draft(
                {
                    "session_reference": session_reference,
                    "storage_key": storage_key,
                    "file_name": result.file_name,
                    "content_type": result.content_type,
                    "size_bytes": len(result.data),
                    "agent_run_id": agent_run_id,
                    # The excerpts travel with the gaps. They are report text,
                    # and the CRM is where they belong -- `report_flags`
                    # carries them so a coordinator can find the passage.
                    "gaps": [gap.as_payload() for gap in result.gaps],
                }
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "could not deliver draft %s to the CRM", ctx.subject_ref,
                exc_info=True,
            )
            async with sessions() as session:
                record = await session.get(ReportDraft, ctx.subject_ref)
                record.last_error = "crm_unavailable"
                await session.commit()
            # RETRY, unlike a drafting failure: a CRM that is briefly
            # unreachable is the expected failure here and it passes.
            return StepResult.retry("the CRM could not be reached: %s" % type(exc).__name__)

        async with sessions() as session:
            record = await session.get(ReportDraft, ctx.subject_ref)
            record.state = STATE_DELIVERED
            record.crm_report_id = str(ack.get("report_id") or "") or None
            record.crm_document_id = str(ack.get("document_id") or "") or None
            record.delivered_at = _now()
            record.last_error = None
            if ack.get("duplicate"):
                record.note = (
                    "The CRM already had this draft; it was not attached twice."
                )
            # The CRM is the system of record from here, so the second copy of
            # the narrative goes.
            record.forget_source_material()
            await session.commit()

        return StepResult.ok(
            drafted=True,
            delivered=True,
            method=result.method,
            gaps=len(result.gaps),
            duplicate=bool(ack.get("duplicate")),
        )

    return handlers


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def build_definitions(handlers):
    """`report.drafting` and `report.revision`.

    Two definitions over one handler, differing only in what they are called.
    A revision is a fresh pass over revised observations -- the supervisor has
    changed what they wrote and wants the draft to match -- so the work is
    identical and only the reason differs. Naming them apart is what makes the
    audit trail answer "was this the first draft or a revision?" without a
    column for it.
    """
    from platform_orchestration import (
        DefinitionRegistry,
        StepSpec,
        WorkflowDefinition,
    )

    definitions = DefinitionRegistry()
    for name in (DEFINITION_DRAFTING, DEFINITION_REVISION):
        definitions.register(
            WorkflowDefinition(
                name=name,
                capability=CAPABILITY,
                description=(
                    "Draft a session report from the supervisor's "
                    "observations, flag what cannot be confirmed, and hand "
                    "both to the CRM."
                ),
                steps=(
                    StepSpec(
                        name="draft_and_deliver",
                        handler=HANDLER_DRAFT,
                        # Declared, not assumed -- see the module docstring.
                        consequential=False,
                        # Three, matching its neighbours. The retryable
                        # failure is a brief CRM outage; a drafting failure
                        # returns FAIL and spends none of this budget.
                        max_attempts=3,
                    ),
                ),
            ),
            known_handlers=handlers.keys(),
        )
    return definitions


def build_orchestrator(
    authorization=None,
    *,
    repository=None,
    audit=None,
    session_factory=None,
) -> Orchestrator:
    """An orchestrator over this service's own database.

    `repository`, `audit` and `session_factory` are injectable so a test can
    run the real handler and the real definitions against
    `InMemoryWorkflowRepository` -- what is tested is then the shipped code
    rather than a re-implementation of it.
    """
    handlers = build_handlers(session_factory=session_factory)
    return Orchestrator(
        repository=repository if repository is not None else workflow_repository(),
        definitions=build_definitions(handlers),
        handlers=handlers,
        authorization=authorization
        if authorization is not None
        else DraftAuthorizationPort(),
        audit=audit if audit is not None else audit_sink(),
    )


def idempotency_key_for(draft_id: str) -> str:
    """One run per draft row.

    The row is created per request, so a caller asking twice gets two rows and
    two runs -- which is correct: two requests are two pieces of work. What
    this prevents is one row acquiring two runs, which is what a retried HTTP
    request would otherwise produce.
    """
    return "report.draft:%s" % draft_id
