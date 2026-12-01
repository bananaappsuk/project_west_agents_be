"""The report agent's HTTP surface.

Four endpoints, and what they deliberately do not offer is as much of the
design as what they do. There is no "submit", no "approve" and no "release":
those are the CRM's, behind the CRM's own human gates, and an agent endpoint
that could reach them would be a second path to a decision somebody is
supposed to take.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import orchestration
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
from .schemas import DraftRead, DraftRequest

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


@router.post("/drafts", response_model=DraftRead, status_code=status.HTTP_201_CREATED)
async def create_draft(
    payload: DraftRequest,
    session: AsyncSession = Depends(get_session),
    claims: dict = Depends(require(SCOPE_DRAFT)),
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
