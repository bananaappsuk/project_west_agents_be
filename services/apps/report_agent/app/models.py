"""The agent's own record of a drafting job.

This service stores the *work*, not the report. The report lives in the CRM,
which owns its status, its versions, its provenance and its release -- and
architecture row 13 says AI does not write those tables. What is here is the
agent's side of one pass: what it was given, what it produced, what it could
not confirm, and whether the CRM accepted it.

Kept rather than discarded for three reasons that each cost something when
missing:

  * **a retry has to be the same work.** `agent_run_id` is what the CRM's
    `/intake/report-draft` dedupes on, so the agent has to remember it rather
    than mint a new one each attempt and attach the same draft twice.
  * **"the agent drafted this" has to be answerable later.** When a passage in
    a court report is questioned, the useful question is what the supervisor
    wrote and what the draft said, and only this service can answer the
    second half.
  * **a failure has to be visible without reading logs.** A draft that was
    produced and never accepted is work in a state nobody is told about, and
    `state` is what makes it countable.

On holding the observations
---------------------------
The row carries the supervisor's observations while the pass is in flight, and
clears them once the CRM has the draft. That is a considered position and it
changed during the build, so the reasoning is here rather than lost.

The first version held only a word count, on the grounds that case narrative
belongs to the CRM and a second durable copy is a second thing to protect,
restrict and delete. The orchestration library rules that out. `StepContext`
is explicit -- *"a handler receives the reference to the business record, not a
copy of it, and loads what it needs through its own service's data access"* --
and `payload` is documented as *"non-sensitive parameters only; it is persisted
on the run"*. A handler that could not read the observations from this service
could only have received them through the run payload, which is precisely
where they must not go.

So they live here, keyed to the run, which is also the house pattern: the
voice agent stores transcripts and the mail agent stores message bodies for
the same reason.

What makes it bounded is the clearing. Once the CRM has accepted the draft the
CRM is the system of record, and holding a second copy past that point buys
nothing -- so `_forget_source_material` empties both the observations and the
source facts, and the row keeps the word count, the gaps and the CRM's own ids.
A draft that failed to deliver keeps its material, because that is exactly the
case a retry needs it for.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _id() -> str:
    return str(uuid.uuid4())


#: A draft's life. Short, because the agent's part is short.
#:
#: REQUESTED -> DRAFTED -> DELIVERED, or FAILED at either step. "DRAFTED and
#: not DELIVERED" is the state worth being able to find: the document exists
#: and the CRM does not know about it, which is exactly the case a retry
#: fixes and nothing else would surface.
STATE_REQUESTED = "REQUESTED"
STATE_DRAFTED = "DRAFTED"
STATE_DELIVERED = "DELIVERED"
STATE_FAILED = "FAILED"

#: How the prose was produced. Recorded on the row rather than inferred from
#: whether a key was configured at the time, because the answer has to stay
#: true for a draft written months ago.
#:
#: STRUCTURAL means every word in the document came from the supervisor: the
#: agent laid their observations out under the report's headings and wrote no
#: prose of its own. That is the strongest thing a draft can say about itself,
#: and it is what runs when no model is configured.
METHOD_STRUCTURAL = "STRUCTURAL"
METHOD_MODEL = "MODEL"


class ReportDraft(Base):
    __tablename__ = "report_drafts"
    __table_args__ = (
        # One delivered draft per run, so a retry cannot become two documents
        # on the report even if the CRM's own dedupe were bypassed.
        UniqueConstraint("agent_run_id", name="uq_report_drafts_run"),
        # The question the scheduler asks: what was drafted and never
        # delivered?
        Index("ix_report_drafts_state", "state", "created_at"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_id)

    #: The agent's own run identifier, quoted back to the CRM so a retry is
    #: recognisable as the same work. Minted once, at request time.
    agent_run_id: Mapped[str] = mapped_column(String, default=_id)

    #: What the agent was asked to draft for, in the CRM's own terms. The
    #: session reference rather than the report id: the agent is told which
    #: sitting it is drafting for, and letting the CRM resolve the report from
    #: the session is what keeps a restricted case unknowable here.
    session_reference: Mapped[str] = mapped_column(String)
    case_reference: Mapped[str | None] = mapped_column(String, nullable=True)

    state: Mapped[str] = mapped_column(String, default=STATE_REQUESTED)
    method: Mapped[str] = mapped_column(String, default=METHOD_STRUCTURAL)

    #: What the agent produced. Bytes are not kept -- the document goes to the
    #: CRM's storage and a second copy here would be a second place a report
    #: narrative lives.
    file_name: Mapped[str | None] = mapped_column(String, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The CRM's own ids, once it has accepted the draft.
    crm_report_id: Mapped[str | None] = mapped_column(String, nullable=True)
    crm_document_id: Mapped[str | None] = mapped_column(String, nullable=True)

    #: How much the supervisor actually wrote. Kept after the narrative is
    #: cleared, because "was there anything to draft from" stays worth
    #: answering about a pass that happened months ago.
    observation_words: Mapped[int] = mapped_column(Integer, default=0)

    #: The supervisor's observations, section by section, while the pass is in
    #: flight. Cleared once the CRM has the draft -- see the module docstring
    #: on why they are here at all and why they do not stay.
    observations: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    #: What the draft was checked against: case reference, requester, service
    #: user. Cleared alongside the observations.
    source: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    #: What the agent could not confirm, as sent to the CRM. A list of
    #: `{kind, detail, excerpt}`. Kept because a gap the agent raised is
    #: something somebody may later ask it to account for, and the CRM's copy
    #: can be resolved and closed.
    gaps: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    #: Short category, never a response body or a credential -- the same rule
    #: `report_releases.last_error` follows in the CRM.
    last_error: Mapped[str | None] = mapped_column(String(80), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    drafted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def is_outstanding(self) -> bool:
        """Drafted and not delivered: the state a retry exists for."""
        return self.state == STATE_DRAFTED

    @property
    def holds_source_material(self) -> bool:
        """Whether this row still carries case narrative."""
        return bool(self.observations) or bool(self.source)

    def forget_source_material(self) -> None:
        """Drop the narrative once the CRM has the draft.

        Called only on a successful delivery. After that the CRM holds the
        document and the flags, so this copy earns nothing and is only a
        second place a report narrative can be read from.

        A failed delivery keeps its material deliberately: that is the one
        case a retry needs it for, and losing it would turn a transient CRM
        outage into a draft nobody can resend.
        """
        self.observations = None
        self.source = None

    def __repr__(self) -> str:
        return f"<ReportDraft {self.session_reference} {self.state}>"
