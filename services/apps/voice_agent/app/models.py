from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _id() -> str:
    return str(uuid.uuid4())


#: The values `Recording.direction` may hold. Anything else is stored as NULL.
DIRECTIONS = ("inbound", "outbound")


def normalize_direction(value: object) -> str | None:
    """'inbound' / 'outbound' from whatever the source or a form supplied.

    RingCentral sends "Inbound" / "Outbound"; the upload form sends the
    lowercase words. Anything else -- missing, blank, or a value we do not
    recognise -- is None, which the UI shows as "direction unknown" rather than
    guessing.
    """
    if not isinstance(value, str):
        return None
    word = value.strip().lower()
    return word if word in DIRECTIONS else None


#: `Recording.agent` for a file somebody uploaded, whose `caller` is its filename.
UPLOADED_AGENT = "Uploaded"


class Recording(Base):
    __tablename__ = "recordings"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_id)
    ext_id: Mapped[str] = mapped_column(String)  # BT Cloud recording id / S3 object key — dedup key within an org
    # Which connector this specific recording came from — "bt_cloud" | "s3". Recorded
    # at fetch time (not read from the org's *current* settings) so playback knows
    # whether real audio is even fetchable, regardless of what the org is on now.
    source_type: Mapped[str] = mapped_column(String, default="bt_cloud")
    # User-facing display name, distinct from `caller` (a real call's caller ID is
    # not something the user should be renaming). Set at upload time (defaults to
    # the file name minus its extension) and editable afterward from the detail
    # page. Falls back to `caller` in the UI when unset — see serialize_recording.
    label: Mapped[str | None] = mapped_column(String, nullable=True)
    caller: Mapped[str] = mapped_column(String, default="")
    phone: Mapped[str] = mapped_column(String, default="")
    agent: Mapped[str] = mapped_column(String, default="")
    #: Whether the call came in or went out: "inbound" | "outbound".
    #:
    #: RingCentral sends it on every call; it used to be read only to decide
    #: which party is the caller and then dropped. NULL means not known -- an
    #: upload where nobody chose, an S3-sourced call, or a call synced before
    #: this column existed (see migrate_add_direction.sql and
    #: backfill_call_direction.py).
    direction: Mapped[str | None] = mapped_column(String, nullable=True)
    call_date: Mapped[str] = mapped_column(String, default="")   # YYYY-MM-DD (frontend renders as-is)
    #: When the call actually began, to the second.
    #:
    #: `call_date` above is a date with no time of day, because that is the
    #: shape the voice UI renders verbatim. The source has always sent a full
    #: instant and it was being discarded, which is why every call reached the
    #: CRM stamped midnight -- `occurred_at` had to be guessed as
    #: "{call_date}T00:00:00Z".
    #:
    #: Added alongside `call_date` rather than replacing it: changing that
    #: column's shape would change what the UI displays, and the two answer
    #: different questions. Nullable, because a source may not supply a time
    #: and because every row predating this column has none -- readers fall
    #: back to the old midnight approximation when it is absent.
    call_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    duration: Mapped[str] = mapped_column(String, default="")    # "M:SS"
    transcript: Mapped[str] = mapped_column(Text, default="")
    # BT Cloud recording content URL, captured at fetch time — lets GET /recordings/{id}/audio
    # re-fetch the audio on demand (with a fresh/cached token) without ever storing the bytes.
    # Null for S3/upload sources (their `ext_id` already doubles as the storage key) and for
    # recordings synced before this column existed.
    content_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Object key of this call's audio in the archive bucket, set when the audio
    # was kept rather than discarded (see app/archive.py). NULL means there is
    # no stored copy -- archiving was off, the upload failed, or the call
    # predates it -- and playback then falls back to re-fetching from the
    # source, exactly as it did before the archive existed. Independent of
    # `source_type`: a RingCentral call keeps source_type="bt_cloud" whether or
    # not a copy of its audio also sits in the bucket.
    audio_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The transcript split by speaker: [{speaker, role, start, end, text}, ...].
    # Display only. `transcript` stays the record -- these segments come from a
    # second pass and exist to make a call readable, not to restate it. NULL for
    # calls transcribed before speaker labelling, or where it failed.
    transcript_segments: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # AI fields (filled by the Agent Factory voice agent)
    summary: Mapped[str] = mapped_column(Text, default="")
    # One code from the controlled PW taxonomy (agent_factory/app/taxonomy.py,
    # mirroring Reference 1 of the capability brief) — the same vocabulary email
    # uses, so a call about a referral classifies identically to an email about one.
    category: Mapped[str] = mapped_column(String, default="unclassified")
    # Cross-cutting flags from the same taxonomy — a separate axis from `category`.
    flags: Mapped[list[str]] = mapped_column(
        ARRAY(String), default=list, server_default=text("'{}'::varchar[]")
    )
    # The queue this call was routed to (taxonomy.Queue). Stored, not derived on
    # read, so re-tuning the routing table cannot rewrite where past items went.
    route: Mapped[str] = mapped_column(String, default="", server_default="")
    priority: Mapped[str] = mapped_column(String, default="Medium")     # High | Medium | Low
    # Safeguarding / escalation risk — not the churn risk of the template this
    # service started from; PW is a charity, not a subscription business.
    risk: Mapped[str] = mapped_column(String, default="Low")            # High | Medium | Low
    sentiment: Mapped[str] = mapped_column(String, default="Neutral")   # Positive | Neutral | Negative
    needs_reply: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_reply: Mapped[str] = mapped_column(Text, default="")
    reply_status: Mapped[str] = mapped_column(String, default="none")   # none|pending|edited|approved|sent|rejected
    analysis_status: Mapped[str] = mapped_column(String, default="pending")  # pending|done|failed
    # What the AI decided this call was asking for — independent of `category`
    # (a generic triage label). Drives crm_sync.py's branching; persisted here
    # (mirroring mail_agent's Email.intent) so the UI can show *why* crm_status
    # is what it is, not just the bare outcome.
    intent: Mapped[str] = mapped_column(String, default="NONE")  # NONE|REFERRAL|CASE_COMMUNICATION|RESCHEDULE|CANCEL
    # Who the caller said they were: the identifiers the AI heard in the words,
    # as `{caller_name_stated, date_of_birth, contact_number_stated,
    # mentioned_names, mentioned_references}`. Empty fields are omitted, so an
    # unidentified call stores `{}` rather than a row of blanks, and a call
    # analysed before this existed stays NULL.
    #
    # These are extracted for every call and sent to the CRM, which is what
    # lets a coordinator recognise a family who never quoted a case number.
    # Kept here as well so the Voice Agent can show what it heard without
    # asking the CRM, and so re-reading a call does not mean re-running the AI.
    #
    # Held as JSON rather than columns because it is evidence, not record: this
    # is what a transcript suggested, for a person to confirm. Nothing queries
    # or joins on it, and the shape follows the prompt, which will change.
    #
    # NOT serialised into workflow output -- `orchestration.safe_output` is a
    # whitelist, and a child's name must not reach the run audit trail.
    extracted: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # What either side said they would do on this call, as a list:
    #
    #   [{"what": "...", "owner": "US"|"THEM"|"UNCLEAR", "owner_name": "...",
    #     "due": "YYYY-MM-DD"|"", "quote": "..."}]
    #
    # A separate column from `extracted` rather than another key inside it, and
    # the separation is load-bearing. `extracted` is written from
    # `crm_sync.identity_of`, which is also the identity payload the CRM matches
    # a case on; a commitment is not an identifier and must not arrive there as
    # one. Keeping them apart means neither can be widened into the other by
    # accident.
    #
    # JSON for the same reason as `extracted`: evidence, not record. Nothing
    # queries or joins on it yet. When the daily review does -- it is the point
    # of extracting these -- what it will need is an open-obligation index, and
    # whether that lives here or in the CRM's own work items is an open question
    # with the CRM team (see CASE_MANAGEMENT_DEFERRED_AND_BLOCKERS.md). A column
    # that nothing joins on is the cheapest thing to move when that is settled.
    #
    # `quote` is carried for every entry and is not decoration: it is the words
    # the promise came from, and the only way a reader can tell a real
    # undertaking from a model's inference about one. See `_tidy_commitments`
    # in the agent factory, which drops any entry whose quote it cannot find.
    #
    # NULL means a call analysed before this existed. `[]` means analysed and
    # nothing was promised, which is the ordinary answer for most calls.
    #
    # NOT serialised into workflow output, exactly as `extracted` is not: a
    # commitment quotes what was said, so it carries the same names.
    commitments: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Which proposal kinds have already been raised to the CRM for this row,
    # keyed by kind: {"CALL_FOLLOW_UP": "<iso>", "CASE_MATCH": "<iso>"}.
    #
    # A duplicate guard. POST /intake/proposal does not deduplicate, and
    # re-analysis is routine -- the `crm_case` guard a few lines down says so
    # itself -- so without this, re-running the backlog raises every open
    # commitment and every unresolved match again. See app/proposal_log.py.
    #
    # NULL means nothing has been raised, which is also what every row written
    # before this column existed means, and that reading is honest: those rows
    # pre-date proposals being raised at all.
    proposals_raised: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # CRM intake (pw-crm-be) outcome for this call's detected intent, if any.
    # none|pending_approval|sent|rejected|skipped|failed
    #   pending_approval -- the CRM is holding it for a coordinator
    #   sent             -- a coordinator approved it and the record exists
    #   rejected         -- a coordinator declined it; nothing was created
    # What the CRM says this call is about, case-wise. Two distinct things in
    # one column, told apart by `status`:
    #
    #   {"status": "suggested", "case_ref": ..., "confidence": 87,
    #    "band": "likely", "reasons": [...], "alternatives": [...],
    #    "at": "..."}
    #       -- the CRM's own arithmetic, returned on the submission ack. A
    #          guess. Nothing has been linked and nobody has looked at it.
    #
    #   {"status": "confirmed", "case_ref": ..., "at": "..."}
    #       -- a coordinator approved this call against that case. A fact,
    #          arriving on the CRM callback.
    #
    # Kept in one column precisely so the two cannot be displayed as the same
    # thing: anything reading it has to look at `status` to say anything at
    # all. A confirmed value is never overwritten by a later suggestion --
    # see `api.crm_callback` and `pipeline`.
    #
    # NULL means the CRM has said nothing about this call.
    crm_case: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    crm_status: Mapped[str] = mapped_column(String, default="none")
    crm_reference: Mapped[str | None] = mapped_column(String, nullable=True)  # PW-R-... referral ref, or the case_ref
    # POST /intake/activity's own reference (e.g. "PW-A-2026-0009") — a separate
    # cross-referencing log entry sent for every call regardless of crm_status,
    # not to be confused with crm_reference (the referral/case outcome, if any).
    activity_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    # new = latest cron extraction; old = swept by a later run
    status: Mapped[str] = mapped_column(String, default="new", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint("ext_id", name="uq_recording_ext"),
        # Declared here as well as in migrate_add_taxonomy_columns.sql. The
        # migration alters a database that already exists; this is what a database
        # created from scratch by `create_all` gets. Without it the two diverge --
        # which is exactly what happened when the voice service was pointed at a
        # fresh database and came up with no index on either taxonomy column.
        #
        # Both are queried on every alerts request (route) and whenever an item is
        # filtered by a cross-cutting flag.
        Index("ix_recordings_route", "route"),
        Index("ix_recordings_flags", "flags", postgresql_using="gin"),
    )


class Notification(Base):
    __tablename__ = "voice_notifications"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_id)
    text: Mapped[str] = mapped_column(Text, default="")
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentRun(Base):
    __tablename__ = "voice_agent_runs"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_id)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    fetched: Mapped[int] = mapped_column(Integer, default=0)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    high_risk: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String, default="success")  # running|success|partial|failed
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)  # set when status="failed"


class InternalNote(Base):
    """Staff's own discussion about one call, typed or dictated.

    Not the AI's work and not the caller's words: this is what Project West
    staff said to each other about a call. It is deliberately a separate table
    from `recordings` rather than more columns on it, for three reasons:

      * `pipeline.backfill_audio` and `pipeline.reprocess_analysis` both select
        over `Recording` looking for rows with something missing. A note column
        on that table would sit in the path of two jobs that have nothing to do
        with notes.
      * `schemas.serialize_recording` is the shape the frontend is typed
        against; leaving it untouched means the recordings list and detail
        responses are byte-for-byte what they were.
      * a note has its own lifecycle (edited repeatedly, re-recorded) that has
        no bearing on the call record.

    The `voice_` prefix is NOT cosmetic. This service shares one Postgres
    database with the mail agent -- which is why `voice_notifications` and
    `voice_agent_runs` are named as they are, the mail agent already owning
    `agent_runs`. An unprefixed `internal_notes` would be a table sitting in a
    database another service also builds into.
    """

    __tablename__ = "voice_internal_notes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_id)
    #: One note per call. Unique rather than indexed-and-hoped: two rows for one
    #: recording would mean two sets of notes, and whichever was read first wins.
    recording_id: Mapped[str] = mapped_column(
        ForeignKey("recordings.id", ondelete="CASCADE"), unique=True, index=True
    )

    #: The written notes. The single text field the UI edits, whether the words
    #: were typed or came back from a transcription -- which is the whole point
    #: of the feature: a dictated note and a typed one are the same thing once
    #: they are text.
    body: Mapped[str] = mapped_column(Text, default="", server_default="")

    #: Object key of the take currently attached, or NULL when there is none --
    #: either nothing was ever recorded, or somebody removed it.
    #:
    #: Removing a recording clears THIS and nothing else. The object itself is
    #: never deleted: this service has no delete capability against the bucket
    #: at all (there is no `delete_object` call anywhere in it), and the bucket
    #: is shared with the CRM's case documents, referral attachments and
    #: submitted reports. Not having that power is a safety property worth
    #: keeping, so "remove" means "forget", and a removal is recoverable.
    audio_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    audio_content_type: Mapped[str | None] = mapped_column(String, nullable=True)

    #: Every earlier take's key, oldest first. Never cleared.
    #:
    #: Uploads overwrite silently, so a re-record that reused a key would
    #: destroy the previous take's bytes. Each take therefore gets its own
    #: name, and this is the ledger: `past_audio_keys` plus `audio_key` is
    #: every object this feature has ever written for this call, so none of
    #: them can become an orphan nobody can account for.
    past_audio_keys: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    #: How many takes have EVER been recorded here. Only ever increments --
    #: never recomputed from the lists above, because removing a take must not
    #: let the next one reuse a name a previous take already used.
    take_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    #: The `sub` of whoever last saved. A user id, never a name or an email.
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)

    # ── telling the CRM ──────────────────────────────────────────────────
    #
    #: Whether what is on this row has reached the CRM yet.
    #:
    #: An explicit flag rather than comparing `updated_at` against a
    #: last-synced timestamp, because recording a successful sync is itself an
    #: UPDATE and would bump `updated_at` -- leaving the row permanently
    #: "newer than its last sync" and pushing for ever. The flag is read, the
    #: timestamps are not, so writing one cannot invalidate the other.
    crm_dirty: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )
    #: When the CRM last accepted it. Null means it has never arrived there --
    #: which is every row on a deployment with the integration off.
    crm_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The CRM has told us a coordinator decided this contact, so it no longer
    #: accepts changes to the note.
    #:
    #: Set from the CRM's own answer rather than guessed from anything here:
    #: this service cannot see a review status, and inferring one would be a
    #: second, wronger copy of the CRM's rule. Once set, pushing stops and the
    #: screen says so -- a person editing a note that is no longer syncing
    #: should be told, not left to assume.
    crm_locked: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false")
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
