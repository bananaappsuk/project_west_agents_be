"""What this service accepts and returns.

The shape of `DraftRequest` is the design decision worth noticing: the
observations are **given** to the agent rather than fetched by it.

The alternative -- the agent querying the CRM for a session's narrative --
would mean this service held entitlements to read case records, and those
entitlements would then have to be maintained in two places and audited in
two places. Being handed the material keeps one answer to "what may the
report agent see", and the CRM owns it. It also means a restricted case is
not merely refused to the agent: the agent never learns it exists.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class Observations(BaseModel):
    """The supervisor's own account, section by section.

    Every field optional, because a drafting pass over an incomplete record is
    the normal case and the useful output of it is the list of gaps.
    """

    consultation_notes: str | None = Field(default=None, max_length=20000)
    arrival_summary: str | None = Field(default=None, max_length=20000)
    observations: str | None = Field(default=None, max_length=20000)
    activities: str | None = Field(default=None, max_length=20000)
    departure_summary: str | None = Field(default=None, max_length=20000)
    concerns_raised: str | None = Field(default=None, max_length=20000)
    actions_required: str | None = Field(default=None, max_length=20000)
    recommendations: str | None = Field(default=None, max_length=20000)


class SourceMaterial(BaseModel):
    """What the referral or contract says, to check the draft against.

    All optional. Absent facts do not fail the request -- they raise a gap,
    which is the honest outcome of "there was nothing to check against" and
    the thing a coordinator needs to be told.
    """

    case_reference: str | None = Field(default=None, max_length=24)
    requester: str | None = Field(default=None, max_length=200)
    service_user: str | None = Field(default=None, max_length=200)


class DraftRequest(BaseModel):
    """Draft the report for one sitting."""

    session_reference: str = Field(min_length=1, max_length=24)
    observations: Observations = Field(default_factory=Observations)
    source: SourceMaterial = Field(default_factory=SourceMaterial)
    #: The draft this one revises, where it revises one.
    #:
    #: The pack's revise step: the supervisor has read the draft, changed what
    #: they wrote, and wants a draft that matches. It is a fresh pass over
    #: revised observations rather than an edit of the old document -- which
    #: is why the request carries the observations again, and why the earlier
    #: draft is referenced rather than modified. The earlier document stays in
    #: the CRM, because what the supervisor was working from when they made a
    #: change is part of the record.
    #:
    #: Only its effect on naming differs: a revision runs
    #: `report.revision` rather than `report.drafting`, so the audit trail
    #: answers "was this the first draft or a revision?" without a column
    #: for it.
    revision_of: str | None = Field(default=None, max_length=64)


class GapRead(BaseModel):
    kind: str
    detail: str
    excerpt: str | None = None


class DraftRead(BaseModel):
    """One drafting job, as this service holds it."""

    id: str
    agent_run_id: str
    session_reference: str
    case_reference: str | None = None
    state: str
    method: str
    file_name: str | None = None
    size_bytes: int | None = None
    crm_report_id: str | None = None
    crm_document_id: str | None = None
    observation_words: int
    gaps: list[GapRead] = Field(default_factory=list)
    last_error: str | None = None
    note: str | None = None
    created_at: datetime | None = None
    drafted_at: datetime | None = None
    delivered_at: datetime | None = None
