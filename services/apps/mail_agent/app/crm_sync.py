"""Glue between one analyzed Email row and the CRM's intake API (crm_client.py).

Called from pipeline.py right after an email's analysis succeeds, and from
api.retry_summary when a previously-failed/skipped row is retried. Never raises —
a CRM problem only ever costs this one row's crm_status/activity_ref, exactly like
a failed Agent Factory call only costs summary_status (see pipeline.py's
crash-safety notes).

POST /intake/activity is called once per email, always — see
CRM_ACTIVITY_LOG_PROPOSAL.md for the agreed contract. It's not a replacement for
submit_referral/submit_communication; it's the cross-referencing record that a
contact was handled at all, pointing at whichever of those also ran (or noting
that neither did, and why).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
import re
from datetime import datetime, timezone

from . import case_review, commitments, crm_client, proposal_log
from .config import settings

log = logging.getLogger("mail_agent.crm_sync")

# Any intent other than these two is either "NONE" (nothing to forward) or an
# already-handled REFERRAL.
_COMMUNICATION_INTENTS = {"CASE_COMMUNICATION", "RESCHEDULE", "CANCEL"}

#: `CommunicationCreate.summary` is `min_length=1` on the CRM's strict schema,
#: which is validated when a coordinator approves. An email whose analysis
#: produced no summary would otherwise be unapprovable, and the reviewer would
#: be the one to find out.
_NO_SUMMARY = "(no summary)"

#: What the Mail Agent read about who wrote in, forwarded so the CRM can match
#: the sender to a case. Sent as TOP-LEVEL keys, never inside `source_payload`:
#: the review screen hides `source_payload` from reviewers, so a date of birth
#: buried in it would be stored and never seen.
#:
#: Identical to the voice agent's tuple of the same name, and that is a
#: requirement rather than a coincidence -- the CRM matches on these exact key
#: names, so a name chosen to read better for email would be carried all the way
#: there and silently ignored. `agent_factory.llm.WriterIdentity` says the same
#: thing from the other end.
_IDENTITY_FIELDS = (
    "caller_name_stated",
    "date_of_birth",
    "contact_number_stated",
    "caller_email_stated",
    "mentioned_names",
    "mentioned_references",
)

#: How many candidate cases are kept from an ack. The CRM already caps its own
#: list; this is a second bound so a CRM that changed its mind cannot make this
#: agent store an unbounded list on every email.
_MAX_SUGGESTIONS = 5

#: The keys kept from each candidate. A whitelist: the CRM is a separate system
#: and a field it adds later must not start being stored here without anyone
#: deciding that it should.
#:
#: `case_id` is deliberately not kept. It is the CRM's internal row id, it is not
#: meaningful on a mere suggestion, and the reference is what a person reads.
_SUGGESTION_KEYS = (
    "case_ref",
    "family_name",
    "primary_contact_name",
    "status",
    "confidence",
    "band",
    "reasons",
)


def identity_of(analysis: dict) -> dict:
    """The identifiers read off the email, with the empty ones left out.

    Public, and the single definition of "what the AI read about who wrote in":
    every branch below sends it to the CRM. One function, so what a coordinator
    reviews and what the Mail Agent's own screen shows can never drift apart.

    Empty fields are omitted rather than sent as "" or []: a reviewer should see
    the two or three fields that have something in them, not six rows of blanks
    among which the one real value is lost. An absent key and an empty one mean
    the same thing to the CRM, which stores the payload as JSON.

    Lists are copied and coerced to strings so a stray non-string from an
    upstream change cannot make the whole submission unserialisable -- this
    builds an HTTP body, and the submission is worth more than the field.
    """
    out: dict = {}
    for field in _IDENTITY_FIELDS:
        value = analysis.get(field)
        if isinstance(value, (list, tuple)):
            # `v is not None` before str(): str(None) is "None", which is truthy,
            # and would put the word None in front of a coordinator as though a
            # sender had written it.
            items = [
                str(v).strip() for v in value if v is not None and str(v).strip()
            ]
            if items:
                out[field] = items
        elif isinstance(value, str) and value.strip():
            out[field] = value.strip()
    return out


def _suggestions_of(ack: dict) -> list[dict]:
    """The CRM's case suggestions from a submission ack, made safe to store.

    Defensive about every level, because this is a different system's HTTP
    response and the agent must not fail an email over the shape of an advisory
    field: a non-list, a list of non-dicts, a missing key and an absent field
    all come back as [].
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


def suggested_case(suggestions: list[dict]) -> dict | None:
    """The CRM's best guess at this email's case, in the shape the row stores.

    The single definition of what a *suggested* `crm_case` looks like, so the
    screen that reads it and the code that writes it cannot drift.

    None when there is nothing to suggest, so an absent opinion and a weak one
    stay different things: the column being NULL means the CRM said nothing, not
    that it looked and shrugged.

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
    # with no idea that "Okafor-Smith" scored 81 is being shown a decision where
    # there was a close call.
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


#: The CRM's controlled safeguarding vocabulary (their enums; mirrored in
#: agent_factory's prompt). A value outside this set is a 422 that loses the whole
#: referral, so anything unrecognised is dropped and the rest still goes.
_SAFEGUARDING_FLAGS = {
    "domestic_abuse", "child_abuse_neglect", "substance_misuse", "mental_health",
    "abduction_risk", "violence_or_aggression", "relevant_convictions",
}

#: A referral reference the CRM has already issued, quoted back at us in a reply —
#: a family returning a completed Part 2, or a bounce for mail the CRM sent them.
_REFERRAL_REF_RE = re.compile(r"\bPW-R-\d{4}-\d{3,}\b", re.IGNORECASE)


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


def _children(value) -> list[dict]:
    """Children, with anything the CRM would refuse made safe.

    The CRM requires each child's `age` to be a non-empty string. An email
    that never mentions ages leaves the LLM with "", and the whole referral
    used to 422 at the CRM's door -- a real family lost over a field nobody
    was asked for. The CRM now holds such a referral for a coordinator to
    complete, but sending a value it has already told us is invalid is still
    wrong, so an unknown age says so in as many words.
    """
    out = []
    for child in value or []:
        if not isinstance(child, dict):
            continue
        name = (child.get("name") or "").strip()
        if not name:
            continue
        age = str(child.get("age") or "").strip()
        out.append({"name": name[:120], "age": (age or "unknown")[:20]})
    return out


def _enum_or_none(value: str, allowed: set[str]) -> str | None:
    v = (value or "").strip().upper()
    return v if v in allowed else None


def _safeguarding_flags(values: list[str] | None) -> list[str]:
    """Normalise to the CRM's vocabulary, dropping anything it would reject.

    Their parser forgives casing and separators ("Domestic Abuse", "domestic-abuse"),
    so normalise here rather than relying on it. An unknown value is dropped rather
    than passed through: one bad entry 422s the entire referral, and losing a
    referral is worse than losing one flag off it.

    Deduplicated and ordered so the same email always produces the same payload.
    """
    out: set[str] = set()
    for v in values or []:
        norm = (v or "").strip().lower().replace("-", "_").replace(" ", "_")
        if norm in _SAFEGUARDING_FLAGS:
            out.add(norm)
    return sorted(out)


def _safeguarding_fields(analysis: dict) -> dict:
    """What tells the CRM a contact may concern somebody's safety.

    Sent on messages and change requests as well as referrals, so the CRM can
    alert the office on arrival instead of when somebody reaches the item.
    Empty when there is no concern, which leaves those payloads as they were.
    """
    flags = _safeguarding_flags(analysis.get("safeguarding_flags"))
    if not (
        flags
        or analysis.get("safeguarding_indicator")
        or "safeguarding_indicator" in (analysis.get("flags") or [])
    ):
        return {}
    return {"safeguarding_concern": True, "safeguarding_flags": flags}


def _referral_ref_in(*texts: str | None) -> str | None:
    """The PW-R- reference an email quotes back, if any.

    Carried on the activity log as `outcome_reference` so a completed Part 2 form or
    a delivery failure reaches a coordinator attached to the referral it concerns,
    rather than as an unlinked note. The CRM has no endpoint for either yet; this is
    the shape they asked for in the meantime.
    """
    for t in texts:
        m = _REFERRAL_REF_RE.search(t or "")
        if m:
            return m.group(0).upper()
    return None


def _idempotency_key(uid: str) -> str:
    """A 64-character key derived from the Graph message id.

    The CRM's `idempotency_key` is capped at 120 characters and a Graph message id
    is 152, which rejected every referral we ever sent with a 422 while the same
    string passed as `external_ref` (capped at 160). That asymmetry is the whole
    reason activity rows arrived and referrals did not.

    Hashed rather than truncated, on the CRM's own advice and for a reason worth
    recording: a Graph id leads with the mailbox and folder and carries the
    message's own bytes at the END, so two messages in one mailbox share a long
    prefix. A clipped key could collide, and the CRM has a unique index on
    (source_system, idempotency_key) — the second referral would be read as a
    replay of the first and handed back the first one's reference. A 201, no
    error, and a real referral silently lost. Far worse than the 422.

    SHA-256 of the full id is deterministic, so a retry of the same email produces
    the same key and still dedupes, and collisions are not a practical concern.
    """
    return hashlib.sha256((uid or "").encode("utf-8")).hexdigest()


async def _upload_attachments(attachments: list[dict]) -> list[dict]:
    out = []
    for a in attachments or []:
        try:
            res = await crm_client.upload_attachment(a["filename"], a["data"], a.get("content_type") or "application/octet-stream")
            out.append(res)
        except Exception as exc:
            log.warning("attachment upload failed, skipping: %s (%s)", a.get("filename"), exc)
    return out


async def _log_activity(*, occurred_at: str, summary: str, outcome: str,
                         outcome_reference: str | None, case_ref: str | None,
                         sender: str, from_email: str, uid: str) -> str | None:
    """POST /intake/activity — best-effort, never raises. Returns activity_ref or None.
    Called once per email regardless of outcome (see module docstring)."""
    payload = {
        "agent": "EMAIL_AGENT",
        "contact_channel": "EMAIL",
        "occurred_at": occurred_at,
        "summary": summary or "(no summary)",
        "outcome": outcome,
        "outcome_reference": outcome_reference,
        "case_ref": case_ref,
        # Real sender name/address only — never a phone-shaped placeholder from a
        # different channel (the CRM team flagged exactly this mistake while
        # testing their own example payloads; this is the email side, no phone).
        "participant_name": sender or None,
        "participant_email": from_email or None,
        "external_ref": uid,
    }
    try:
        res = await crm_client.submit_activity(payload)
        return res.get("activity_ref")
    except Exception as exc:
        log.warning("activity log FAILED: email uid=%s outcome=%s: %s", uid, outcome, exc)
        return None


#: What an agent may put to a coordinator, in the CRM's own spelling.
#:
#: The CRM's `MACHINE_PROPOSAL_KINDS` permits three kinds from a machine
#: client, and this is the one that fits a promise made in correspondence.
#: Its name says "call" because the voice agent was the first thing expected
#: to raise one; the kind is about the follow-up, not the channel, and the
#: mail agent raises the same kind for the same reason.
FOLLOW_UP_KIND = "CALL_FOLLOW_UP"

#: The CRM caps a proposal summary at 255 characters and refuses a longer one
#: with a 422. `commitments` already bounds `what` to 200, so this is a second
#: belt rather than the only one -- but trimming here means a long promise
#: reaches a coordinator as a readable row instead of not reaching them.
_SUMMARY_MAX = 255

#: Said when no date could be resolved from the words.
#:
#: This is the measured weakness of commitment extraction showing itself
#: honestly rather than being papered over. A date the model could not read is
#: left blank by `_tidy_commitments` on purpose -- blank is recoverable, wrong
#: is not -- and the person who can actually supply it is the coordinator
#: reading this proposal. They can only do that if they are told.
_NO_DUE_DATE = (
    "No due date could be read from what was written, so this one has none. "
    "Set a date when accepting if the promise had a deadline."
)


def follow_up_proposals(analysis: dict, *, activity_ref: str | None) -> list[dict]:
    """One proposal per promise *we* made in this email, ready to POST.

    Pure, and separate from the sending for the usual reason: what we ask a
    coordinator to decide is worth testing without a CRM in the room.

    **Only commitments owned by US.** `open_commitments` filters to those, and
    the filter is the whole point rather than a tidy-up. A parent writing that
    they will send a letter is worth recording and worth a coordinator seeing,
    but it is not work this centre can assign to anybody, and a task queue
    that fills with other people's promises stops being a list of what we owe.

    **One proposal per commitment, never one carrying several.** A proposal is
    a decision and a task is a unit of work, and keeping them one-to-one is
    what lets a coordinator accept the two follow-ups that are real and reject
    the one the model misread. Batched, that choice does not exist.

    **No `case_ref`, ever, even when the analysis produced one.** The agent
    cannot search the CRM, so any reference it holds came out of what somebody
    wrote, and `/intake/proposal` answers an unknown or restricted reference
    with a 404 that would lose the whole proposal. `activity_ref` is the CRM's
    own identifier for this contact, issued by the CRM seconds earlier, so it
    cannot fail to resolve -- and the CRM is in a better position to say which
    case the activity belongs to than we are. Proposing a case we guessed is
    exactly what this mechanism exists to stop.

    **No confidence score.** We have no calibrated number for "did they really
    promise this", and the CRM is explicit that a proposal without one is a
    proposal from something that should not invent one. What we do know --
    that a due date failed to resolve -- goes in `uncertainty_note`, where a
    coordinator will read it, rather than being compressed into a percentage.

    Returns `[]` when there is nothing to propose, which is the ordinary
    answer for most mail, and when `activity_ref` is missing: a proposal with
    nothing to anchor it to is a queue row nobody can trace back.
    """
    if not activity_ref:
        return []

    out: list[dict] = []
    for c in commitments.open_commitments(commitments.commitments_of(analysis)):
        what = (c.get("what") or "").strip()
        quote = (c.get("quote") or "").strip()
        if not what or not quote:
            continue

        who = (c.get("owner_name") or "").strip()
        detail = f'Written in the email: "{quote}"'
        if who:
            detail = f"{detail}\n\nAttributed to {who}."

        out.append({
            "kind": FOLLOW_UP_KIND,
            # One line a coordinator can act on without opening anything,
            # which is what the CRM's own comment asks this field for.
            "summary": (what[0].upper() + what[1:])[:_SUMMARY_MAX],
            "detail": detail,
            # The substance the CRM needs to build the task from, under one
            # key so the shape it reads is stated rather than guessed at.
            "options": {"commitment": {
                "what": what,
                "owner": c.get("owner") or "",
                "owner_name": who,
                "due": c.get("due") or "",
                "quote": quote,
            }},
            "uncertainty_note": None if c.get("due") else _NO_DUE_DATE,
            "activity_ref": activity_ref,
        })
    return out


async def _propose_follow_ups(payloads: list[dict], *, uid: str) -> int:
    """POST each proposal — best-effort, never raises. Returns how many landed.

    Modelled on `_log_activity` rather than on the submission path, and for
    the same reason: this runs after the contact has already been filed, so a
    CRM that is down or a proposal the CRM refuses must not turn an email that
    was recorded successfully into a failed one. The promise is still stored
    on our side and still visible on our own screen; what is lost is the queue
    row, and that is recoverable by re-analysing.

    Each is sent on its own. One refusal costs one proposal, not the rest.
    """
    sent = 0
    for payload in payloads:
        try:
            await crm_client.submit_proposal(payload)
            sent += 1
        except Exception as exc:
            log.warning(
                "follow-up proposal FAILED: email uid=%s summary=%r: %s",
                uid, payload.get("summary"), exc,
            )
    return sent


CASE_MATCH_KIND = "CASE_MATCH"

#: Why a coordinator is being asked, in the two shapes the question comes in.
#: `case_review.case_review_reason` draws the distinction and this restates it
#: for a reader of the queue, who sees the note and not the reason code.
_UNVERIFIED_NOTE = (
    "The CRM found a candidate but could not settle it: either the match is "
    "below the band it treats as decided, or a runner-up scored close enough "
    "that picking the top one would be a guess. The candidates are in this "
    "proposal; the email is filed against none of them until somebody chooses."
)
_UNMATCHED_NOTE = (
    "The CRM found no candidate at all, and what was written points at a case "
    "that already exists. So either the case is there and nothing in the email "
    "matched it -- a name spelled differently, an address we do not hold -- or "
    "it is not there and this needs a referral rather than a link."
)


def _confidence_fraction(value) -> float | None:
    """A suggestion's confidence as the 0..1 the CRM's proposal schema wants.

    Mirrors the reading convention in `case_review._points`, including its
    rule that a value in (0, 1] is already a fraction rather than a
    one-percent score: the CRM documents percentages, but a client sending
    0.87 means 87%, and both agent UIs read it that way. Held in step by
    `test_case_match_proposals`, which runs the same table of values through
    both and asserts they agree.

    None for anything unreadable, so an absent or nonsense score travels as no
    confidence rather than as a made-up one -- which the CRM renders as "Needs
    a decision", the honest answer.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    points = float(value)
    if points != points or points in (float("inf"), float("-inf")):
        return None
    if 0 < points <= 1:
        return points
    if points < 0 or points > 100:
        return None
    return points / 100


def case_match_proposal(
    suggestions: list[dict],
    *,
    intent: str,
    crm_status: str,
    activity_ref: str | None,
) -> dict | None:
    """One proposal asking which case this email belongs to, or None.

    One proposal, not one per candidate -- the opposite of
    `follow_up_proposals`, and for a reason worth stating. Several promises in
    one email are several independent things to chase, each of which a
    coordinator may accept or reject on its own. Several candidate cases are
    one question with several possible answers, and splitting it would ask the
    same question four times and invite four contradictory answers.

    No `case_ref`, ever. The CRM's own schema says so for this kind -- "for a
    CASE_MATCH the candidates belong in `options`; this is for a match already
    established" -- and the reason is that naming one would file the question
    on the case it is asking about. `activity_ref` is what the proposal is
    asking to link, which is what the CRM documents it as.

    Confidence *is* sent here, unlike a follow-up. A follow-up carries none
    because we have no calibrated number for it; a case match carries the
    CRM's own score for its own candidate, which is the one number on this
    path that was not invented. For an unmatched email there is no candidate
    and so no score, and the absence is the point.

    The kind is the CRM's spelling. CASE_MATCH names the question, not the
    channel, exactly as CALL_FOLLOW_UP does for a promise made in writing.
    """
    if not activity_ref:
        return None
    raw = suggested_case(suggestions)
    reason = case_review.case_review_reason(raw, intent, crm_status)
    if reason is None:
        return None

    candidates = list(suggestions or [])
    if reason == case_review.REVIEW_UNVERIFIED and candidates:
        best = candidates[0]
        who = str(best.get("family_name") or "").strip()
        ref = str(best.get("case_ref") or "").strip()
        closest = f"{who} ({ref})" if who and ref else (ref or who or "a candidate")
        summary = f"Which case is this email about? Closest is {closest}"
        confidence = _confidence_fraction(best.get("confidence"))
        note = _UNVERIFIED_NOTE
    else:
        summary = "Which case is this email about? The CRM matched nothing"
        confidence = None
        note = _UNMATCHED_NOTE

    lines = []
    for index, candidate in enumerate(candidates, start=1):
        ref = str(candidate.get("case_ref") or "").strip()
        who = str(candidate.get("family_name") or "").strip()
        band = str(candidate.get("band") or "").strip()
        points = candidate.get("confidence")
        described = " ".join(
            part for part in (who, f"({ref})" if ref else "", f"-- {band}" if band else "")
            if part
        )
        if points is not None:
            described = f"{described} at {points}"
        lines.append(f"{index}. {described}".rstrip())

    detail = note if not lines else note + "\n\nCandidates the CRM offered:\n" + "\n".join(lines)

    return {
        "kind": CASE_MATCH_KIND,
        "summary": summary[:_SUMMARY_MAX],
        "detail": detail,
        "options": {"reason": reason, "candidates": candidates},
        "confidence": confidence,
        "uncertainty_note": note,
        "activity_ref": activity_ref,
    }


async def _propose_case_match(payload: dict | None, *, uid: str) -> bool:
    """Raise the case-match proposal, if there is one. True if it reached the CRM.

    Swallows its failure for the same reason `_propose_follow_ups` does: the
    email has already been analysed, filed and logged by the time this runs,
    and losing that to a proposal that changes nothing in the CRM would cost
    more than the proposal is worth. The return value is what decides whether
    the row records the kind as raised, so a refused proposal is tried again
    on the next analysis rather than being marked done.
    """
    if payload is None:
        return False
    try:
        await crm_client.submit_proposal(payload)
        return True
    except Exception as exc:
        log.warning(
            "case-match proposal FAILED: email uid=%s summary=%r: %s",
            uid, payload.get("summary"), exc,
        )
        return False


def _note_raised(on_raised, kind: str) -> None:
    """Tell the caller a kind was raised, without letting that fail the email.

    The caller persists this so the next analysis does not raise the same kind
    again. A callback that throws would cost the submission this runs after,
    which is the trade `_propose_follow_ups` already makes and settles the
    same way: the worst outcome here is one duplicate proposal on a re-run,
    and that is cheaper than losing an analysed email.
    """
    if on_raised is None:
        return
    try:
        on_raised(kind)
    except Exception as exc:
        log.warning("could not record proposal kind %s as raised: %s", kind, exc)

async def after_email_analysis(
    email_payload: dict,
    analysis: dict,
    attachments: list[dict] | None = None,
    *,
    already_raised: dict | None = None,
    on_raised: Callable[[str], None] | None = None,
) -> tuple[str, str | None, str | None]:
    """Returns (crm_status, crm_reference, activity_ref, match_suggestions).
    crm_status is
    "none" | "pending_approval" | "sent" | "rejected" | "skipped" | "failed" —
    the referral/communication outcome.

    `match_suggestions` is the CRM's answer to "which case was this probably
    about": candidate cases, best first, each with a confidence out of 100 and
    the reasons behind it. Empty whenever the CRM did not offer one, including
    every CRM old enough not to know the field — it rides back on the submission
    ack, so an older CRM simply omits it and this reads `[]`.

    It is a *suggestion*. Nothing has been linked and no case has been confirmed;
    the confirmation, if a coordinator makes one, arrives later on the existing
    callback. Anything storing or displaying this has to keep the two apart —
    see `models.Email.crm_case`.

    "skipped" is no longer produced for a missing case reference. Every analysed
    email is now submitted: a referral, a change request, or a communication. It
    remains in the status list because rows written before this change still
    carry it, and because `api.retry_summary` can still read one. "pending_approval" is the usual result
    now: the CRM holds the ask until a coordinator approves it, and tells us
    the outcome on the callback (see api.py).
    activity_ref is the separate POST /intake/activity reference, set whenever
    CRM sync is enabled at all (independent of crm_status).

    Takes the same serialized dict (schemas.serialize_email) pipeline.py already
    carries around for the LLM call, rather than the live `Email` ORM row —
    deliberately: this function makes slow HTTP calls (attachment upload,
    referral/communication/activity submission), and taking a plain dict instead
    of an attached ORM object means the caller can run it fully outside any open
    DB transaction/session (see pipeline.py's analyze_and_persist), never holding
    a pooled connection for however long the CRM API takes to respond."""
    if not settings.crm_enabled:
        return "none", None, None, []

    intent = analysis.get("intent") or "NONE"
    uid = email_payload.get("uid")
    subject = email_payload.get("subject")
    sender = email_payload.get("from")
    from_email = email_payload.get("fromEmail")
    received_at = email_payload.get("receivedAt")  # already an ISO string, or None
    summary = analysis.get("summary") or ""

    occurred_at = received_at or datetime.now(timezone.utc).isoformat()

    outcome = "NO_ACTION"
    outcome_reference: str | None = None
    case_ref: str | None = None
    crm_status, crm_reference = "none", None
    # Which case the CRM thinks this email was about. Filled from whichever
    # submission ack comes back; stays empty if the CRM offered nothing, or is
    # old enough not to know the field.
    suggestions: list[dict] = []

    uploaded = await _upload_attachments(attachments or [])

    try:
        if intent == "REFERRAL":
            payload = {
                "channel": "EMAIL_AGENT",
                "idempotency_key": _idempotency_key(uid),
                # The real message id alongside the hashed key. The CRM
                # collapses this onto the same review item as the activity
                # call below, which also sends the raw uid, and uses it to
                # link a coordinator back to the email itself. The hash
                # could do neither.
                "external_ref": uid,
                "referrer_name": analysis.get("referrer_name") or sender,
                "referrer_email": from_email,
                "referrer_type": _enum_or_none(analysis.get("referrer_type") or "SELF", _REFERRER_TYPES) or "SELF",
                "service_requested": _enum_or_none(analysis.get("service_requested") or "", _SERVICE_TYPES),
                "help_needed": analysis.get("help_needed") or subject or "Referral request",
                # children/attachments are plain (non-nullable) lists on the CRM's schema —
                # an empty list is the correct "none" value, never a JSON null.
                "children": _children(analysis.get("children")),
                "child_lives_with": analysis.get("child_lives_with") or None,
                "requesting_adult_name": analysis.get("requesting_adult_name") or None,
                "relationship_to_child": analysis.get("relationship_to_child") or None,
                # Sets the case's risk level on conversion, so an omission files a
                # real risk as routine. Validated rather than trusted: one value
                # outside their list 422s the whole referral.
                "safeguarding_flags": _safeguarding_flags(analysis.get("safeguarding_flags")),
                "source_payload": {"raw_email_subject": subject, "thread_id": uid},
                "attachments": uploaded,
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

        elif intent in _COMMUNICATION_INTENTS:
            case_ref = analysis.get("case_ref") or None

            if intent in ("RESCHEDULE", "CANCEL"):
                # A session/booking change goes through /intake/change-request and only
                # that endpoint — /intake/communication now 422s on request_type/
                # meeting_reference/etc., and refuses category CHANGE_OR_CANCEL_SESSION/
                # CANCELLATION outright (CRM Integration Guide v2 §4/§5, rule 2).
                #
                # It used to be sent only when BOTH a case and a session reference
                # had been found, and dropped otherwise. Both are optional on the
                # CRM's intake schema, and a change request with neither still
                # reaches a coordinator who can supply them -- whereas a dropped
                # one reaches nobody. A family asking to move a session is the last
                # contact that should go unanswered because they did not quote a
                # reference. The voice agent removed the same rule for the same
                # reason; see its `crm_sync`.
                payload = {
                    "case_ref": case_ref,
                    "meeting_reference": analysis.get("meeting_reference") or None,
                    "request_type": intent,
                    "channel": "EMAIL",
                    "occurred_at": occurred_at,
                    "summary": summary or subject or _NO_SUMMARY,
                    "subject": subject,
                    "participant_name": sender,
                    "participant_address": from_email,
                    "attachments": uploaded,
                    "external_ref": uid,
                    "source_payload": {"thread_id": uid},
                    **identity_of(analysis),
                    **_safeguarding_fields(analysis),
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
                # CASE_COMMUNICATION, and anything this agent does not recognise,
                # is filed as a communication for review.
                #
                # `case_ref` being absent used to mean nothing was sent at all
                # (SKIPPED_NO_CASE). That was not a CRM requirement: `case_ref` is
                # optional on its intake schema, and /intake/communication
                # deliberately does not resolve it, because "a wrong reference
                # should be something the reviewer sees and corrects, not a 404 at
                # three in the morning that loses the contact".
                #
                # So the judgement about whether an email belongs to a case now
                # belongs to a coordinator, which is the only place it can be made:
                # the agent cannot search the CRM, and an email it could not match
                # is exactly the one a person needs to see.
                payload = {
                    "case_ref": case_ref,
                    "channel": "EMAIL",
                    "direction": "INBOUND",
                    # EXISTING_CASE is a claim about the email, so it is only made
                    # for one that was read as being about a case. Anything else is
                    # GENERAL -- honestly unclassified, rather than asserted to
                    # belong to a case nobody has identified.
                    "category": "EXISTING_CASE" if intent == "CASE_COMMUNICATION" else "GENERAL",
                    "occurred_at": occurred_at,
                    "subject": subject,
                    # The CRM's strict schema requires a non-empty summary at
                    # approval. An analysis that produced none would otherwise fail
                    # in front of the reviewer rather than here.
                    "summary": summary or subject or _NO_SUMMARY,
                    "participant_name": sender,
                    "participant_address": from_email,
                    "attachments": uploaded,
                    "external_ref": uid,
                    "source_payload": {"thread_id": uid},
                    **identity_of(analysis),
                    **_safeguarding_fields(analysis),
                }
                res = await crm_client.submit_communication(payload)
                suggestions = _suggestions_of(res)
                crm_status, crm_reference = _submission_outcome(
                    res, created_reference=case_ref
                )
                outcome, outcome_reference = "COMMUNICATION_LOGGED", crm_reference

    except Exception as exc:
        log.warning("CRM submission failed: email uid=%s intent=%s: %s", uid, intent, exc)
        crm_status = "failed"
        # Per CRM_ACTIVITY_LOG_PROPOSAL.md §6.4: the CRM's outcome enum has no
        # FAILED value, and we agreed not to report failures through to them at
        # all (crm_status="failed" is visible on our own side only) — so this
        # still logs an activity row, just as NO_ACTION, not a made-up value.
        outcome, outcome_reference, case_ref = "NO_ACTION", None, None
        # Dropped with the rest. A suggestion read off an ack that was followed
        # by a failure describes a submission that may not have landed, and a
        # case shown against an email the CRM never accepted is worse than none.
        suggestions = []

    # A reply quoting a referral the CRM already issued — a family returning their
    # completed Part 2, or a bounce for mail the CRM sent them. Neither has an
    # endpoint yet, and both are invisible to the CRM otherwise: a bounce arrives
    # after SMTP accepted the message, so their own records show it as delivered.
    # Carrying the reference on the activity row is the shape the CRM asked for in
    # the meantime, and it puts the item in front of a coordinator attached to the
    # referral it concerns rather than as an unlinked note.
    if outcome_reference is None:
        outcome_reference = _referral_ref_in(subject, email_payload.get("body"))

    activity_ref = await _log_activity(
        occurred_at=occurred_at, summary=summary, outcome=outcome,
        outcome_reference=outcome_reference, case_ref=case_ref,
        sender=sender, from_email=from_email, uid=uid,
    )

    # Last, and deliberately after the activity log rather than beside the
    # submission. A proposal is anchored to `activity_ref`, so it cannot be
    # raised before there is one; and because it changes nothing in the CRM,
    # failing to raise it must not change what this email reports about the
    # submission that did happen. `crm_status` is already settled above and
    # nothing below touches it.
    if not proposal_log.already_raised(already_raised, FOLLOW_UP_KIND):
        if await _propose_follow_ups(
            follow_up_proposals(analysis, activity_ref=activity_ref), uid=uid
        ):
            _note_raised(on_raised, FOLLOW_UP_KIND)

    # Which case this belongs to, where the CRM could not settle it. Raised
    # beside the follow-ups and guarded the same way, but it is the one that
    # most needed the guard: a promise is proposed once because the email is
    # analysed once, while an unresolved match stays unresolved, so every
    # re-run of the backlog would ask the same unanswered question again.
    if not proposal_log.already_raised(already_raised, CASE_MATCH_KIND):
        if await _propose_case_match(
            case_match_proposal(
                suggestions,
                intent=intent,
                crm_status=crm_status,
                activity_ref=activity_ref,
            ),
            uid=uid,
        ):
            _note_raised(on_raised, CASE_MATCH_KIND)

    return crm_status, crm_reference, activity_ref, suggestions
