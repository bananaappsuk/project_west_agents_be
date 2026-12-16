"""Glue between one analyzed Recording row and the CRM's intake API (crm_client.py).

Called from pipeline.py right after a call's analysis succeeds. Never raises — a CRM
problem only ever costs this one row's crm_status/activity_ref, exactly like a failed
Agent Factory call only costs analysis_status (see pipeline.py's crash-safety notes).

POST /intake/activity is called once per recording, always — see
CRM_ACTIVITY_LOG_PROPOSAL.md for the agreed contract. It's not a replacement for
submit_referral/submit_communication; it's the cross-referencing record that a call
was handled at all, pointing at whichever of those also ran (or noting that neither
did, and why).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from . import crm_client
from .config import settings

log = logging.getLogger("voice_agent.crm_sync")

#: The only intents that must not be filed as a communication: the CRM refuses
#: the category outright and has a dedicated endpoint for them. Everything else
#: — CASE_COMMUNICATION, NONE, and anything unrecognised — goes to
#: /intake/communication, so no call is left unsent.
_CHANGE_REQUEST_INTENTS = {"RESCHEDULE", "CANCEL"}

#: `CommunicationCreate.summary` is `min_length=1` on the CRM's strict schema,
#: which is validated when a coordinator approves. A call whose analysis
#: produced no summary would otherwise be unapprovable, and the reviewer would
#: be the one to find out.
_NO_SUMMARY = "(no summary)"

#: What the Voice Agent heard about who was calling, forwarded so the CRM can
#: match the contact to a case. Sent as TOP-LEVEL keys, never inside
#: `source_payload`: the review screen hides `source_payload` from reviewers, so
#: a date of birth buried in it would be stored and never seen.
#:
#: The CRM's intake schemas are `extra="allow"` ("lax in, strict out"), so these
#: are kept on the proposal and shown to a coordinator without the CRM needing
#: to know about them; its strict schemas ignore unknown keys at approval, so
#: they cannot block one either.
_IDENTITY_FIELDS = (
    "caller_name_stated",
    "date_of_birth",
    "contact_number_stated",
    # Advisory, like the rest of this tuple: what the call sounded like, for a
    # coordinator to confirm. It rides here rather than in the CRM's own
    # `participant_email`, which is a validated `EmailStr` -- an address the
    # model assembled imperfectly would 422 the submission and lose the whole
    # call, and losing a call to save a field is the wrong trade. The CRM
    # reads this key when matching, so nothing is given up by keeping it here.
    "caller_email_stated",
    "mentioned_names",
    "mentioned_references",
)

# The CRM's actual enums (pw-crm-be app/core/enums.py: ReferralSource, ServiceType).
# The LLM is prompted to only pick from these, but a bad/edited value would 422 the
# whole referral if sent through unvalidated — better to drop it and let the CRM's
# own missing_fields tracking flag the gap than lose the referral outright.
_REFERRER_TYPES = {"SELF", "LOCAL_AUTHORITY", "CAFCASS", "SOLICITOR", "FAMILY_MEDIATION", "COURT", "OTHER"}
_SERVICE_TYPES = {
    "SUPERVISED_FAMILY_TIME", "SUPPORTED_FAMILY_TIME", "COMMUNITY_FAMILY_TIME",
    "VIRTUAL_FAMILY_TIME", "FAMILY_TIME_HANDOVER", "INDIRECT_FAMILY_TIME",
    "FAMILY_TIME_ASSESSMENT", "PROGRESS_REVIEW", "FAMILY_SUPPORT", "MENTORING",
    "PRE_VISIT_MEETING", "UNSPECIFIED",
}


def _submission_outcome(ack: dict, *, created_reference: str | None) -> tuple[str, str | None]:
    """What the CRM did with a submission, and what to point at afterwards.

    Three ack shapes, because this agent can outlive a CRM deploy and there is
    no version handshake between them:

      * `activity_ref` present, `applied` false -- staged, waiting on a
        coordinator. The review item is the only reference that exists yet.
      * `applied` true -- the CRM approved it as it arrived. Not something it
        does today, but reading the flag rather than assuming means an agent
        would report it honestly if it ever did.
      * no `activity_ref` at all -- a CRM from before the review gate, which
        created the record outright and returned its reference.

    That last case is the one worth the function. During a rollout the agents
    can go out before the CRM, and treating an old ack as "pending_approval"
    would file a referral that genuinely exists as waiting for an approval
    nobody will ever be asked for -- with no reference recorded to find it by.
    Silent, and only visible once somebody wonders why the queue never
    empties.
    """
    activity_ref = ack.get("activity_ref")
    if activity_ref is None:
        return "sent", created_reference
    if ack.get("applied"):
        return "sent", ack.get("applied_reference") or activity_ref
    return "pending_approval", activity_ref


#: How many candidate cases are kept from an ack. The CRM already caps its own
#: list; this is a second bound so a CRM that changed its mind cannot make this
#: agent store an unbounded list on every call.
_MAX_SUGGESTIONS = 5

#: The keys kept from each candidate. A whitelist, like `schemas._EXTRACTED_KEYS`
#: and `orchestration.SAFE_OUTPUT_KEYS`: the CRM is a separate system and a
#: field it adds later must not start being stored here without anyone deciding
#: that it should.
_SUGGESTION_KEYS = (
    "case_ref",
    "family_name",
    "primary_contact_name",
    "status",
    "confidence",
    "band",
    "reasons",
)


def _suggestions_of(ack: dict) -> list[dict]:
    """The CRM's case suggestions from a submission ack, made safe to store.

    Defensive about every level, because this is a different system's HTTP
    response and the agent must not fail a call over the shape of an advisory
    field: a non-list, a list of non-dicts, a missing key and an absent field
    all come back as [].

    `case_id` is deliberately not kept. It is the CRM's internal row id, it is
    not meaningful here, and the reference is what a person reads and what
    every other field on this row is keyed by.
    """
    raw = ack.get("match_suggestions")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw[:_MAX_SUGGESTIONS]:
        if not isinstance(item, dict) or not item.get("case_ref"):
            continue
        kept = {k: item[k] for k in _SUGGESTION_KEYS if item.get(k) not in (None, "", [])}
        if kept.get("case_ref"):
            out.append(kept)
    return out


def _children(value) -> list[dict]:
    """Children, with anything the CRM would refuse made safe.

    The CRM requires each child's `age` to be a non-empty string. A caller who
    never says how old their child is leaves the LLM with "", and the whole
    referral used to 422 at the CRM's door -- a real family lost over a field
    the caller was never asked. The CRM now holds such a referral for a
    coordinator to complete, but sending a value it has already told us is
    invalid is still wrong, so an unknown age says so in as many words.
    """
    out = []
    for child in value or []:
        if not isinstance(child, dict):
            continue
        name = (child.get("name") or "").strip()
        if not name:
            # A child with no name is nothing the CRM can hold or a
            # coordinator can act on.
            continue
        age = str(child.get("age") or "").strip()
        out.append({"name": name[:120], "age": (age or "unknown")[:20]})
    return out


def identity_of(analysis: dict) -> dict:
    """The identifiers heard on the call, with the empty ones left out.

    Public, and the single definition of "what the AI heard about who was
    calling": `orchestration` stores this on the recording and every branch
    below sends it to the CRM. One function, so what a coordinator reviews and
    what the Voice Agent's own screen shows can never drift apart.

    Empty fields are omitted rather than sent as "" or []: a reviewer should see
    the two or three fields that have something in them, not five rows of blanks
    among which the one real value is lost. An absent key and an empty one mean
    the same thing to the CRM, which stores the payload as JSON.

    Lists are copied and coerced to strings so a stray non-string from an
    upstream change cannot make the whole submission unserialisable — this
    builds an HTTP body, and the submission is worth more than the field.
    """
    out: dict = {}
    for field in _IDENTITY_FIELDS:
        value = analysis.get(field)
        if isinstance(value, (list, tuple)):
            # `v is not None` before str(): str(None) is "None", which is
            # truthy, and would put the word None in front of a coordinator as
            # though a caller had said it.
            items = [
                str(v).strip() for v in value if v is not None and str(v).strip()
            ]
            if items:
                out[field] = items
        elif isinstance(value, str) and value.strip():
            out[field] = value.strip()
    return out


#: A caller-ID "name" with no letters in it and this many digits is a phone
#: number, not a name. Seven is the shortest UK local number; below that a
#: string of digits is more likely a room or extension somebody genuinely
#: typed as their name, and guessing would be worse than leaving it.
_NUMBER_NAME_MIN_DIGITS = 7


def _is_a_number_not_a_name(value: str) -> bool:
    """Whether a caller-ID "name" is really just the number again.

    RingCentral supplies no CallerID name for the overwhelming majority of
    inbound calls -- 91 of 96 on this deployment -- and `bt_client` falls back
    to the number when it is missing. That fallback is right for a value that
    has to be *something*, but it means the CRM's "who was on this call" column
    shows a phone number for almost every call.
    """
    text = (value or "").strip()
    if not text or any(ch.isalpha() for ch in text):
        return False
    return sum(ch.isdigit() for ch in text) >= _NUMBER_NAME_MIN_DIGITS


def participant_name(caller: str, analysis: dict) -> str | None:
    """Who to show as the person on this call.

    The caller-ID name when there is a real one, otherwise the name the caller
    gave for themselves on the call, otherwise nothing.

    Deliberately not "prefer the spoken name": a caller-ID name comes from the
    phone network and the spoken one comes from a transcription of somebody
    saying it, so the network's wins whenever there is one. This only fills a
    gap that was previously filled with the number.

    Nothing is invented. A call where the phone system gave no name and the
    caller never said one returns None, and the CRM shows the number in the
    column that is actually for a number.
    """
    caller = (caller or "").strip()
    if caller and not _is_a_number_not_a_name(caller):
        return caller
    # Either the phone system gave a number where a name goes, or it gave
    # nothing at all. Both are the same gap, and the caller's own words are
    # the only thing available to fill it.
    stated = str(analysis.get("caller_name_stated") or "").strip()
    # The CRM's column is 150 characters; a longer value would be refused at
    # the door and lose the whole submission over a display field.
    return stated[:150] if stated else None


def suggested_case(suggestions: list[dict]) -> dict | None:
    """The CRM's best guess at this call's case, in the shape the row stores.

    The single definition of what a *suggested* `crm_case` looks like, so the
    screen that reads it and the code that writes it cannot drift -- the same
    reason `identity_of` is public.

    None when there is nothing to suggest, so an absent opinion and a weak one
    stay different things: the column being NULL means the CRM said nothing,
    not that it looked and shrugged.

    `status` is set here and nowhere else on this path, and it is always
    "suggested". A confirmation is written only by `api.crm_callback`, from a
    callback carrying a coordinator's decision, and nothing in this module can
    produce one.
    """
    if not suggestions:
        return None
    best, *rest = suggestions
    out = {
        "status": "suggested",
        "case_ref": best.get("case_ref"),
        "at": datetime.now(timezone.utc).isoformat(),
    }
    for key in ("family_name", "confidence", "band", "reasons"):
        if best.get(key) not in (None, "", []):
            out[key] = best[key]
    # The runners-up, deliberately kept. A coordinator reading "87% -- Okafor"
    # with no idea that "Okafor-Smith" scored 81 is being shown a decision
    # where there was a close call.
    if rest:
        out["alternatives"] = [
            {
                k: c[k]
                for k in ("case_ref", "family_name", "confidence", "band")
                if c.get(k) not in (None, "", [])
            }
            for c in rest
        ]
    return out


def _enum_or_none(value: str, allowed: set[str]) -> str | None:
    v = (value or "").strip().upper()
    return v if v in allowed else None


def _duration_seconds(duration: str) -> int | None:
    """Parses the stored "M:SS" (or "H:MM:SS") display string back to seconds."""
    if not duration:
        return None
    try:
        parts = [int(p) for p in duration.split(":")]
    except ValueError:
        return None
    seconds = 0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def crm_direction(direction: str | None) -> str | None:
    """The CRM's spelling of a stored call direction: INBOUND / OUTBOUND.

    `Recording.direction` holds "inbound" / "outbound" (or None). The CRM's
    enum is uppercase and refuses anything else at approval, so anything not
    recognised is None -- "not known" -- never a guess.
    """
    word = (direction or "").strip().upper()
    return word if word in ("INBOUND", "OUTBOUND") else None


def _source_payload(agent: str, recording_key: str) -> dict:
    """The sender's own context for a submission, which a reviewer never edits.

    `recording_key` is where this call's audio sits in the Backblaze bucket the
    Voice Agent and the CRM share. It goes here, and not among the top-level
    identity fields, for two reasons: it is infrastructure rather than anything
    a coordinator should be asked to check, and the CRM review screen hides
    `source_payload`, so an object key cannot end up on screen or in an edited
    payload.

    The CRM will not read a key that is outside the folder this agent writes to
    -- see pw-crm-be app/services/agent_link.py -- so a wrong value here fails
    closed, as "no recording", rather than reaching into the shared bucket.

    Omitted entirely when there is no archived audio, rather than sent as "":
    an absent key and an empty one mean the same thing, and the absent one
    cannot be mistaken for a key that failed to resolve.
    """
    payload = {"handled_by": agent}
    if recording_key:
        payload["recording_key"] = recording_key
    return payload


async def _log_activity(*, occurred_at: str, summary: str, outcome: str,
                         outcome_reference: str | None, case_ref: str | None,
                         caller: str | None, phone: str, duration: str, ext_id: str,
                         source_payload: dict | None = None,
                         call_direction: str | None = None) -> str | None:
    """POST /intake/activity — best-effort, never raises. Returns activity_ref or None.
    Called once per recording regardless of outcome (see module docstring)."""
    payload = {
        "agent": "VOICE_AGENT",
        "contact_channel": "CALL",
        "occurred_at": occurred_at,
        "summary": summary or "(no summary)",
        "outcome": outcome,
        "outcome_reference": outcome_reference,
        "case_ref": case_ref,
        # A name, or nothing. The caller-ID name where the phone system gave
        # one, otherwise the name the caller gave on the call -- see
        # `participant_name`. Never the number: that is what
        # `participant_phone` below is for, and a number in both columns is
        # how this row came to say a phone number under "who called".
        "participant_name": caller or None,
        "participant_phone": phone or None,
        "duration_seconds": _duration_seconds(duration),
        # INBOUND / OUTBOUND, or None when not known. The CRM stores it on the
        # review item, fills it in for a row that has none, and never
        # overwrites one already set. A CRM that predates the field ignores it.
        "call_direction": call_direction,
        "external_ref": ext_id,
        "source_payload": source_payload,
    }
    try:
        res = await crm_client.submit_activity(payload)
        return res.get("activity_ref")
    except Exception as exc:
        log.warning("activity log FAILED: recording ext_id=%s outcome=%s: %s", ext_id, outcome, exc)
        return None


async def after_call_analysis(
    recording_payload: dict,
    analysis: dict,
    *,
    recording_key: str = "",
    call_started_at: datetime | None = None,
    direction: str | None = None,
) -> tuple[str, str | None, str | None, list[dict]]:
    """Returns (crm_status, crm_reference, activity_ref, match_suggestions).

    `recording_key` is the object key of this call's archived audio, passed
    separately rather than on `recording_payload` because that dict is also
    what goes to the model, and a storage key is not something to put in a
    prompt.

    `call_started_at` is when the call actually began, and is passed the same
    way and for the same reason. Optional: a recording stored before the field
    existed has none, and so does a source that supplies no time, in which case
    `occurred_at` falls back to midnight on `call_date` exactly as it always
    did.

    `direction` is `Recording.direction` ("inbound" / "outbound" / None), also
    passed separately. It goes on the activity log as `call_direction` and,
    for a communication, as `direction`. None sends what was always sent: no
    `call_direction`, and INBOUND on a communication.

    `match_suggestions` is the CRM's answer to "which case was this probably
    about": candidate cases, best first, each with a confidence out of 100 and
    the reasons behind it. Empty whenever the CRM did not offer one, including
    every CRM old enough not to know the field -- it rides back on the
    submission ack, so an older CRM simply omits it and this reads `[]`.

    It is a *suggestion*. Nothing has been linked and no case has been
    confirmed; the confirmation, if a coordinator makes one, arrives later on
    the existing callback. Anything storing or displaying this has to keep the
    two apart -- see `models.Recording.crm_case`.

    crm_status is
    "none" | "pending_approval" | "sent" | "failed" — the submission outcome.
    activity_ref is the separate POST /intake/activity reference, set whenever
    CRM sync is enabled at all (independent of crm_status).

    "skipped" is no longer produced. Every analysed call is now submitted: a
    referral, a change request, or a communication. It remains in `CrmStatus`
    on both sides because rows written before this change still carry it.

    "none" survives for one case only — CRM sync switched off — which is the
    one circumstance in which nothing is sent on purpose.

    Takes a plain dict (the same one pipeline.py already carries around for the
    LLM call, plus ext_id/call_date) rather than the live `Recording` ORM row —
    deliberately: this makes HTTP calls to the CRM, and taking a dict instead
    of an attached ORM object means the caller can run it fully outside any open
    DB transaction/session (see pipeline.py's `_run`), never holding a pooled
    connection open for however long the CRM API takes to respond."""
    if not settings.crm_enabled:
        return "none", None, None, []

    # Which way the call went, in the CRM's spelling; None when not known.
    # Passed separately, like `call_started_at`, because `recording_payload`
    # is also what goes to the model.
    call_direction = crm_direction(direction)

    intent = analysis.get("intent") or "NONE"
    ext_id = recording_payload.get("ext_id")
    caller = recording_payload.get("caller")
    phone = recording_payload.get("phone")
    agent = recording_payload.get("agent")
    call_date = recording_payload.get("call_date")
    duration = recording_payload.get("duration")
    summary = analysis.get("summary") or ""

    # When the call happened, best source first.
    #
    # `call_started_at` is the real instant, now that the source's time of day
    # is no longer discarded at fetch. `call_date` is a date with no time, so
    # it can only say midnight -- an approximation, and the reason every call
    # used to appear in the CRM stamped 00:00. "Now" is the last resort and is
    # the worst of the three: it is why a handful of calls reached the CRM
    # dated the day they were submitted rather than the day they happened, on
    # rows whose `call_date` was still blank at that moment. It stays only
    # because `occurred_at` is required by the CRM's schema and a null would be
    # rejected outright.
    if call_started_at is not None:
        occurred_at = call_started_at.isoformat()
    elif call_date:
        occurred_at = f"{call_date}T00:00:00Z"
    else:
        occurred_at = datetime.now(timezone.utc).isoformat()

    # Who to put in the CRM's "who was on this call" column. Worked out once,
    # so the acting submission and the activity log cannot disagree about it.
    display_name = participant_name(caller, analysis)

    outcome = "NO_ACTION"
    outcome_reference: str | None = None
    case_ref: str | None = None
    crm_status, crm_reference = "none", None
    # Which case the CRM thinks this call was about. Filled from whichever
    # submission ack comes back; stays empty if the CRM offered nothing, or is
    # old enough not to know the field.
    suggestions: list[dict] = []

    try:
        if intent == "REFERRAL":
            payload = {
                "channel": "VOICE_AGENT",
                "idempotency_key": ext_id,
                "referrer_name": analysis.get("referrer_name") or caller,
                "referrer_phone": phone,
                "referrer_type": _enum_or_none(analysis.get("referrer_type") or "SELF", _REFERRER_TYPES) or "SELF",
                "service_requested": _enum_or_none(analysis.get("service_requested") or "", _SERVICE_TYPES),
                "help_needed": analysis.get("help_needed") or summary or "Referral request",
                # children is a plain (non-nullable) list on the CRM's schema — an empty
                # list is the correct "none" value, never a JSON null. Ages the
                # caller never gave are filled in rather than sent blank; see
                # _children above.
                "children": _children(analysis.get("children")),
                "child_lives_with": analysis.get("child_lives_with") or None,
                "requesting_adult_name": analysis.get("requesting_adult_name") or None,
                "relationship_to_child": analysis.get("relationship_to_child") or None,
                "source_payload": {
                    "call_ext_id": ext_id,
                    **_source_payload(agent, recording_key),
                },
                **identity_of(analysis),
            }
            res = await crm_client.submit_referral(payload)
            suggestions = _suggestions_of(res)
            # Normally the CRM is holding this for a coordinator and has
            # created no referral, so the review item is the only reference
            # there is. `reference` covers a CRM from before the gate.
            crm_status, crm_reference = _submission_outcome(
                res, created_reference=res.get("reference")
            )
            outcome, outcome_reference = "REFERRAL_CREATED", crm_reference

        elif intent in _CHANGE_REQUEST_INTENTS:
            # A session/booking change goes through /intake/change-request and only
            # that endpoint — /intake/communication 422s on request_type/
            # meeting_reference/etc., and refuses category CHANGE_OR_CANCEL_SESSION/
            # CANCELLATION outright (CRM Integration Guide v2 §4/§5, rule 2).
            #
            # It used to be sent only when BOTH a case and a session reference had
            # been heard, and dropped otherwise. Both are optional on the CRM's
            # intake schema, and a change request with neither still reaches a
            # coordinator who can supply them — whereas a dropped one reaches
            # nobody. A family asking to move a session is the last contact that
            # should go unanswered because they did not quote a reference.
            case_ref = analysis.get("case_ref") or None
            payload = {
                "case_ref": case_ref,
                "meeting_reference": analysis.get("meeting_reference") or None,
                "request_type": intent,
                "channel": "CALL",
                "occurred_at": occurred_at,
                "summary": summary or _NO_SUMMARY,
                "participant_name": caller,
                "participant_address": phone,
                "duration_seconds": _duration_seconds(duration),
                "external_ref": ext_id,
                "source_payload": _source_payload(agent, recording_key),
                **identity_of(analysis),
            }
            if analysis.get("preferred_start_at"):
                payload["preferred_start_at"] = analysis["preferred_start_at"]
            res = await crm_client.submit_change_request(payload)
            suggestions = _suggestions_of(res)
            crm_status, crm_reference = _submission_outcome(
                res, created_reference=case_ref
            )
            outcome = "CHANGE_REQUEST_RAISED"
            outcome_reference = crm_reference

        else:
            # Everything else — CASE_COMMUNICATION, NONE, and any intent this
            # agent does not recognise — is filed as a communication for review.
            #
            # Two rules used to drop calls here: no case reference meant nothing
            # was sent, and intent NONE never reached the CRM at all. Together
            # they accounted for most of the calls that vanished. Neither was a
            # CRM requirement: `case_ref` is optional on its intake schema, and
            # /intake/communication deliberately does not resolve it, because "a
            # wrong reference should be something the reviewer sees and corrects,
            # not a 404 at three in the morning that loses the contact".
            #
            # So the judgement about whether a call belongs to a case now belongs
            # to a coordinator, which is the only place it can be made: the agent
            # cannot search the CRM, and a call it could not match is exactly the
            # one a person needs to see.
            case_ref = analysis.get("case_ref") or None
            payload = {
                "case_ref": case_ref,
                "channel": "CALL",
                # What the phone system said, where known. Unknown stays
                # INBOUND, which is what every call was sent as before.
                "direction": call_direction or "INBOUND",
                # EXISTING_CASE is a claim about the call, so it is only made for
                # a call that was read as being about a case. Anything else is
                # GENERAL — honestly unclassified, rather than asserted to belong
                # to a case nobody has identified.
                "category": "EXISTING_CASE" if intent == "CASE_COMMUNICATION" else "GENERAL",
                "occurred_at": occurred_at,
                # The CRM's strict schema requires a non-empty summary at
                # approval. An analysis that produced none would otherwise fail
                # in front of the reviewer rather than here.
                "summary": summary or _NO_SUMMARY,
                "duration_seconds": _duration_seconds(duration),
                # The name, not the number. A call filed against a case shows
                # this as the person who rang, and for most calls the phone
                # system gives no name, so `caller` was the number -- see
                # `participant_name`. The number is still sent, in
                # `participant_address`, which is the field for it.
                "participant_name": display_name,
                "participant_address": phone,
                "external_ref": ext_id,
                "source_payload": _source_payload(agent, recording_key),
                **identity_of(analysis),
            }
            res = await crm_client.submit_communication(payload)
            suggestions = _suggestions_of(res)
            crm_status, crm_reference = _submission_outcome(
                res, created_reference=case_ref
            )
            outcome, outcome_reference = "COMMUNICATION_LOGGED", crm_reference
    except Exception as exc:
        log.warning("CRM submission failed: recording ext_id=%s intent=%s: %s", ext_id, intent, exc)
        crm_status = "failed"
        # Per CRM_ACTIVITY_LOG_PROPOSAL.md §6.4: the CRM's outcome enum has no
        # FAILED value, and we agreed not to report failures through to them at
        # all (crm_status="failed" is visible on our own side only) — so this
        # still logs an activity row, just as NO_ACTION, not a made-up value.
        outcome, outcome_reference, case_ref = "NO_ACTION", None, None

    activity_ref = await _log_activity(
        occurred_at=occurred_at, summary=summary, outcome=outcome,
        outcome_reference=outcome_reference, case_ref=case_ref,
        caller=display_name, phone=phone, duration=duration, ext_id=ext_id,
        source_payload=_source_payload(agent, recording_key),
        call_direction=call_direction,
    )
    return crm_status, crm_reference, activity_ref, suggestions
