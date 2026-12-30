"""The report agent's HTTP surface.

Four endpoints, and what they deliberately do not offer is as much of the
design as what they do. There is no "submit", no "approve" and no "release":
those are the CRM's, behind the CRM's own human gates, and an agent endpoint
that could reach them would be a second path to a decision somebody is
supposed to take.
"""

from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import agent_client, orchestration
from .config import settings
from .db import SessionLocal, get_session
from .deps import require
from .models import (
    METHOD_STRUCTURAL,
    STATE_DELIVERED,
    STATE_DRAFTED,
    STATE_FAILED,
    STATE_REQUESTED,
    ReportDraft,
)
from .schemas import (
    DraftRead,
    DraftRequest,
    NotesFill,
    NotesRequest,
    QualityCheckRequest,
    QualityCheckResult,
    TypedNotesDraft,
    TypedNotesRequest,
)

log = logging.getLogger("report_agent.api")

router = APIRouter(prefix="/reports", tags=["report drafting"])

#: Scopes. `draft` is the ordinary one; `admin` is granted by `require` for
#: anything, following the pattern the other agents use.
SCOPE_DRAFT = "report-agent:draft"
SCOPE_READ = "report-agent:read"


def _read(draft: ReportDraft) -> DraftRead:
    return DraftRead(
        id=draft.id,
        agent_run_id=draft.agent_run_id,
        session_reference=draft.session_reference,
        case_reference=draft.case_reference,
        state=draft.state,
        method=draft.method,
        file_name=draft.file_name,
        size_bytes=draft.size_bytes,
        crm_report_id=draft.crm_report_id,
        crm_document_id=draft.crm_document_id,
        observation_words=draft.observation_words,
        gaps=[g for g in (draft.gaps or [])],
        last_error=draft.last_error,
        note=draft.note,
        created_at=draft.created_at,
        drafted_at=draft.drafted_at,
        delivered_at=draft.delivered_at,
    )


def _secret_matches(presented: str, expected: str) -> bool:
    """Constant-time comparison of the shared request secret.

    Compared as bytes, not as str: `hmac.compare_digest` raises TypeError on a
    str holding any non-ASCII character, which would turn a malformed header
    into a 500 and make the endpoint look broken rather than unauthorised.
    The voice agent's `/crm-callback` learned this the same way.
    """
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


async def _run_drafting(
    payload: DraftRequest, session: AsyncSession, claims: dict
) -> DraftRead:
    """Draft the report for one sitting, and say what could not be confirmed.

    Driven by the shared orchestration engine rather than done inline. That is
    the difference between a pass that works and a pass that is part of the
    architecture: the run is recorded, authorised through the capability's own
    port, audited, and retried on its own budget when the CRM is briefly
    unreachable.

    The row is written first and the run's `subject_ref` is its id. The
    observations go on the row, not into the run payload -- the library
    documents `payload` as non-sensitive parameters only, because it is
    persisted on the run, and a handler is expected to load what it needs
    through its own service's data access.

    Shared by both doors onto this capability, so a draft asked for by the CRM
    and a draft asked for with a bearer token run exactly the same pass. The
    doors differ in how the caller proves itself and in nothing else.
    """
    record = ReportDraft(
        session_reference=payload.session_reference.strip(),
        case_reference=payload.source.case_reference,
        observations=payload.observations.model_dump(),
        source=payload.source.model_dump(),
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    draft_id = record.id

    engine = orchestration.build_orchestrator()
    principal = orchestration.principal_from_claims(claims)
    definition = (
        orchestration.DEFINITION_REVISION
        if payload.revision_of
        else orchestration.DEFINITION_DRAFTING
    )

    try:
        run = await engine.start(
            definition=definition,
            subject_ref=draft_id,
            principal=principal,
            idempotency_key=orchestration.idempotency_key_for(draft_id),
            # Non-sensitive only. A session reference is an identifier the CRM
            # already shares with this service; the narrative is not here.
            metadata={
                "session_reference": record.session_reference,
                "revision_of": payload.revision_of,
            },
        )
        run = await engine.run_to_completion(run.id, principal=principal)
    except Exception:  # noqa: BLE001
        # The row survives a failure to even start, so an orchestration
        # problem does not lose the fact that a draft was asked for.
        log.exception("could not run the drafting workflow for %s", draft_id)
        async with SessionLocal() as fresh:
            stored = await fresh.get(ReportDraft, draft_id)
            if stored is not None and stored.state == STATE_REQUESTED:
                stored.state = STATE_FAILED
                stored.last_error = "workflow_failed"
                await fresh.commit()
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "The drafting workflow could not be run. The job is recorded.",
        )

    log.info(
        "drafting run %s for draft %s finished at %s", run.id, draft_id, run.state
    )
    # Read back on a fresh session: the handler committed on its own.
    async with SessionLocal() as fresh:
        return _read(await fresh.get(ReportDraft, draft_id))

@router.post("/drafts", response_model=DraftRead, status_code=status.HTTP_201_CREATED)
async def create_draft(
    payload: DraftRequest,
    session: AsyncSession = Depends(get_session),
    claims: dict = Depends(require(SCOPE_DRAFT)),
) -> DraftRead:
    """Ask for a draft with a bearer token from the platform auth service."""
    return await _run_drafting(payload, session, claims)


@router.post(
    "/drafts/from-crm",
    response_model=DraftRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_draft_for_crm(
    payload: DraftRequest,
    x_request_secret: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
) -> DraftRead:
    """The CRM asking for a draft on a supervisor's behalf.

    The same pass as `POST /drafts`; only the proof differs. The caller is a
    server, not a signed-in user, and the CRM holds no token for this
    service's audience -- it authenticates people with Entra and has never had
    a credential here. Without this door the supervisor's observation form had
    nowhere to send its work, and the drafting pass had to be started by hand
    outside the application, which is the one gap that stopped the report
    journey being continuous.

    An unset secret refuses everything rather than waving callers through.
    This endpoint spends model budget and writes a document into the CRM, so
    an unconfigured deployment must fail closed.

    The principal is synthesised rather than read from a token, and it is
    named: the audit trail says `crm` asked, not that nobody did. It is given
    the draft scope and nothing else, so this door cannot reach anything the
    bearer-token door would refuse -- and `service=False`, because
    `principal_from_claims` grants a service principal outright and a door
    authenticated by a shared secret should not be the one that gets that.
    """
    expected = settings.crm_request_secret
    if not expected or not _secret_matches(x_request_secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad request secret")

    return await _run_drafting(
        payload,
        session,
        {"sub": "crm", "scope": SCOPE_DRAFT},
    )


@router.post("/fill-from-notes", response_model=NotesFill)
async def fill_from_notes_for_crm(
    payload: NotesRequest,
    x_request_secret: str = Header(default=""),
) -> NotesFill:
    """Sort a supervisor's notes into the report's boxes, for the CRM.

    Answers with text for each box and writes nothing: not to the CRM, and not
    to this service's own database. The CRM shows the answer in the form's
    empty boxes and the supervisor decides what is saved, so the record stays
    the supervisor's (architecture row 13).

    The same shared-secret door as `/drafts/from-crm`, and it fails closed the
    same way: an unset secret refuses everything, because this spends model
    budget.
    """
    expected = settings.crm_request_secret
    if not expected or not _secret_matches(x_request_secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad request secret")

    try:
        answer = await agent_client.fill_from_notes(payload.notes, payload.report_type)
        filled = NotesFill.model_validate(
            {k: v for k, v in answer.items() if k in NotesFill.model_fields and isinstance(v, str)}
        )
    except Exception as exc:  # noqa: BLE001
        # The kind of failure only: the error text can carry the factory URL,
        # and nothing here logs the notes.
        log.warning("filling from notes failed: %s", type(exc).__name__)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The notes could not be read by the drafting model.",
        ) from None
    log.info(
        "filled from notes: %d of %d boxes have text",
        sum(1 for v in filled.model_dump().values() if v.strip()),
        len(NotesFill.model_fields),
    )
    return filled


@router.post("/draft-from-typed", response_model=TypedNotesDraft)
async def draft_from_typed_for_crm(
    payload: TypedNotesRequest,
    x_request_secret: str = Header(default=""),
) -> TypedNotesDraft:
    """Suggest a write-up of what a supervisor typed in the boxes, for the CRM.

    Writes nothing, here or in the CRM: the supervisor compares it with their
    own text and chooses (architecture row 13). The same shared-secret door as
    `/fill-from-notes`, failing closed the same way.
    """
    expected = settings.crm_request_secret
    if not expected or not _secret_matches(x_request_secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad request secret")

    typed = {k: v for k, v in payload.boxes.model_dump().items() if v.strip()}
    try:
        answer = await agent_client.draft_from_typed(typed, payload.report_type)
        result = TypedNotesDraft.model_validate(answer)
    except Exception as exc:  # noqa: BLE001
        # The kind of failure only, as for `/fill-from-notes`.
        log.warning("drafting from typed notes failed: %s", type(exc).__name__)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The typed notes could not be written up by the drafting model.",
        ) from None
    log.info(
        "drafted from typed notes: drafted=%s, %d box(es) typed, %d suggested, %d left as typed",
        result.drafted,
        len(typed),
        len(result.suggestions),
        len(result.kept_as_written),
    )
    return result


@router.post("/quality-check", response_model=QualityCheckResult)
async def quality_check_for_crm(
    payload: QualityCheckRequest,
    x_request_secret: str = Header(default=""),
) -> QualityCheckResult:
    """The AI quality check of a report, for the CRM: the supervisor's before
    submitting, or the coordinator's (`stage`) before deciding.

    Answers with a checklist -- each check pass, not applicable or issue -- and
    writes nothing: not to the CRM, and not to this service's own database.
    The supervisor reads the findings and corrects the report themselves, so
    the record stays theirs (architecture row 13). It decides nothing either:
    no approval, no submission. Named "quality-check" because this router may
    carry no path naming a decision (`test_the_router_declares_no_decision_route`).

    The same shared-secret door as `/fill-from-notes`, failing closed the same
    way: an unset secret refuses everything, because this spends model budget.
    """
    expected = settings.crm_request_secret
    if not expected or not _secret_matches(x_request_secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad request secret")

    try:
        answer = await agent_client.check_quality(payload.model_dump())
        result = QualityCheckResult.model_validate(answer)
    except Exception as exc:  # noqa: BLE001
        # The kind of failure only: the error text can carry the factory URL,
        # and nothing here logs the report.
        log.warning("quality check failed: %s", type(exc).__name__)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The report could not be checked by the QA model.",
        ) from None
    log.info(
        "quality check: checked=%s, %d check(s), %d issue(s)",
        result.checked,
        len(result.checks),
        result.issues,
    )
    return result


@router.post("/drafts/{draft_id}/deliver", response_model=DraftRead)
async def retry_delivery(
    draft_id: str,
    session: AsyncSession = Depends(get_session),
    claims: dict = Depends(require(SCOPE_DRAFT)),
) -> DraftRead:
    """Try the hand-over again for a draft the CRM never accepted.

    The whole pass runs again rather than a stored document being replayed,
    and that is sound because both halves are idempotent: the draft is a pure
    function of the observations, so a second pass produces identical bytes,
    and the CRM dedupes on `agent_run_id`. The run keeps its original id, so
    the CRM recognises the work and answers `duplicate` rather than attaching
    a second document to a court-facing report.

    This is why a failed delivery keeps its source material and a successful
    one does not: the material is held for exactly the case that needs it.

    Refuses a delivered draft rather than re-sending. The CRM would answer
    `duplicate` and nothing would change, and a request that appears to have
    done something is worse than a refusal that says why.
    """
    record = await session.get(ReportDraft, draft_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such draft.")
    if record.state == STATE_DELIVERED:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The CRM already has this draft."
        )
    if not record.holds_source_material:
        # Only reachable if somebody emptied the row by hand: the material is
        # cleared on success and a successful draft is refused above.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This draft's source material is no longer held, so it cannot be "
            "produced again. Ask for the report to be drafted afresh.",
        )
    if not settings.crm_enabled:
        # Named plainly. Retrying into a service with no CRM configured would
        # "succeed" and deliver nothing, which reads as a fix.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "CRM delivery is switched off for this service, so there is "
            "nothing to retry against.",
        )

    engine = orchestration.build_orchestrator()
    principal = orchestration.principal_from_claims(claims)
    try:
        run = await engine.start(
            definition=orchestration.DEFINITION_DRAFTING,
            subject_ref=draft_id,
            principal=principal,
            # The same key, so the engine hands back the original run rather
            # than starting a second one over the same row.
            idempotency_key=orchestration.idempotency_key_for(draft_id),
            metadata={"session_reference": record.session_reference, "retry": True},
        )
        await engine.run_to_completion(run.id, principal=principal)
    except Exception:  # noqa: BLE001
        log.exception("retrying delivery failed for %s", draft_id)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "The hand-over could not be completed. The draft is unchanged.",
        )

    async with SessionLocal() as fresh:
        return _read(await fresh.get(ReportDraft, draft_id))


@router.get("/drafts", response_model=list[DraftRead])
async def list_drafts(
    outstanding_only: bool = False,
    limit: int = 50,
    session: AsyncSession = Depends(get_session),
    _claims: dict = Depends(require(SCOPE_READ, SCOPE_DRAFT)),
) -> list[DraftRead]:
    """Drafting jobs, newest first.

    `outstanding_only` is the one that matters operationally: drafted and not
    delivered means the document exists and the CRM does not know about it.
    """
    stmt = select(ReportDraft).order_by(ReportDraft.created_at.desc()).limit(
        min(limit, 200)
    )
    if outstanding_only:
        stmt = stmt.where(ReportDraft.state == STATE_DRAFTED)
    rows = list((await session.execute(stmt)).scalars())
    return [_read(row) for row in rows]


@router.get("/drafts/{draft_id}", response_model=DraftRead)
async def get_draft(
    draft_id: str,
    session: AsyncSession = Depends(get_session),
    _claims: dict = Depends(require(SCOPE_READ, SCOPE_DRAFT)),
) -> DraftRead:
    record = await session.get(ReportDraft, draft_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such draft.")
    return _read(record)


@router.get("/capabilities")
async def capabilities(
    _claims: dict = Depends(require(SCOPE_READ, SCOPE_DRAFT)),
) -> dict:
    """What this agent can actually do right now.

    Honest rather than aspirational: the architecture gives this agent two
    role-based capabilities and only one of them is built. A portal tile that
    offered QA and distribution because the architecture names them would be
    a tile that leads nowhere.
    """
    return {
        "service": settings.service_name,
        "supervisor_drafting": {
            "enabled": True,
            "steps": ["ingest", "draft", "flag", "revise"],
            "method": (
                "model" if settings.drafting_model_api_key else METHOD_STRUCTURAL.lower()
            ),
        },
        "coordinator_qa_and_distribution": {
            "enabled": settings.coordinator_qa_enabled,
            "steps": ["check", "flag", "verify", "monitor"],
            "blocked_by": (
                None
                if settings.coordinator_qa_enabled
                else "the Reports mailbox has no read or send permission yet"
            ),
        },
        "crm_delivery": settings.crm_enabled,
    }
