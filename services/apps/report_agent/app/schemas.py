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
from typing import Literal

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


class NotesRequest(BaseModel):
    """A supervisor's own notes, to be sorted into the report's boxes.

    Text only: the CRM reads the uploaded file and keeps it. Nothing here is
    stored by this service.
    """

    notes: str = Field(min_length=1, max_length=50000)
    #: The CRM's report type. `NON_ATTENDANCE` has no activities or departure.
    report_type: str | None = Field(default=None, max_length=40)


class NotesFill(BaseModel):
    """Text for each of the report's boxes; empty where the notes say nothing.

    A suggestion. The CRM shows it in the form's empty boxes and nothing is
    saved until the supervisor presses Save.
    """

    consultation_notes: str = ""
    arrival_summary: str = ""
    observations: str = ""
    activities: str = ""
    departure_summary: str = ""
    concerns_raised: str = ""
    actions_required: str = ""
    recommendations: str = ""
    # The centre's "Record of Family Time session" template headings, named
    # after the CRM's report columns.
    timekeeping: str = ""
    handover: str = ""
    visual_check: str = ""
    observation_of_initial_interaction: str = ""
    stimulation: str = ""
    emotional_warmth: str = ""
    ensuring_safety: str = ""
    guidance_and_boundaries: str = ""
    basic_care: str = ""
    food_provision: str = ""
    parents_presentation_and_attitude: str = ""
    challenges_resolution: str = ""
    summary_any_changes_needed_or_recommended_observation: str = ""


class TypedNotesRequest(BaseModel):
    """The observation notes a supervisor typed into the report's boxes."""

    boxes: NotesFill
    report_type: str | None = Field(default=None, max_length=40)


class TypedNotesDraft(BaseModel):
    """A suggested write-up, shown beside the supervisor's text for them to choose.

    Nothing here is put in a box or saved by itself.
    """

    #: False when no model was available: nothing was drafted.
    drafted: bool = False
    #: New text for each box that would change; empty where all of that box's
    #: text moves to another box in its group.
    suggestions: dict[str, str] = Field(default_factory=dict)
    #: The changed boxes; those text moves between are accepted together.
    groups: list[list[str]] = Field(default_factory=list)
    #: Boxes left as typed because the rewrite did not keep every detail.
    kept_as_written: list[str] = Field(default_factory=list)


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


# ── the supervisor's AI quality check ────────────────────────────────────────
#
# The CRM hands over the report as it is saved, the supervisor's original notes
# if any were uploaded, and the session record; the answer is a checklist. Like
# `NotesRequest`, the material is given, never fetched, and nothing is stored.

#: One report box, bounded. Generous: a long session's Overall Observation can
#: run to several pages, and a box cut short would be checked as incomplete.
_BOX_MAX = 20000


class QualityCheckReport(BaseModel):
    """The report's boxes as saved: the same boxes as `NotesFill`, plus the
    safeguarding detail. Unknown keys are refused rather than passed on."""

    model_config = {"extra": "forbid"}

    consultation_notes: str = Field(default="", max_length=_BOX_MAX)
    arrival_summary: str = Field(default="", max_length=_BOX_MAX)
    observations: str = Field(default="", max_length=_BOX_MAX)
    activities: str = Field(default="", max_length=_BOX_MAX)
    departure_summary: str = Field(default="", max_length=_BOX_MAX)
    concerns_raised: str = Field(default="", max_length=_BOX_MAX)
    actions_required: str = Field(default="", max_length=_BOX_MAX)
    recommendations: str = Field(default="", max_length=_BOX_MAX)
    timekeeping: str = Field(default="", max_length=_BOX_MAX)
    handover: str = Field(default="", max_length=_BOX_MAX)
    visual_check: str = Field(default="", max_length=_BOX_MAX)
    observation_of_initial_interaction: str = Field(default="", max_length=_BOX_MAX)
    stimulation: str = Field(default="", max_length=_BOX_MAX)
    emotional_warmth: str = Field(default="", max_length=_BOX_MAX)
    ensuring_safety: str = Field(default="", max_length=_BOX_MAX)
    guidance_and_boundaries: str = Field(default="", max_length=_BOX_MAX)
    basic_care: str = Field(default="", max_length=_BOX_MAX)
    food_provision: str = Field(default="", max_length=_BOX_MAX)
    parents_presentation_and_attitude: str = Field(default="", max_length=_BOX_MAX)
    challenges_resolution: str = Field(default="", max_length=_BOX_MAX)
    summary_any_changes_needed_or_recommended_observation: str = Field(
        default="", max_length=_BOX_MAX
    )
    safeguarding_detail: str = Field(default="", max_length=_BOX_MAX)


class QualityCheckPerson(BaseModel):
    """Somebody on the session record, as the check needs them."""

    name: str = Field(min_length=1, max_length=200)
    role: str = Field(default="", max_length=100)
    attended: bool | None = None
    #: A foster carer, special guardian or adoptive parent: never to be named
    #: in the report (client specification, prompt 4).
    protected: bool = False


class QualityCheckSession(BaseModel):
    """The session record: what was booked, and who was down to be there.

    Times are already in the centre's local time and formatted by the CRM, so
    this service and the model never have to work out a timezone.
    """

    reference: str = Field(default="", max_length=40)
    #: Sent for the coordinator's check only.
    family_name: str = Field(default="", max_length=200)
    requester: str = Field(default="", max_length=400)
    service_type: str = Field(default="", max_length=80)
    booked_start: str = Field(default="", max_length=40)
    booked_end: str = Field(default="", max_length=40)
    checked_in: str = Field(default="", max_length=40)
    checked_out: str = Field(default="", max_length=40)
    supervisor: str = Field(default="", max_length=200)
    non_attendance_reason: str = Field(default="", max_length=1000)
    people: list[QualityCheckPerson] = Field(default_factory=list, max_length=60)


class QualityCheckRequest(BaseModel):
    """A report to check, with what it must agree with."""

    report: QualityCheckReport
    #: Who asked: the supervisor before submitting, or the coordinator before
    #: deciding, whose check has a few more questions.
    stage: Literal["supervisor", "coordinator"] = "supervisor"
    #: The CRM's report type. `NON_ATTENDANCE` has fewer boxes.
    report_type: str | None = Field(default=None, max_length=40)
    safeguarding_concern: bool = False
    #: The supervisor's own notes, as uploaded with "Upload my notes". Empty
    #: when the report was typed directly.
    original_notes: str = Field(default="", max_length=50000)
    #: The text of a completed report the supervisor uploaded as a PDF
    #: ("Upload a report"), sent instead of typing the boxes. When present, the
    #: check reads this as the report and the boxes are not used. Empty for a
    #: typed report, which is checked from its boxes exactly as before.
    submitted_report: str = Field(default="", max_length=60000)
    session: QualityCheckSession = Field(default_factory=QualityCheckSession)


class QualityCheckItem(BaseModel):
    """One check: pass, not applicable (with why) or issue (with detail)."""

    check: str = Field(max_length=60)
    label: str = Field(max_length=120)
    result: Literal["pass", "not_applicable", "issue"]
    reason: str = Field(default="", max_length=1000)
    #: The report box the finding is about, or empty for the report as a whole.
    field: str = Field(default="", max_length=80)
    #: For an issue the supervisor can answer: one specific question.
    question: str = Field(default="", max_length=500)


class QualityCheckResult(BaseModel):
    """The checklist. `checked` is False when nothing could be checked -- the
    model was not available -- and then `checks` is empty, never guessed."""

    checked: bool = False
    checks: list[QualityCheckItem] = Field(default_factory=list, max_length=40)
    summary: str = Field(default="", max_length=1500)
    issues: int = Field(default=0, ge=0)
    original_notes_used: bool = False
