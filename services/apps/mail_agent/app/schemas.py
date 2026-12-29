"""Request models (camelCase) + serializers that emit the exact frontend shapes."""

from __future__ import annotations

from pydantic import BaseModel, field_validator

from . import case_review
from .models import Email, Folder


# ---- request bodies (match frontend camelCase) ----
class MoveIn(BaseModel):
    ids: list[str]
    folderId: str | None = None


class IdsIn(BaseModel):
    ids: list[str]


class ReplyIn(BaseModel):
    body: str


class FolderIn(BaseModel):
    name: str
    color: str


class FolderPatch(BaseModel):
    name: str | None = None
    color: str | None = None


class MailboxIn(BaseModel):
    provider: str = "imap"  # "imap" | "graph"
    imapHost: str = ""
    imapPort: int = 993
    smtpHost: str
    smtpPort: int = 587
    username: str
    password: str
    # Graph (app-only) fields — required when provider == "graph"
    tenantId: str | None = None
    clientId: str | None = None
    clientSecret: str | None = None

    # A stray leading/trailing space (easy to introduce via copy-paste into the
    # Settings form) changes the string without changing what the user meant —
    # for `username` specifically, that's also what save_mailbox compares to
    # decide whether the mailbox identity changed (see api.py), so an
    # unstripped space there falsely looks like a switch to a different
    # account and forces a full watermark reset/resync. IMAP/Graph servers
    # vary in how leniently they treat a padded username, so better to never
    # send one at all.
    @field_validator("imapHost", "smtpHost", "username", mode="after")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class AgentConfigIn(BaseModel):
    cronInterval: str | None = None
    fetchPerRun: int | None = None
    enabled: bool | None = None
    autoReplyEnabled: bool | None = None


# ---- serializers (ORM -> frontend JSON) ----
#: What is kept from a `crm_case` entry when it is served to the UI. A whitelist:
#: the CRM owns the shape of what it sends and a field it adds later must not
#: start appearing on screen without anyone deciding that it should. Identical to
#: the voice agent's `_CRM_CASE_KEYS`, so one component renders both.
_CRM_CASE_KEYS = (
    "status",
    "case_ref",
    # The CRM's own id for the case, present only on a confirmation and only from
    # a CRM that sends it. The screen uses it to link to the case; it is an
    # opaque identifier and says nothing about anybody, so it is as safe to
    # expose as the reference beside it.
    "case_id",
    "family_name",
    "confidence",
    "band",
    "reasons",
    "alternatives",
    "at",
)

#: The only two things `crm_case.status` may say. Anything else is dropped whole.
#: The distinction between a machine's guess and a person's decision is the
#: entire point of the column, and a third value appearing from a CRM change must
#: not be rendered as either one.
_CRM_CASE_STATUSES = ("suggested", "confirmed")


#: What is kept from one commitment when it is served to the UI, and the order
#: it is served in. Mirrors `voice_agent.schemas._COMMITMENT_KEYS`: the two
#: agents feed one review queue, and a promise made on a call and one made in an
#: email must reach a screen in the same shape.
_COMMITMENT_KEYS = ("what", "owner", "owner_name", "due", "quote")


def _commitments(e: Email) -> list[dict]:
    """The commitments on this email, in a fixed key order.

    `[]` for an email analysed before the column existed, for one that promised
    nothing, and for a row whose column holds something unexpected -- all three
    mean the same to a reader: there is nothing to show. Never raises; a
    malformed value costs the panel, not the page.

    `quote` is served with every entry, and is not optional in the payload. A
    promise shown without the words it rests on cannot be told from one the
    model inferred, and a coordinator deciding whether to chase somebody needs
    that distinction.
    """
    # `e.commitments`, not `getattr(...)`, for the reason spelled out on
    # `_crm_case` below: dynamic attribute lookup is forbidden anywhere in
    # `app/` (NO_DYNAMIC_LOOKUP in tests/test_no_ungated_send.py). The column is
    # declared on the model, so the attribute always exists; a row written
    # before the migration ran holds None, which the check below covers.
    raw = e.commitments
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


def _crm_case(e: Email) -> dict:
    """What the CRM says about this email's case, safe to show.

    `{}` for an email the CRM has said nothing about, one that predates this, and
    one whose column holds something unexpected -- all three mean "nothing to
    show". Never raises: a malformed value costs the panel, not the page.

    A value with no recognised `status` is dropped entirely rather than shown
    without one, because a reader that cannot tell a suggestion from a
    confirmation is exactly the failure this guards against.
    """
    # `e.crm_case`, not `getattr(e, "crm_case", None)`: dynamic attribute
    # lookup is forbidden anywhere in `app/` (tests/test_no_ungated_send.py's
    # NO_DYNAMIC_LOOKUP), because it is how a module reaches a send transport by
    # a computed name and evades every text-matching guard there. The column is
    # declared on the model, so the attribute always exists; a row written
    # before the migration ran simply holds None, which the check below covers.
    raw = e.crm_case
    if not isinstance(raw, dict):
        return {}
    if raw.get("status") not in _CRM_CASE_STATUSES:
        return {}
    if not str(raw.get("case_ref") or "").strip():
        return {}
    return {k: raw[k] for k in _CRM_CASE_KEYS if raw.get(k) not in (None, "", [])}


def serialize_email(e: Email) -> dict:
    return {
        "id": e.id,
        "uid": e.uid,
        "from": e.sender,
        "fromEmail": e.from_email,
        "subject": e.subject,
        "receivedAt": e.received_at.isoformat() if e.received_at else None,
        "body": e.body,
        "contentType": e.content_type or "text",
        "summary": e.summary or "",
        "category": e.category or "",
        "flags": list(e.flags or []),
        "route": e.route or "",
        "priority": e.priority or "Medium",
        "confidence": e.confidence or 0.0,
        "needsReply": e.needs_reply,
        "read": e.read,
        "draftReply": e.draft_reply,
        "summaryStatus": e.summary_status,
        "replyStatus": e.reply_status,
        "autoSent": e.auto_sent,
        "intent": e.intent,
        "crmStatus": e.crm_status,
        "crmReference": e.crm_reference,
        # The CRM's reference for this email's place in the review queue, set
        # when it is submitted and never changed afterwards. Distinct from
        # `crmReference`, which follows the outcome: after a decision there was
        # otherwise nowhere on screen saying which queue item the email had been.
        "activityRef": e.activity_ref,
        # Which case the CRM thinks (status "suggested") or a coordinator has
        # confirmed (status "confirmed") this email belongs to. Absent (not {})
        # when there is nothing to show, so the UI renders the panel only when
        # the key is there.
        **({"crmCase": crm_case} if (crm_case := _crm_case(e)) else {}),
        # What either side said they would do, each with the words it came from.
        # Absent (not []) when nothing was promised or the email predates the
        # column, so the UI shows the panel only when there is something in it.
        **({"commitments": cmts} if (cmts := _commitments(e)) else {}),
        # Why this email's case needs a coordinator, or null when it does
        # not: "unverified_match" for a suggestion too weak or too close to act
        # on unchecked, "unmatched" for a email that plainly concerns an
        # existing case but matched none. Always present, null included -- a
        # list has to be able to tell "reviewed, nothing wanted" from "this
        # email predates the field", and an absent key reads as neither.
        "caseReview": case_review.case_review_reason(e.crm_case, e.intent, e.crm_status),
        "folderId": e.folder_id,
        "archivedAt": e.archived_at.isoformat() if e.archived_at else None,
        "archivedBy": e.archived_by,
        # Which shared mailbox this arrived in, and the business address the sender
        # actually used. The UI needs both: the mailbox to group and filter by, the
        # receiving address to show WHY an item is in a queue -- a message in
        # coordinator@ reads very differently once you can see it came via
        # complaints@ rather than safeguarding@.
        "mailboxId": e.mailbox_id,
        "receivingAddress": e.receiving_address,
        "originalRecipient": e.original_recipient,
        # resolved_single | resolved_precedence | ambiguous | unresolved | legacy.
        # Never read receivingAddress without this: on a non-resolved row the
        # address is a storage placeholder, not a determination.
        "receivingAddressStatus": e.receiving_address_status,
        "restricted": bool(e.restricted),
    }


def serialize_mailbox(m, *, can_read: bool, can_send: bool, can_approve: bool) -> dict:
    """A mailbox as the signed-in user may act on it.

    Rights are per user, so they are serialised alongside the mailbox rather than
    being a property of it -- the same mailbox is read-only for one person and
    sendable for another.
    """
    return {
        "id": m.id,
        "address": m.address,
        "displayName": m.display_name,
        "canRead": can_read,
        "canSend": can_send,
        "canApprove": can_approve,
    }


def serialize_folder(f: Folder) -> dict:
    return {
        "id": f.id,
        "name": f.name,
        "color": f.color,
        "createdAt": f.created_at.isoformat() if f.created_at else None,
    }
