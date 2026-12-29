"""Request models (camelCase) + serializers that emit the exact frontend shapes
(see frontend-voice-agent/lib/types.ts)."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel

from . import case_review
from .models import InternalNote, Notification, Recording


# ---- request bodies (match frontend camelCase) ----
class ReplyDraftIn(BaseModel):
    body: str


class RelabelIn(BaseModel):
    label: str


class InternalNoteIn(BaseModel):
    """The written internal discussion for one call.

    One field, because that is genuinely all there is: a dictated note and a
    typed one are the same text by the time they are saved, and the audio is
    handled by its own endpoint rather than being carried in this body.
    """

    body: str


class SettingsIn(BaseModel):
    sourceType: str = "bt_cloud"     # "bt_cloud" | "s3" — which fields below are in play
    # BT Cloud (RingCentral)
    endpoint: str = ""
    clientId: str = ""
    clientSecret: str = ""
    jwt: str = ""                    # RingCentral JWT credential (blank = keep stored)
    # S3-compatible bucket (AWS S3, Backblaze B2, MinIO, …)
    s3Endpoint: str = ""             # blank = AWS default; set for Backblaze B2/other
    s3Region: str = ""
    s3Bucket: str = ""
    s3Prefix: str = ""               # optional folder path within the bucket
    s3AccessKeyId: str = ""
    s3SecretAccessKey: str = ""      # blank = keep stored
    # shared
    cronFrequency: str = "every6h"  # hourly | every6h | daily
    cronTime: str = "02:00"
    enabled: bool = True


# ---- serializers (ORM -> frontend JSON) ----
#: The identifiers the Voice Agent's own UI may show, and the order it shows
#: them in. A whitelist rather than "whatever is on the row": `extracted` is
#: JSON written from a prompt that will change, and a field added upstream
#: should not appear on a screen nobody designed it for.
_EXTRACTED_KEYS = (
    "caller_name_stated",
    "date_of_birth",
    "contact_number_stated",
    "caller_email_stated",
    "mentioned_names",
    "mentioned_references",
)


def _extracted(r: Recording) -> dict:
    """The non-empty identifiers from `Recording.extracted`, in a fixed order.

    `{}` for a recording analysed before extraction existed, for one where the
    caller identified nothing, and for a row whose column holds something
    unexpected — all three mean the same thing to a reader: there is nothing
    to show. Never raises; a malformed value costs the panel, not the page.
    """
    raw = getattr(r, "extracted", None)
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for key in _EXTRACTED_KEYS:
        value = raw.get(key)
        if isinstance(value, list):
            items = [
                str(v).strip() for v in value if v is not None and str(v).strip()
            ]
            if items:
                out[key] = items
        elif isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


#: What is kept from one commitment when it is served to the UI, and the order
#: it is served in. A whitelist, like `_EXTRACTED_KEYS` above and for the same
#: reason -- except that this column is written by `commitments.commitments_of`,
#: which already whitelists on the way in. Both, deliberately: a column written
#: by one version of this service is read by the next, and a row stored before a
#: key was added or after one was removed still has to serialise.
_COMMITMENT_KEYS = ("what", "owner", "owner_name", "due", "quote")


def _commitments(r: Recording) -> list[dict]:
    """The commitments on this recording, in a fixed key order.

    `[]` for a call analysed before the column existed, for one where nothing
    was promised, and for a row whose column holds something unexpected -- all
    three mean the same to a reader: there is nothing to show. Never raises; a
    malformed value costs the panel, not the page.

    `quote` is served with every entry. The UI is free to show it folded away,
    but it is not optional in the payload: a promise shown without the words it
    rests on is indistinguishable from one the model inferred, and a coordinator
    deciding whether to chase somebody needs to be able to tell those apart.
    """
    raw = getattr(r, "commitments", None)
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        what = str(item.get("what") or "").strip()
        if not what:
            continue
        out.append({
            key: str(item.get(key) or "").strip() for key in _COMMITMENT_KEYS
        })
    return out


#: What is kept from a `crm_case` entry when it is served to the UI. A
#: whitelist, like `_EXTRACTED_KEYS`: the CRM owns the shape of what it sends
#: and a field it adds later must not start appearing on screen without anyone
#: deciding that it should.
_CRM_CASE_KEYS = (
    "status",
    "case_ref",
    # The CRM's own id for the case, present only on a confirmation and only
    # from a CRM that sends it. The screen uses it to link to the case; it is
    # an opaque identifier and says nothing about anybody, so it is as safe to
    # expose as the reference beside it.
    "case_id",
    "family_name",
    "confidence",
    "band",
    "reasons",
    "alternatives",
    "at",
)

#: The only two things `crm_case.status` may say. Anything else is dropped
#: whole. The distinction between a machine's guess and a person's decision is
#: the entire point of the column, and a third value appearing from a CRM
#: change must not be rendered as either one.
_CRM_CASE_STATUSES = ("suggested", "confirmed")


def _crm_case(r: Recording) -> dict:
    """What the CRM says about this call's case, safe to show.

    `{}` for a call the CRM has said nothing about, one that predates this, and
    one whose column holds something unexpected -- all three mean "nothing to
    show". Never raises: a malformed value costs the panel, not the page.

    A value with no recognised `status` is dropped entirely rather than shown
    without one, because a reader that cannot tell a suggestion from a
    confirmation is exactly the failure this guards against.
    """
    raw = getattr(r, "crm_case", None)
    if not isinstance(raw, dict):
        return {}
    if raw.get("status") not in _CRM_CASE_STATUSES:
        return {}
    if not str(raw.get("case_ref") or "").strip():
        return {}
    return {k: raw[k] for k in _CRM_CASE_KEYS if raw.get(k) not in (None, "", [])}


def serialize_recording(r: Recording) -> dict:
    return {
        "id": r.id,
        "label": r.label,
        "caller": r.caller,
        "phone": r.phone,
        "agent": r.agent,
        "date": r.call_date,
        "duration": r.duration,
        # "inbound" | "outbound" | None (not known). getattr, like the other
        # newer fields, so lightweight stand-ins without the column still work.
        "direction": getattr(r, "direction", None),
        "category": r.category,
        "flags": list(r.flags or []),
        "route": r.route or "",
        "priority": r.priority,
        "risk": r.risk,
        "sentiment": r.sentiment,
        "status": r.status,
        "needsReply": r.needs_reply,
        "replyStatus": r.reply_status,
        "summary": r.summary,
        "transcript": r.transcript,
        # Null where speaker labelling was off, failed, or predates it; the UI then
        # shows the plain transcript, which is the record either way.
        "transcriptSegments": r.transcript_segments,
        "aiReply": r.ai_reply,
        "analysisStatus": r.analysis_status,
        "intent": r.intent,
        "crmStatus": r.crm_status,
        "crmReference": r.crm_reference,
        # The CRM's reference for this call's place in the review queue, set
        # when it is submitted and never changed afterwards.
        #
        # Distinct from `crmReference`, which follows the outcome: it holds
        # this same value while the call is waiting, and is replaced by the
        # case or referral reference once a coordinator decides. So after a
        # decision there was no longer anywhere on screen that said which
        # queue item the call had been -- which is the reference somebody
        # needs to quote when asking the CRM about it.
        #
        # Null for a call that never reached the CRM, which is every call on a
        # deployment with the integration off.
        "activityRef": r.activity_ref,
        # What the caller said about who they were, as the AI heard it. Absent
        # (not {}) when nothing was identified or the call predates extraction,
        # so the UI can show the panel only when there is something in it.
        **({"extracted": extracted} if (extracted := _extracted(r)) else {}),
        # What either side said they would do, each with the words it came from.
        # Absent (not []) when nothing was promised or the call predates the
        # column, so the UI shows the panel only when there is something in it --
        # same rule as `extracted` above.
        **({"commitments": cmts} if (cmts := _commitments(r)) else {}),
        # Which case the CRM thinks (status "suggested") or a coordinator has
        # confirmed (status "confirmed") this call belongs to. Absent when the
        # CRM has offered neither, so the UI shows the panel only when there is
        # something in it -- same rule as `extracted` above.
        **({"crmCase": crm_case} if (crm_case := _crm_case(r)) else {}),
        # Why this call's case needs a coordinator, or null when it does
        # not: "unverified_match" for a suggestion too weak or too close to act
        # on unchecked, "unmatched" for a call that plainly concerns an
        # existing case but matched none. Always present, null included -- a
        # list has to be able to tell "reviewed, nothing wanted" from "this
        # call predates the field", and an absent key reads as neither.
        # `getattr` for the same reason `_crm_case` above uses it: the serializer
        # is called on lightweight stand-ins in the suite, not only on ORM rows.
        "caseReview": case_review.case_review_reason(
            getattr(r, "crm_case", None), r.intent, r.crm_status
        ),
        # An archived copy makes a recording playable whatever its source was,
        # so it is checked first; the rest is the pre-archive rule, which still
        # governs every row with no stored copy.
        "audioAvailable": bool(r.audio_key)
        or r.source_type == "s3"
        or (r.source_type == "bt_cloud" and bool(r.content_uri)),
    }


def _time_ago(dt: datetime | None) -> str:
    if not dt:
        return ""
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    mins = int((now - dt).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    hrs = mins // 60
    if hrs < 24:
        return f"{hrs} hour{'s' if hrs != 1 else ''} ago"
    days = hrs // 24
    return "Yesterday" if days == 1 else f"{days} days ago"


def serialize_notification(n: Notification) -> dict:
    return {
        "id": n.id,
        "text": n.text,
        "time": _time_ago(n.created_at),
        "read": n.read,
    }


def serialize_internal_note(
    n: InternalNote | None, *, recording_id: str, audio_supported: bool
) -> dict:
    """The internal discussion as the Voice Agent's own UI sees it.

    `None` is a real answer -- most calls will never have a note -- and it
    serialises as an empty one rather than a 404, so the panel renders the same
    way whether or not anybody has written anything yet.

    The storage key is deliberately absent. `audioAvailable` is a yes/no, for
    the same reason the CRM's review schema reports `recording_available` and
    never the key: a key on an API response is an invitation to fetch the
    object directly, and the point of the playback route is that the bucket is
    reached through this service's authorisation and nowhere else.

    `audioSupported` is about the deployment, not the note: it says whether an
    archive bucket is configured at all. Without one there is nowhere to put a
    recording, and the UI should say so plainly instead of offering a Record
    button that can only fail.
    """
    if n is None:
        return {
            "recordingId": recording_id,
            "body": "",
            "audioAvailable": False,
            "takeCount": 0,
            "updatedAt": None,
            "audioSupported": audio_supported,
            "crmSynced": False,
            "crmPending": False,
            "crmLocked": False,
        }
    return {
        "recordingId": n.recording_id,
        "body": n.body or "",
        "audioAvailable": bool(n.audio_key),
        "takeCount": n.take_count or 0,
        "updatedAt": n.updated_at.isoformat() if n.updated_at else None,
        "audioSupported": audio_supported,
        # Where this note stands with the CRM. Three separate facts rather
        # than one status string, because the screen says a different thing
        # about each and a reader should not have to decode an enum:
        #
        #   crmSynced  the CRM has a copy
        #   crmPending we owe it one and have not managed yet
        #   crmLocked  a coordinator decided; it no longer accepts changes
        #
        # A note can be synced AND pending at once -- the CRM has an earlier
        # version and a newer one is owed -- which is why these are not
        # mutually exclusive.
        "crmSynced": bool(n.crm_synced_at),
        "crmPending": bool(n.crm_dirty) and not bool(n.crm_locked),
        "crmLocked": bool(n.crm_locked),
    }
