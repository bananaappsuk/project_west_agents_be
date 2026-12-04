"""Request models (camelCase) + serializers that emit the exact frontend shapes
(see frontend-voice-agent/lib/types.ts)."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel

from .models import Notification, Recording


# ---- request bodies (match frontend camelCase) ----
class ReplyDraftIn(BaseModel):
    body: str


class RelabelIn(BaseModel):
    label: str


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


def serialize_recording(r: Recording) -> dict:
    return {
        "id": r.id,
        "label": r.label,
        "caller": r.caller,
        "phone": r.phone,
        "agent": r.agent,
        "date": r.call_date,
        "duration": r.duration,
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
        # What the caller said about who they were, as the AI heard it. Absent
        # (not {}) when nothing was identified or the call predates extraction,
        # so the UI can show the panel only when there is something in it.
        **({"extracted": extracted} if (extracted := _extracted(r)) else {}),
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
