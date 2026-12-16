from __future__ import annotations

from datetime import datetime, timedelta, timezone

import hmac
import logging

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Response,
    status,
)
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from platform_orchestration import NotAuthorized, WorkflowState

from . import case_review, crypto, graph_client, mail_client, orchestration, pipeline, sync
from .config import settings
from .db import get_session
from .deps import mailbox_scope, require
from .mailbox_scope import MailboxScope
from .models import AgentConfig, AgentRun, Email, Folder, Mailbox
from .scheduler import _interval_minutes
from .schemas import (
    AgentConfigIn,
    FolderIn,
    FolderPatch,
    IdsIn,
    MailboxIn,
    MoveIn,
    ReplyIn,
    serialize_email,
    serialize_folder,
    serialize_mailbox,
)

router = APIRouter()

log = logging.getLogger("mail_agent.api")

READ = f"{settings.app_key}:emails.read"
WRITE = f"{settings.app_key}:emails.write"

#: How the CRM's review decision maps onto `Email.crm_status`. A status absent
#: from this table is not guessed at -- see `crm_callback`. Mirrors the voice
#: agent's map of the same name; the CRM sends both agents the same vocabulary.
CRM_STATUS_MAP: dict[str, str | None] = {
    "APPLIED": "sent",
    "REJECTED": "rejected",
    "APPLY_FAILED": "failed",
    # Decided, but the CRM has not carried it out yet; still waiting here too.
    "APPROVED": "pending_approval",
    "PENDING_REVIEW": "pending_approval",
    # Nothing was proposed, so there is nothing for this email to be waiting on.
    "NOT_REQUIRED": None,
}

#: States that mean the CRM has finished with a submission. Never overwritten by
#: a later "still waiting" callback. "none" and "skipped" are absent because
#: nothing was submitted for them, so a decision arriving later is news rather
#: than a regression.
CRM_DECIDED = frozenset({"sent", "rejected", "failed"})


def _secret_matches(presented: str, expected: str) -> bool:
    """Constant-time comparison of the shared callback secret.

    Compared as bytes, not as str: `hmac.compare_digest` rejects a str holding
    any non-ASCII character with a TypeError, so comparing the header directly
    turns a malformed request into a 500 and makes the endpoint look broken
    rather than simply unauthorised. Encoding both sides first compares bytes,
    which carries no such restriction and is still constant time.
    """
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


@router.get("/emails/by-ext/{ext_id:path}")
async def get_email_by_ext(
    ext_id: str,
    claims: dict = Depends(require(READ)),
    scope: MailboxScope = Depends(mailbox_scope),
    session: AsyncSession = Depends(get_session),
):
    """Find an email by the id its source gave it, rather than ours.

    The CRM only ever learns an email's `uid` (the Graph message id) -- that
    is what travels on every intake submission as `external_ref`. Our own id
    never leaves this service, so without this a coordinator reviewing an
    agent's summary had no way back to the email it came from.

    `:path` because a Graph message id contains characters that would
    otherwise end the URL segment.
    """
    stmt = select(Email).where(
        Email.uid == ext_id,
        # Mailbox-scoped like every other route that can reach a message. A
        # link from the CRM is not an entitlement: a coordinator following one
        # into a mailbox they cannot read must get the same nothing they would
        # get anywhere else, and the same 404 either way so the response does
        # not reveal that the email exists.
        Email.mailbox_id.in_(scope.readable),
    )
    if not scope.safeguarding:
        stmt = stmt.where(Email.restricted.is_(False))

    e = await session.scalar(stmt)
    if not e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "email not found")
    return serialize_email(e)


@router.post("/crm-callback", status_code=status.HTTP_204_NO_CONTENT)
async def crm_callback(
    body: dict,
    x_callback_secret: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
):
    """The CRM telling us what a coordinator decided about one submission.

    Since the CRM stopped creating records on submission, "we sent it" and
    "it exists" are different facts, and only the CRM knows when the second
    becomes true. Without this the inbox would show every email as awaiting
    approval for ever.

    Not behind the normal bearer auth: the caller is a server, not a signed-in
    user. It proves itself with a shared secret, compared with
    `hmac.compare_digest` so the comparison cannot be timed. An unset secret
    refuses everything rather than waving callers through -- this endpoint can
    change what the CRM state of an email says, so an unconfigured deployment
    must fail closed.
    """
    expected = settings.crm_callback_secret
    if not expected or not _secret_matches(x_callback_secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad callback secret")

    ext_id = (body.get("external_ref") or "").strip()
    if not ext_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "external_ref is required")

    e = await session.scalar(select(Email).where(Email.uid == ext_id))
    if not e:
        # Not an error worth retrying: the CRM holds submissions from both
        # agents and only one of them owns any given external_ref.
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    review_status = (body.get("review_status") or "").upper()
    # An unrecognised ack means the CRM knows something this agent does not, and
    # the safe reading stays "the decision has not been taken" -- it must never
    # be read as "created". So it maps to pending_approval rather than being
    # dropped, and then meets the same already-decided guard as everything else
    # below. That guard is the whole change here: the previous version wrote
    # pending_approval unconditionally, so an unrecognised status -- or a
    # duplicate delivery of an old one -- reverted an email a coordinator had
    # already applied back to "awaiting approval", discarding a recorded
    # decision on a court-facing record.
    if review_status not in CRM_STATUS_MAP:
        log.warning(
            "crm callback: unrecognised review_status %r for ext_id=%s, "
            "reading it as still waiting",
            review_status,
            ext_id,
        )
    target = CRM_STATUS_MAP.get(review_status, "pending_approval")
    if target is None:
        # A decision the CRM has not taken yet, or one with nothing to convey.
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if target == "pending_approval" and e.crm_status in CRM_DECIDED:
        # Out of order, or a duplicate of an older callback. An email that has
        # been applied or refused must not walk backwards to awaiting-review
        # because a retry arrived late.
        log.info(
            "crm callback: ext_id=%s already %s, not reverting to pending",
            ext_id,
            e.crm_status,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # Idempotent: the same callback delivered twice writes the same value.
    e.crm_status = target
    if target == "sent":
        e.crm_reference = body.get("applied_reference") or e.crm_reference
        # A person has decided. `case_ref` on the callback is the case they filed
        # it against, if it became a case record at all -- a referral becomes a
        # referral submission and carries none, which is why this is conditional
        # rather than assumed.
        #
        # This replaces any suggestion that was there. That is the whole point:
        # from here the screen says a coordinator confirmed this case, not that
        # the CRM guessed it.
        confirmed = (body.get("case_ref") or "").strip()
        if confirmed:
            case: dict[str, str] = {
                "status": "confirmed",
                "case_ref": confirmed,
                "at": datetime.now(timezone.utc).isoformat(),
            }
            # The CRM's own id for that case, which is what its case page
            # resolves -- the reference above is for a person to read, not for a
            # URL. Stored only when the CRM sent one, so the key is absent rather
            # than null on a callback from a CRM that predates it, and the screen
            # offers a link only when it has somewhere to point.
            case_id = str(body.get("case_id") or "").strip()
            if case_id:
                case["case_id"] = case_id
            e.crm_case = case

    await session.commit()
    log.info("crm callback ext_id=%s -> %s", ext_id, e.crm_status)
    return Response(status_code=status.HTTP_204_NO_CONTENT)




async def _get_email(session: AsyncSession, email_id: str, scope: MailboxScope) -> Email:
    """Fetch one email, scoped to the mailboxes this user may read.

    The mailbox filter is part of the query rather than a check applied to the
    result. An out-of-scope row therefore comes back as "not found" -- the same 404
    a non-existent id produces, deliberately. A 403 would confirm the email exists
    and that somebody else can see it, and for a system holding safeguarding
    material that inference is itself a leak.

    Restricted rows are excluded unless the user holds safeguarding clearance, for
    the same reason: absent, not redacted.
    """
    stmt = select(Email).where(
        Email.id == email_id,
        Email.mailbox_id.in_(scope.readable),
    )
    if not scope.safeguarding:
        stmt = stmt.where(Email.restricted.is_(False))
    e = await session.scalar(stmt)
    if not e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "email not found")
    return e


async def _scoped_emails(session: AsyncSession, ids: list[str], scope: MailboxScope):
    """The subset of `ids` this user may actually act on.

    A bulk action takes ids straight from the client, so an unfiltered
    `Email.id.in_(ids)` lets anyone act on any email in the system just by knowing
    its id. Out-of-scope ids are silently skipped rather than rejected: refusing the
    whole batch would tell the caller which ids exist in mailboxes they cannot see,
    and acting on them would be worse still.
    """
    stmt = select(Email).where(
        Email.id.in_(ids),
        Email.mailbox_id.in_(scope.readable),
    )
    if not scope.safeguarding:
        stmt = stmt.where(Email.restricted.is_(False))
    return list(await session.scalars(stmt))


# ---------- health ----------
@router.get("/health")
async def health():
    return {"status": "ok", "service": "mail_agent"}


# ---------- mailboxes ----------
@router.get("/mailboxes")
async def list_mailboxes(
    claims: dict = Depends(require(READ)),
    scope: MailboxScope = Depends(mailbox_scope),
    session: AsyncSession = Depends(get_session),
):
    """The shared mailboxes this user may act on, with their rights on each.

    Returned per user rather than as a fixed list: two people signing in see
    different sets, and the UI must not offer a mailbox the API would then refuse.
    Legacy and invisible mailboxes never appear -- pre-PW POC data is not part of
    the Project West workspace.
    """
    if scope.is_empty:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "you are not authorised for any mailbox - ask IT to add you to the "
            "relevant PW-Mailbox group",
        )
    rows = (await session.execute(
        select(Mailbox)
        .where(Mailbox.id.in_(scope.readable), Mailbox.visible.is_(True))
        .order_by(Mailbox.display_name)
    )).scalars().all()
    return [
        serialize_mailbox(
            m,
            can_read=True,
            can_send=m.id in scope.sendable,
            can_approve=m.id in scope.approvable,
        )
        for m in rows
    ]


# ---------- emails ----------
@router.get("/emails")
async def list_emails(
    mailboxId: str | None = None,
    claims: dict = Depends(require(READ)),
    scope: MailboxScope = Depends(mailbox_scope),
    session: AsyncSession = Depends(get_session),
):
    if scope.is_empty:
        # Explicit, not an empty list. A user authorised for nothing must see an
        # error they can act on, not an inbox that reads as "no mail today".
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "you are not authorised for any mailbox - ask IT to add you to the "
            "relevant PW-Mailbox group",
        )
    # `mailboxId` can only ever NARROW the authorised set -- scope.narrow() returns
    # an intersection, never the request itself. A crafted id for a mailbox the user
    # cannot read yields an empty result rather than widening their view.
    stmt = select(Email).where(
        Email.mailbox_id.in_(scope.narrow([mailboxId] if mailboxId else None))
    )
    if not scope.safeguarding:
        # Restricted items are absent from the list, the counts and the search --
        # not shown as a redacted placeholder. A visible "hidden item" marker would
        # itself disclose that a safeguarding matter exists for a family.
        stmt = stmt.where(Email.restricted.is_(False))
    rows = await session.scalars(stmt.order_by(Email.received_at.desc()))
    return [serialize_email(e) for e in rows]


@router.post("/emails/fetch", status_code=status.HTTP_202_ACCEPTED)
async def fetch_emails(
    background_tasks: BackgroundTasks,
    scope: MailboxScope = Depends(mailbox_scope),
    claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)
):
    """Run the hourly sync now instead of waiting for the next tick.

    Exactly what the scheduler runs — `sync.run_once`, across every approved
    mailbox — so "sync now" and the cron cannot drift apart in behaviour.

    It used to call `pipeline.fetch_and_process(count, sweep=True)`, which was
    correct when one mailbox existed and dangerous once six did. That path picks a
    single mailbox with a bare `select(Mailbox)`, so five of the six were never
    collected; and `sweep=True` issues one unfiltered
    `UPDATE emails SET archived_at = now()`, which would have emptied every queue
    in the tenant — including the drafts waiting for approval — on one click.

    Returns immediately: a run makes sequential LLM calls and takes far longer
    than a request should stay open. Poll GET /agent/status for progress; that is
    real server state, so it stays correct whichever page asked for the run.
    """
    if scope.is_empty:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "you are not authorised for any mailbox - ask IT to add you to the "
            "relevant PW-Mailbox group",
        )
    if pipeline.is_running():
        raise HTTPException(status.HTTP_409_CONFLICT, "a sync is already in progress")

    # Deliberately not narrowed to the caller's mailboxes. A sync is a tenant-wide
    # job the cron would run anyway; scoping it per user would mean the mail a
    # colleague is waiting for depends on who happened to press the button. The
    # scope check above is an authorisation gate, not a filter.
    background_tasks.add_task(sync.run_once)
    return {"status": "started"}


@router.post("/emails/move", status_code=status.HTTP_204_NO_CONTENT)
async def move_to_folder(body: MoveIn, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    rows = await _scoped_emails(session, body.ids, scope)
    for e in rows:
        e.folder_id = body.folderId
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/emails/archive", status_code=status.HTTP_204_NO_CONTENT)
async def archive_emails(body: IdsIn, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    now = datetime.now(timezone.utc)
    rows = await _scoped_emails(session, body.ids, scope)
    for e in rows:
        e.archived_at = now
        e.archived_by = "user"
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/emails/unarchive", status_code=status.HTTP_204_NO_CONTENT)
async def unarchive_emails(body: IdsIn, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    rows = await _scoped_emails(session, body.ids, scope)
    for e in rows:
        e.archived_at = None
        e.archived_by = None
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/emails/auto-reply", status_code=status.HTTP_204_NO_CONTENT)
async def generate_drafts(body: IdsIn, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    """Manual "generate a draft" action. Most emails already get an AI-drafted
    reply at analysis time (see pipeline.py) — this just surfaces it as a draft.
    Rows analyzed before that shipped have no draft_reply yet, so those fall back
    to a fixed template rather than leaving the button a no-op."""
    rows = await _scoped_emails(session, body.ids, scope)
    for e in rows:
        if not e.draft_reply:
            first = (e.sender or "there").split()[0]
            e.draft_reply = (
                f"Hi {first},\n\nThanks for reaching out regarding \"{e.subject}\". "
                "We've received your message and will get back to you shortly.\n\n"
                "Best regards,\nSupport Team"
            )
        e.reply_status = "draft"
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/emails/{email_id}/reply/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_reply(email_id: str, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    """Human-in-the-loop reject: the AI's draft isn't wanted. The draft stays on
    the row (for audit) but reply_status flips so it drops out of the review queue.

    Also rejects the approval run, if one is open. Otherwise dismissing a reply
    that had already been queued would leave the run sitting in the workflow
    review queue for someone else to approve -- the decision would have been taken
    and the gate would not know it.
    """
    e = await _get_email(session, email_id, scope)
    e.reply_status = "rejected"
    await session.commit()
    await orchestration.reject_open_run(
        email_id=email_id,
        principal=orchestration.principal_from_claims(claims),
        scope=scope,
        note="dismissed from the email review screen",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


#: Run states that mean "an attempt for this email is already in flight" rather
#: than "this reply was refused". A conflict, not an unprocessable entity: the
#: caller's correct response is to wait and watch the review queue, not to edit
#: the draft and submit it again.
_REPLY_IN_FLIGHT = frozenset({
    WorkflowState.CREATED,
    WorkflowState.RUNNING,
    WorkflowState.APPROVED,
    WorkflowState.RETRY_SCHEDULED,
})


def _reply_not_queued(run) -> HTTPException:
    """The status and reason for a reply that did not reach the approval gate.

    Collapsing every non-`awaiting_approval` state into "422, this reply cannot
    be sent" is what made the original fault undiagnosable. Three genuinely
    different outcomes came out as one message, two of them not refusals at all,
    and the fallback said nothing whatsoever: because the engine clears
    `last_error` on the way into `succeeded`, the state a user reached simply by
    replying twice to the same email produced a 422 with no reason in it, on a
    screen whose whole job is to explain why a draft is sitting unsent.
    """
    if run.state is WorkflowState.SUCCEEDED:
        # The reply this run carried has already gone out. Deliberately the same
        # wording as `prepare_reply`'s own refusal, which the frontend already
        # maps, so one situation reads as one message however it is arrived at.
        return HTTPException(
            status.HTTP_409_CONFLICT,
            "a reply has already been sent for this email",
        )

    if run.state in _REPLY_IN_FLIGHT:
        return HTTPException(
            status.HTTP_409_CONFLICT, "this reply is already being processed",
        )

    # A real refusal: `prepare` said no, a reviewer rejected it, the run was
    # cancelled, or it parked for someone to look at. `last_error` is a stable
    # code the UI maps to prose and the audit trail carries either way.
    #
    # The fallback names the run and its state rather than saying nothing. A
    # missing reason here is a bug, and the next one should be diagnosable from
    # the response alone instead of needing the database to find out which run
    # answered.
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        run.last_error
        or "this reply cannot be sent (run %s is %s)" % (run.id, run.state.value),
    )


@router.post("/emails/{email_id}/reply", status_code=status.HTTP_202_ACCEPTED)
async def send_reply(email_id: str, body: ReplyIn, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    """Submit a reply for approval. This route no longer sends.

    It used to: it took a body and put it on the wire, so anyone holding
    `emails.write` plus `can_send` released outbound mail with no approval record
    and no audit row. The approval workflow exists to be the record of who
    authorised a send, and an alternative route around it would have made that
    record optional, which is the same as not having it.

    So the semantics changed rather than the path: the same call now queues the
    reply and stops at the approval gate. Releasing it takes the `can_approve`
    grant on the mailbox -- a separate axis from `can_send`, already resolved by
    `mailbox_scope` -- through `POST /workflows/{run_id}/approve`.

    The path is kept (rather than removed in favour of
    `POST /workflows/reply-approval`) because it is what the deployed frontend
    calls, and a 404 there would break the review screen for anyone on a cached
    bundle. The two routes share one implementation, so neither can drift into a
    weaker rule than the other.

    202, not 204: something was accepted for later, which is exactly what the
    status code is for, and the body carries the run the caller now polls or
    approves.
    """
    e = await _get_email(session, email_id, scope)

    try:
        run = await orchestration.submit_for_approval(
            email_id=email_id,
            body=body.body,
            principal=orchestration.principal_from_claims(claims),
            scope=scope,
        )
    except NotAuthorized:
        # Consistent with _get_email: the caller must not learn whether an email
        # they cannot act on exists.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found") from None

    if run.state is not WorkflowState.AWAITING_APPROVAL:
        raise _reply_not_queued(run)

    # Distinct from "draft": a draft is waiting for someone to look at it, this is
    # waiting for someone to release it. The review UI needs to tell them apart.
    e.reply_status = "pending"
    if body.body:
        e.draft_reply = body.body
    await session.commit()

    return {
        "runId": run.id,
        "state": run.state.value,
        "replyStatus": e.reply_status,
    }


@router.post("/emails/{email_id}/retry-summary")
async def retry_summary(email_id: str, claims: dict = Depends(require(WRITE)), scope: MailboxScope = Depends(mailbox_scope), session: AsyncSession = Depends(get_session)):
    """(Re-)analyzes exactly this one email — the per-email "AI-summarize"
    action, for a "skipped" (never analyzed — see pipeline.py) or "failed" row
    alike. Goes through the same shared analyze_and_persist pipeline.py uses
    everywhere else, so this gets the full result (confidence, needs_reply,
    auto-reply draft, CRM sync, ...), not just summary/category/priority."""
    if pipeline.is_analyzing(email_id):
        # Already being analyzed by another call (a sync's own post-fetch
        # auto-analyze, a backlog catch-up, or a second click landing before the
        # first returned) — reject rather than racing it. Two concurrent
        # attempts would each flip the row to "pending" and run their own LLM
        # call, and whichever commits last wins regardless of which one
        # actually succeeded, so a retry that visibly succeeds could get
        # silently overwritten back to "failed" moments later.
        raise HTTPException(status.HTTP_409_CONFLICT, "this email is already being analyzed")
    e = await _get_email(session, email_id, scope)
    e.summary_status = "pending"
    payload = serialize_email(e)
    await session.commit()

    auto_reply_enabled = await pipeline.load_reply_policy()
    if auto_reply_enabled is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no mailbox configured")
    await pipeline.analyze_and_persist(
        [(email_id, payload)], auto_reply_enabled=auto_reply_enabled,
    )

    await session.refresh(e)
    return serialize_email(e)


@router.post("/emails/analyze-backlog")
async def analyze_backlog(
    count: int = 100, claims: dict = Depends(require(WRITE)),
    scope: MailboxScope = Depends(mailbox_scope),
    session: AsyncSession = Depends(get_session)
):
    """Settings' "Summarize previous 100" — manually analyzes the next `count`
    not-yet-analyzed emails (see pipeline.py: a sync only auto-analyzes the most
    recent slice, so older imported mail sits "skipped" until asked for).
    Bounded and synchronous (not backgrounded) — a 100-email batch finishes in
    well under the frontend's request timeout, so the button can just show its
    own "summarizing…" state and get a direct result back, no polling needed."""
    try:
        result = await pipeline.analyze_backlog(count)
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return result


# ---------- folders ----------
@router.get("/folders")
async def list_folders(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    rows = await session.scalars(select(Folder).order_by(Folder.created_at))
    return [serialize_folder(f) for f in rows]


@router.post("/folders", status_code=status.HTTP_201_CREATED)
async def create_folder(body: FolderIn, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    folder = Folder(name=body.name, color=body.color)
    session.add(folder)
    await session.commit()
    return serialize_folder(folder)


@router.put("/folders/{folder_id}")
async def update_folder(folder_id: str, body: FolderPatch, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    f = await session.scalar(select(Folder).where(Folder.id == folder_id))
    if not f:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "folder not found")
    if body.name is not None:
        f.name = body.name
    if body.color is not None:
        f.color = body.color
    await session.commit()
    return serialize_folder(f)


@router.delete("/folders/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_folder(
    folder_id: str,
    claims: dict = Depends(require(WRITE)),
    scope: MailboxScope = Depends(mailbox_scope),
    session: AsyncSession = Depends(get_session),
):
    # Contents move to All (folder_id = null) — never cascade-delete the emails.
    #
    # Restricted to the caller's own mailboxes: without that, deleting a folder
    # reaches across every mailbox in the tenant and clears the folder assignment on
    # mail the caller cannot see. It writes rather than reads, so it discloses
    # nothing, but it is still someone else's queue being modified.
    emails = await session.scalars(
        select(Email).where(
            Email.folder_id == folder_id,
            Email.mailbox_id.in_(scope.narrow(None)),
        )
    )
    for e in emails:
        e.folder_id = None
    f = await session.scalar(select(Folder).where(Folder.id == folder_id))
    if f:
        await session.delete(f)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- alerts ----------
@router.get("/alerts")
async def list_alerts(
    claims: dict = Depends(require(READ)),
    scope: MailboxScope = Depends(mailbox_scope),
    session: AsyncSession = Depends(get_session),
):
    # Filter in SQL rather than pulling every email (body/summary/draft_reply
    # included) over the wire just to discard most of them in Python.
    #
    # Three things raise an alert, per the brief: a safeguarding matter (§5.5 — an
    # "immediate restricted alert"), an item that could not be classified and so
    # needs a person (§5.8 exception queue), and anything High priority. The
    # safeguarding test is on `route` rather than `category` because the
    # cross-cutting indicator sends an item down the restricted route even when
    # its primary category is something else entirely.
    #
    # Scoped exactly like the mail list. An alert's `message` quotes the subject
    # line, so an unscoped query here hands someone the subjects of mail they are
    # not authorised to open -- which is the disclosure the mailbox check exists to
    # prevent, arriving by a different route. Empty scope returns no alerts rather
    # than raising: the user already gets the explicit "not authorised" error from
    # the mailbox list, and a second banner on the badge adds nothing.
    if scope.is_empty:
        return []
    stmt = select(Email).where(
        Email.mailbox_id.in_(scope.narrow(None)),
        or_(
            Email.priority == "High",
            Email.route == "safeguarding_restricted",
            Email.route == "exception",
        ),
    )
    # Restricted items keep raising an alert for anyone who may read the mailbox,
    # cleared or not -- that is the point of §5.5's immediate alert, and the message
    # below carries no detail. The email itself stays behind the clearance check.
    rows = await session.scalars(stmt)
    alerts = []
    for e in rows:
        restricted = e.route == "safeguarding_restricted"
        exception = e.route == "exception"
        if restricted:
            # Deliberately says nothing about the content. §7.2 restricts
            # safeguarding information to authorised staff, and Appendix E warns
            # against exposing sensitive detail in alerts — so the alert carries
            # a pointer, and the email itself stays behind the normal permission
            # check. The subject line is withheld for the same reason.
            alert_type, message = "safeguarding", "Restricted safeguarding item requires attention"
        elif exception:
            alert_type = "exception"
            message = f'Could not be classified, needs review: "{e.subject}"'
        else:
            alert_type, message = "priority", f'High-priority: "{e.subject}"'
        alerts.append({
            "id": f"a-{e.id}",
            "emailId": e.id,
            "type": alert_type,
            "message": message,
            "priority": "High" if restricted else e.priority,
            "flags": list(e.flags or []),
            "createdAt": e.received_at.isoformat() if e.received_at else None,
            "archived": e.archived_at is not None,
        })

    # Emails whose CASE needs a coordinator, which is a different question from
    # whether the email itself was escalated: a routine, correctly classified
    # email can still be filed against the wrong family, or against none at all.
    # Before this they were visible only by opening each email in turn, which is
    # not a review anybody performs -- the acceptance criterion is that no
    # communication is silently lost, and a record nobody can find has been lost
    # in every sense that matters.
    #
    # Scoped exactly like the query above, and for the same reason: the message
    # quotes the subject line, so an unscoped query here hands someone the
    # subjects of mail they are not authorised to open.
    #
    # A second query, column-projected, rather than widening the one above:
    # these rows are selected by intent and by having an opinion stored at all,
    # which on a healthy mailbox is most of them, and the first query pulls
    # whole emails. Projecting keeps body/summary/draft_reply out of it.
    review_rows = list(await session.execute(
        select(
            Email.id, Email.subject, Email.priority, Email.flags,
            Email.received_at, Email.archived_at, Email.crm_case, Email.intent,
            Email.restricted, Email.crm_status,
        ).where(
            Email.mailbox_id.in_(scope.narrow(None)),
            or_(
                Email.crm_case.isnot(None),
                Email.intent.in_(sorted(case_review.CASE_BOUND_INTENTS)),
            ),
        )
    ))
    for row in review_rows:
        if row.restricted:
            # Deliberately silent, and gated on the column rather than on
            # `route`: the restriction ratchet can mark an item from its arrival
            # address alone, leaving a restricted email whose route says
            # something else. Such an email already raises the restricted alert
            # above; a second entry quoting its subject and the family it may
            # belong to would disclose by the back door exactly what §7.2 keeps
            # behind the clearance check.
            continue
        reason = case_review.case_review_reason(row.crm_case, row.intent, row.crm_status)
        if reason is None:
            continue
        if reason == case_review.REVIEW_UNVERIFIED:
            message = f'Case match needs verifying before it can be relied on: "{row.subject}"'
        else:
            message = f'No case matched, and this email concerns an existing one: "{row.subject}"'
        alerts.append({
            # Not "a-{id}": an email can legitimately raise both an escalation
            # alert and this one, and two entries sharing an id would collide in
            # the UI's keyed list.
            "id": f"case-{row.id}",
            "emailId": row.id,
            "type": "case_match",
            "message": message,
            "priority": row.priority,
            "flags": list(row.flags or []),
            "createdAt": row.received_at.isoformat() if row.received_at else None,
            "archived": row.archived_at is not None,
        })
    return alerts


# ---------- agent status ----------
async def _get_config(session: AsyncSession) -> AgentConfig:
    cfg = await session.scalar(select(AgentConfig))
    if not cfg:
        cfg = AgentConfig(fetch_per_run=settings.fetch_per_run, enabled=settings.cron_enabled)
        session.add(cfg)
        await session.commit()
    return cfg


@router.get("/agent/status")
async def agent_status(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    cfg = await _get_config(session)
    runs = list(await session.scalars(select(AgentRun).order_by(AgentRun.run_at.desc())))
    last = runs[0] if runs else None

    daily: dict[str, dict] = {}
    for r in runs:
        day = r.run_at.date().isoformat()
        d = daily.setdefault(day, {"day": day, "processed": 0, "highPriority": 0})
        d["processed"] += r.processed
        d["highPriority"] += r.high_priority

    next_run = ""
    if cfg.enabled and last:
        next_run = (last.run_at + timedelta(minutes=_interval_minutes(cfg.cron_interval))).isoformat()

    return {
        "running": pipeline.is_running(),
        "config": {
            "cronInterval": cfg.cron_interval, "fetchPerRun": cfg.fetch_per_run, "enabled": cfg.enabled,
            "autoReplyEnabled": cfg.auto_reply_enabled,
        },
        "stats": {
            "totalRuns": len(runs),
            "lastRunAt": last.run_at.isoformat() if last else "",
            "nextRunAt": next_run,
            "lastFetchCount": last.fetched if last else 0,
            "totalFetched": sum(r.fetched for r in runs),
            # "Messages processed" (see KpiCard on the dashboard) means genuinely new,
            # deduped mail actually summarized — `fetched` is the raw per-run IMAP/Graph
            # scan count and can legitimately re-scan the same mailbox window run after
            # run without anything new arriving, so it isn't the right number to show.
            "totalProcessed": sum(r.processed for r in runs),
            "totalHighPriority": sum(r.high_priority for r in runs),
        },
        "history": [
            {"runAt": r.run_at.isoformat(), "fetched": r.fetched, "processed": r.processed,
             "highPriority": r.high_priority, "archived": r.archived,
             "status": r.status, "errorMessage": r.error_message}
            for r in runs[:5]
        ],
        "daily": sorted(daily.values(), key=lambda d: d["day"])[-7:],
    }


@router.put("/settings/agent")
async def update_agent_config(body: AgentConfigIn, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    cfg = await _get_config(session)
    if body.cronInterval is not None:
        cfg.cron_interval = body.cronInterval
    if body.fetchPerRun is not None:
        cfg.fetch_per_run = body.fetchPerRun
    if body.enabled is not None:
        cfg.enabled = body.enabled
    if body.autoReplyEnabled is not None:
        cfg.auto_reply_enabled = body.autoReplyEnabled
    await session.commit()
    return {
        "cronInterval": cfg.cron_interval, "fetchPerRun": cfg.fetch_per_run, "enabled": cfg.enabled,
        "autoReplyEnabled": cfg.auto_reply_enabled,
    }


# ---------- mailbox settings ----------
@router.get("/settings/mailbox")
async def get_mailbox(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    """Non-secret mailbox settings for prefilling the form. Password is never returned."""
    mb = await session.scalar(select(Mailbox))
    if not mb:
        return None
    return {
        "provider": mb.provider,
        "imapHost": mb.imap_host,
        "imapPort": mb.imap_port,
        "smtpHost": mb.smtp_host,
        "smtpPort": mb.smtp_port,
        "username": mb.username,
        "tenantId": mb.tenant_id,
        "clientId": mb.client_id,
        "clientSecretConfigured": bool(mb.client_secret_enc),
        "enabled": mb.enabled,
        "configured": True,
    }


@router.post("/settings/mailbox")
async def save_mailbox(body: MailboxIn, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    mailbox = await session.scalar(select(Mailbox))
    enc = crypto.encrypt(body.password.replace(" ", ""))  # app passwords are shown spaced; store without
    # clientSecret is write-only-if-changed: a blank value keeps whatever was already stored.
    client_secret_enc = (
        crypto.encrypt(body.clientSecret) if body.clientSecret
        else (mailbox.client_secret_enc if mailbox else None)
    )
    if mailbox:
        # Changing which mailbox we're pointed at (a different account/host, or a
        # provider switch) makes the stored sync watermark meaningless — it was
        # scoped to the *old* mailbox's UID numbering (IMAP) or timestamp cursor
        # (Graph). Left in place, the next sync narrows its search by that stale
        # cursor and comes back looking like nothing new ever arrived, even though
        # the new mailbox has never actually been synced. A password-only change
        # (import stays on the same account) must NOT reset this — that would
        # force a needless full rescan on every credential rotation.
        identity_changed = (
            mailbox.provider != body.provider
            or mailbox.username != body.username
            or (body.provider == "graph" and (
                mailbox.tenant_id != body.tenantId or mailbox.client_id != body.clientId
            ))
            or (body.provider != "graph" and mailbox.imap_host != body.imapHost)
        )
        mailbox.imap_host, mailbox.imap_port = body.imapHost, body.imapPort
        mailbox.smtp_host, mailbox.smtp_port = body.smtpHost, body.smtpPort
        mailbox.username, mailbox.password_enc, mailbox.enabled = body.username, enc, True
        mailbox.provider = body.provider
        mailbox.tenant_id, mailbox.client_id, mailbox.client_secret_enc = body.tenantId, body.clientId, client_secret_enc
        if identity_changed:
            mailbox.last_synced_uid = None
            mailbox.last_synced_at = None
            mailbox.uid_validity = None
            # New generation — see Mailbox.sync_epoch's docstring for why this
            # can't just rely on the provider reporting a fresh UIDVALIDITY.
            mailbox.sync_epoch = (mailbox.sync_epoch or 0) + 1
    else:
        session.add(Mailbox(
            imap_host=body.imapHost, imap_port=body.imapPort,
            smtp_host=body.smtpHost, smtp_port=body.smtpPort,
            username=body.username, password_enc=enc, enabled=True,
            provider=body.provider, tenant_id=body.tenantId, client_id=body.clientId,
            client_secret_enc=client_secret_enc,
        ))
    await session.commit()
    return {"ok": True}


@router.post("/settings/mailbox/test")
async def test_mailbox(body: MailboxIn, claims: dict = Depends(require(WRITE))):
    try:
        if body.provider == "graph":
            if not (body.tenantId and body.clientId and body.clientSecret):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "tenantId, clientId and clientSecret are required")
            await run_in_threadpool(
                graph_client.test_connection,
                tenant_id=body.tenantId, client_id=body.clientId, client_secret=body.clientSecret,
                mailbox=body.username,
            )
        else:
            await run_in_threadpool(
                mail_client.test_connection,
                imap_host=body.imapHost, imap_port=body.imapPort,
                username=body.username, password=body.password.replace(" ", ""),
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"connection failed: {exc}") from exc
    return {"ok": True}
