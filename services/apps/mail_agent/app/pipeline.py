"""Fetch → dedup → insert(skipped) → auto-analyze the latest slice → done/failed → record run.

DB connections are held only for short transactions; the slow IMAP fetch and LLM
analysis run with no connection checked out, so they can't starve the pool.

Fetching (import) and analyzing (the LLM call) are deliberately decoupled. A
first-ever sync on a mailbox with tens of thousands of emails would otherwise
mean tens of thousands of sequential LLM calls before anything is even usable —
hours of blocking, real cost, for history nobody's asked to see yet. Instead:
every fetched email is inserted immediately (fast, cheap, so the whole backlog
imports quickly and gracefully — see `_run`'s batching), but only the most
recent `_AUTO_ANALYZE_COUNT` not-yet-analyzed ones get an AI summary
automatically. Older ones sit at summary_status="skipped" — available on demand
via `analyze_backlog` (Settings' "Summarize previous 100") or a per-email retry
(api.py's /emails/{id}/retry-summary), never forced on the user.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import nh3
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import and_, or_, select
from sqlalchemy import update as sa_update

from . import (
    agent_client,
    commitments,
    crm_sync,
    crypto,
    graph_client,
    mail_client,
    proposal_log,
    restriction,
    sendgrid_client,
)
from .config import settings
from .db import SessionLocal
from .models import AgentConfig, AgentRun, Email, Mailbox
from .schemas import serialize_email

log = logging.getLogger("mail_agent.pipeline")


def _send_fn_for(provider: str):
    """Which client actually delivers a reply.

    Called from exactly one place: the `mail.send_reply` step handler in
    orchestration.py, which is the only code path that may send at all (see
    DECISIONS.md D10). It stays here rather than moving there because the choice
    is about this service's transport configuration, not about the workflow, and
    `test_no_ungated_send.py` asserts the single caller.

    Graph orgs always send via Graph (HTTP, already unaffected). IMAP orgs send
    via SendGrid's HTTP API instead of raw SMTP when configured, since raw SMTP
    can't succeed on a platform that doesn't route outbound SMTP traffic at all
    (see sendgrid_client.py) — falls back to raw SMTP when SendGrid isn't
    configured, for hosts where SMTP does work (e.g. local dev)."""
    if provider == "graph":
        return graph_client.send_reply
    if settings.sendgrid_api_key:
        return sendgrid_client.send_reply
    return mail_client.send_reply

# In-memory guard against two overlapping runs for the same org — a manual "Run
# now"/"Summarize previous 100" click and a cron tick landing at the same
# moment, or a double-click. Shared by fetch_and_process AND analyze_backlog, so
# the two can never race on the same org's rows. Only valid because this service
# runs as a single process (see run-all.ps1 — no --workers); the scheduler's own
# tick-pileup guard defers to this same set.
_running = False

# In-memory guard against two concurrent analyze attempts for the *same email* —
# a manual retry-summary click racing the sync's own post-fetch auto-analyze (or
# a double-click on Retry, since neither path is otherwise mutually exclusive
# with `_running` above). Without this, both calls independently flip the row to
# "pending", each runs its own LLM call, and whichever commits its result last
# wins regardless of which one actually succeeded — so a retry that visibly
# succeeds can be silently overwritten back to "failed" moments later by a
# slower losing attempt. Scoped per-email (not per-org, like `_running`) since
# analyzing unrelated emails in the same org concurrently is fine.
_analyzing: set[str] = set()


def is_analyzing(email_id: str) -> bool:
    return email_id in _analyzing

# A row stuck at summary_status="pending" past this age was picked up by an
# analysis pass that never finished it (crashed process, killed connection) —
# eligible for pickup again, same as a freshly-"skipped" row (see
# `_select_for_analysis`), rather than staying invisible forever.
_STUCK_PENDING_AFTER = timedelta(minutes=10)

# How many messages one fetch round pulls from the mailbox at a time. Small
# enough that a single batch's IMAP/Graph round trip stays fast and its progress
# commits to the DB promptly (visible to anyone polling GET /agent/status); the
# loop below just runs more rounds for anything beyond it.
_BATCH_SIZE = 100

# Safety ceiling on how many *new* emails a single run will import, even when
# the caller asked for everything (count=0). A mailbox with a bigger backlog
# than this simply continues on the next run — the sync watermark (see
# Mailbox.last_synced_uid/at) has already advanced past everything this run did
# handle, so nothing is lost or re-done. This is what keeps "the first sync on a
# mailbox with tens of thousands of emails" graceful: bounded, visible-progress
# batches across as many runs as it takes, never one multi-hour request.
_MAX_PER_RUN = 2000

# How many of the most-recently-received not-yet-analyzed emails a sync
# automatically summarizes, so the inbox is immediately useful without forcing
# an AI call on the entire imported backlog. Anything beyond this stays
# "skipped" until a manual catch-up (Settings' "Summarize previous 100", or a
# per-email retry) asks for more.
_AUTO_ANALYZE_COUNT = 50

# Default batch size for a manual backlog catch-up (see analyze_backlog).
_BACKLOG_ANALYZE_DEFAULT = 100

_ANALYZE_CONCURRENCY = 5


def is_running() -> bool:
    return _running


async def load_reply_policy() -> bool | None:
    """The org's auto-reply setting, or None if no mailbox is set up yet.

    This used to hand back send credentials as well, decrypting a mailbox secret
    on every analysis pass. It no longer needs to: auto-sending goes through the
    `mail.auto_reply` workflow (see orchestration.py), which resolves the mailbox
    and its credentials for the one email it is actually sending. Fewer places
    decrypting a stored secret is worth more than the query it saved.

    None still means "not configured", which callers turn into their own error --
    an analysis pass with no mailbox is a misconfiguration, not an empty result.
    """
    async with SessionLocal() as s:
        mailbox = await s.scalar(select(Mailbox))
        if not mailbox:
            return None
        cfg = await s.scalar(select(AgentConfig))
        return bool(cfg and cfg.auto_reply_enabled)


async def _select_for_analysis(limit: int) -> list[tuple[str, dict]]:
    """Picks the most recent `limit` emails eligible for analysis — freshly
    "skipped" ones first in effect, since ordering is by received date, but a
    stuck "pending" row from an interrupted earlier pass is just as eligible
    (see _STUCK_PENDING_AFTER) rather than sitting invisible forever. Marks
    what it picks as "pending" immediately, so the UI shows "summarizing…" for
    them while the LLM calls are in flight."""
    if limit <= 0:
        return []
    stale_cutoff = datetime.now(timezone.utc) - _STUCK_PENDING_AFTER
    async with SessionLocal() as s:
        rows = list(await s.scalars(
            select(Email)
            .where(
                or_(
                    Email.summary_status == "skipped",
                    and_(Email.summary_status == "pending", Email.created_at < stale_cutoff),
                ),
            )
            .order_by(Email.received_at.desc())
            .limit(limit)
        ))
        for e in rows:
            e.summary_status = "pending"
        await s.commit()
        return [(e.id, serialize_email(e)) for e in rows]


async def _count_skipped() -> int:
    async with SessionLocal() as s:
        rows = await s.scalars(select(Email.id).where(Email.summary_status == "skipped"))
        return len(list(rows))


async def analyze_and_persist(
    rows: list[tuple[str, dict]], *, auto_reply_enabled: bool,
    sem: asyncio.Semaphore | None = None, attachments_by_id: dict[str, list[dict]] | None = None,
) -> tuple[int, int, bool]:
    """Analyzes + persists a batch of (email_id, payload) pairs — the shared
    core used by a sync's post-fetch auto-analysis, a manual backlog catch-up,
    and the per-email retry button. Returns (analyzed_ok_count, high_priority_count, all_ok).

    `attachments_by_id`, when given, forwards each email's attachment bytes (never
    persisted to the row — see mail_client/graph_client) to the CRM alongside any
    referral/case-communication/reschedule detected in it. Only the initial sync's
    caller has these on hand — a backlog catch-up or a later retry has no way to
    recover attachment bytes for an already-stored row, so those calls omit it and
    a detected intent still files to the CRM, just without attachments."""
    if not rows:
        return 0, 0, True
    # Skip any email already being analyzed by a concurrent call — see
    # `_analyzing`'s docstring. Only ids we actually claim here get released in
    # the `finally` below, so a skipped id is left untouched for whichever call
    # already owns it to finish.
    rows = [(eid, p) for eid, p in rows if eid not in _analyzing]
    if not rows:
        return 0, 0, True
    claimed = [eid for eid, _ in rows]
    _analyzing.update(claimed)
    try:
        sem = sem or asyncio.Semaphore(_ANALYZE_CONCURRENCY)

        async def analyze(email_id: str, payload: dict) -> tuple[str, dict, bool, bool]:
            async with sem:
                try:
                    res = await agent_client.analyze_email(payload)
                    a = res.get("analysis") or {}
                    # Carried alongside the analysis rather than recomputed here —
                    # the agent owns the taxonomy and its routing table.
                    a["route"] = res.get("route") or ""
                    a["restricted"] = bool(res.get("restricted"))
                    log.info(
                        "analyzed uid=%s -> %s/%s route=%s%s",
                        payload.get("uid"), a.get("category"), a.get("priority"),
                        a["route"], " RESTRICTED" if a["restricted"] else "",
                    )
                    return email_id, a, bool(res.get("auto_sendable")), True
                except Exception as exc:
                    log.warning("analysis FAILED uid=%s: %s", payload.get("uid"), exc)
                    return email_id, {}, False, False

        results = await asyncio.gather(*(analyze(eid, p) for eid, p in rows))

        # Auto-send eligible replies via Graph or SMTP (matching the mailbox's read
        # provider) — NO DB connection held, same principle as the analyze step (a
        # slow network call must never sit inside an open transaction). `rows`'
        # serialized payloads already carry fromEmail/subject, so this needs no
        # extra DB read.
        payload_by_id = {eid: p for eid, p in rows}

        # Which of this batch are already restricted from the address they ARRIVED
        # at. Read once, outside the send loop, so no DB connection is held across a
        # network call.
        async with SessionLocal() as s:
            restricted_ids = set(
                (await s.scalars(
                    select(Email.id).where(
                        Email.id.in_([eid for eid, _ in rows]),
                        Email.restricted.is_(True),
                    )
                )).all()
            )
            # Which proposal kinds each of these rows has already had raised.
            # Read here, with the restricted ids and for the same reason, and
            # read at all because POST /intake/proposal does not deduplicate:
            # without it, re-running the backlog asks every unresolved
            # question again. See app/proposal_log.py.
            raised_by_id = dict(
                (await s.execute(
                    select(Email.id, Email.proposals_raised).where(
                        Email.id.in_([eid for eid, _ in rows])
                    )
                )).all()
            )

        async def maybe_send(email_id: str, a: dict, auto_sendable: bool, ok: bool) -> tuple[str, dict, bool, bool]:
            if not (ok and auto_reply_enabled and auto_sendable and a.get("needs_reply")):
                return email_id, a, ok, False
            # No autonomous substantive reply to safeguarding material, whichever
            # signal raised it: the arrival address (restricted_ids) or the
            # classifier (the flag on this result). A cleared human may still reply
            # by hand -- the bar is on the agent acting by itself, because nobody
            # with clearance has necessarily seen the item yet.
            if email_id in restricted_ids or restriction.FLAG_SAFEGUARDING in (a.get("flags") or []):
                log.info("auto-send withheld (restricted) email_id=%s", email_id)
                return email_id, a, ok, False
            payload = payload_by_id[email_id]
            async with sem:
                try:
                    # Through the orchestration workflow, not straight out of the
                    # door: the org's auto-reply setting is recorded as the
                    # authority for this send, the run is idempotent per email, and
                    # the attempt is audited either way. The eligibility decisions
                    # above are unchanged and still this function's own — the
                    # workflow applies its safeguarding checks on top of them.
                    #
                    # Imported here rather than at module scope because
                    # `orchestration` imports this module for `_send_fn_for`.
                    from . import orchestration

                    sent = await orchestration.auto_send_reply(
                        email_id, body=a.get("suggested_reply", "") or "",
                    )
                    if not sent:
                        log.info("auto-send did not complete uid=%s — falling back to draft",
                                 payload.get("uid"))
                    return email_id, a, ok, sent
                except Exception as exc:
                    log.warning("auto-send FAILED uid=%s: %s — falling back to draft", payload.get("uid"), exc)
                    return email_id, a, ok, False

        sent_results = await asyncio.gather(*(maybe_send(eid, a, auto_sendable, ok) for eid, a, auto_sendable, ok in results))

        # CRM forwarding — also NO DB connection held, same principle as analyze/
        # maybe_send above. A referral/communication submission (plus any attachment
        # upload ahead of it) is an HTTP call that can take seconds; running it here
        # rather than inside the persist transaction below means a slow or failing
        # CRM call can never hold a pooled connection open or roll back rows that
        # already finished processing.
        async def do_crm(
            email_id: str, a: dict, ok: bool
        ) -> tuple[str, str, str | None, str | None, list[dict], list[str]]:
            if not ok:
                return email_id, "none", None, None, [], []
            # Collected per email rather than shared, because these run
            # concurrently: a list appended to from several of them at once
            # would record the right number of proposals against the wrong
            # rows, which is worse than not recording them at all.
            raised_now: list[str] = []
            async with sem:
                status, ref, activity_ref, suggestions = await crm_sync.after_email_analysis(
                    payload_by_id[email_id],
                    {**a, "safeguarding_indicator": True} if email_id in restricted_ids else a,
                    (attachments_by_id or {}).get(email_id),
                    already_raised=raised_by_id.get(email_id),
                    on_raised=raised_now.append,
                )
                return email_id, status, ref, activity_ref, suggestions, raised_now

        crm_results = await asyncio.gather(*(do_crm(eid, a, ok) for eid, a, ok, _sent in sent_results))
        crm_by_id = {
            eid: (status, ref, activity_ref, suggestions)
            for eid, status, ref, activity_ref, suggestions, _raised in crm_results
        }
        raised_now_by_id = {eid: raised for eid, *_rest, raised in crm_results}

        high = 0
        async with SessionLocal() as s:
            for email_id, a, ok, sent in sent_results:
                e = await s.get(Email, email_id)
                if not e:
                    continue
                if ok:
                    e.summary = a.get("summary", "")
                    e.category = a.get("category", "") or "unclassified"
                    # Merge rather than assign. Ingestion may already have marked
                    # this row restricted from the address it ARRIVED at, and a
                    # plain assignment here would let the classifier silently undo
                    # that -- a message sent to safeguarding@ and classified as a
                    # routine enquiry would land in an open queue. Restriction only
                    # ratchets up; see restriction.py.
                    e.route, e.restricted, e.flags = restriction.apply_classification(
                        current_route=e.route,
                        current_restricted=bool(e.restricted),
                        alias_restricted=bool(e.restricted),
                        model_route=a.get("route"),
                        model_flags=list(a.get("flags") or []),
                    )
                    e.priority = a.get("priority", "Medium")
                    e.confidence = a.get("confidence", 0.0)
                    e.needs_reply = bool(a.get("needs_reply", False))
                    e.summary_status = "done"
                    if e.priority == "High":
                        high += 1
                    e.intent = a.get("intent") or "NONE"
                    # What either side said they would do. Recorded and nothing
                    # more: a commitment is not an identifier, so it is not
                    # routed through `crm_sync`, and nothing is submitted
                    # anywhere from it yet. See `commitments.py`.
                    e.commitments = commitments.commitments_of(a)
                    (
                        e.crm_status,
                        e.crm_reference,
                        e.activity_ref,
                        _suggestions,
                    ) = crm_by_id.get(email_id, ("none", None, None, []))
                    # Only ever a suggestion here, and only ever when the CRM
                    # offered one. A confirmation is written by `api.crm_callback`
                    # alone, from a coordinator's decision, and must not be
                    # overwritten by a later re-analysis of the same email: an
                    # agent's guess replacing a person's decision is the one
                    # direction this column must never move in.
                    _suggested = crm_sync.suggested_case(_suggestions)
                    if _suggested and (e.crm_case or {}).get("status") != "confirmed":
                        e.crm_case = _suggested
                    # What was actually raised this run, so the next analysis
                    # of this email does not raise it again. Only kinds that
                    # reached the CRM are here: a refused proposal is left
                    # unmarked on purpose, so it is retried rather than lost.
                    for _kind in raised_now_by_id.get(email_id) or []:
                        e.proposals_raised = proposal_log.with_raised(
                            e.proposals_raised, _kind
                        )

                    suggested_reply = a.get("suggested_reply", "") or ""
                    if not e.needs_reply:
                        pass  # reply_status stays "none"
                    elif sent:
                        e.draft_reply = suggested_reply
                        e.reply_status = "sent"
                        e.auto_sent = True
                    elif e.reply_status == "pending":
                        # A reply is already queued for approval and someone is
                        # deciding on it. Overwriting the status would show them a
                        # plain draft for a message that is actually waiting on a
                        # release, and overwriting the body would change the text
                        # they are being asked to approve. Keep both.
                        pass
                    else:
                        # Either not auto-sendable (needs a human), or the send
                        # attempt itself failed — either way, land it as a draft
                        # rather than losing the AI's suggested reply.
                        e.draft_reply = suggested_reply
                        e.reply_status = "draft"
                else:
                    e.summary_status = "failed"
            await s.commit()

        ok_count = sum(1 for _, _, ok, _ in sent_results if ok)
        all_ok = all(ok for _, _, ok, _ in sent_results)
        return ok_count, high, all_ok
    finally:
        _analyzing.difference_update(claimed)


async def analyze_backlog(count: int = _BACKLOG_ANALYZE_DEFAULT) -> dict:
    """Manually analyzes the next `count` not-yet-analyzed emails (most recent
    first among what's still "skipped") — Settings' "Summarize previous 100",
    repeatable to work through a backlog at the org's own pace/cost, and usable
    right away since it runs synchronously (bounded, unlike a full sync).

    Raises RuntimeError if a sync or another analyze pass is already running for
    this org, LookupError if no mailbox is configured yet."""
    global _running
    if _running:
        raise RuntimeError("a sync/analyze is already in progress")
    _running = True
    try:
        auto_reply_enabled = await load_reply_policy()
        if auto_reply_enabled is None:
            raise LookupError("no mailbox configured for this org")

        rows = await _select_for_analysis(count)
        ok, high, all_ok = await analyze_and_persist(
            rows, auto_reply_enabled=auto_reply_enabled,
        )
        remaining = await _count_skipped()
        log.info("analyze_backlog: analyzed=%d high=%d remaining=%d all_ok=%s", ok, high, remaining, all_ok)
        return {"analyzed": ok, "highPriority": high, "remaining": remaining, "allOk": all_ok}
    finally:
        _running = False


async def fetch_and_process(
    count: int = 0, *, sweep: bool = True, reset_watermark: bool = False,
) -> list[str]:
    """Returns the ids of newly-fetched emails.

    `count=0` (the default) means "everything not yet synced" — bounded per run
    only by `_MAX_PER_RUN` for safety, not by a fixed per-call cap. Pass a
    positive `count` to cap a single call explicitly.

    `reset_watermark=True` ignores the mailbox's stored sync watermark for this
    run, as if it had never been synced before — a full mailbox rescan (still
    deduped against what's already stored, so nothing is inserted twice), for
    recovery/audit use rather than normal operation.

    Only the most recent `_AUTO_ANALYZE_COUNT` imported-but-unanalyzed emails
    get an AI summary automatically — see this module's docstring for why.

    Raises RuntimeError if a run for this org is already in progress.

    Runs as a background task (see api.py's /emails/fetch) rather than being
    awaited inline by an HTTP request — a full sync can take minutes (or, on a
    large backlog, span several runs), far longer than any request should stay
    open. An `AgentRun` row is created up front with status="running" and its
    progress counters update after every batch, so any page can poll GET
    /agent/status to see live progress, regardless of which page issued the
    request or whether that page is even still mounted."""
    global _running
    if _running:
        raise RuntimeError("a sync is already in progress")
    _running = True

    async with SessionLocal() as s:
        run = AgentRun(status="running")
        s.add(run)
        await s.commit()
        run_id = run.id
    log.info("fetch start: count=%d sweep=%s reset_watermark=%s run=%s", count, sweep, reset_watermark, run_id)

    try:
        return await _run(count, sweep, reset_watermark, run_id)
    except Exception as exc:
        log.exception("fetch FAILED: run=%s", run_id)
        async with SessionLocal() as s:
            r = await s.get(AgentRun, run_id)
            if r:
                r.status = "failed"
                r.error_message = str(exc)[:2000]
                await s.commit()
        raise
    finally:
        _running = False


async def _known_uids(uid_validity: str | None) -> set[str]:
    """UIDs already stored for this org, scoped to the *current* UID epoch
    (`uid_validity`) plus any legacy rows that pre-date the uid_validity column
    (NULL — those never had an epoch recorded, so they're included unconditionally
    as a conservative belt-and-suspenders: excluding them could only ever risk a
    duplicate insert of already-known mail, never a silent loss). Scoping by
    epoch is what lets a genuinely new message reuse a UID number a *prior* IMAP
    UIDVALIDITY era already used without being wrongly treated as a duplicate —
    see models.py's Email.uid_validity."""
    async with SessionLocal() as s:
        return set(await s.scalars(
            select(Email.uid).where(
                or_(Email.uid_validity == uid_validity, Email.uid_validity.is_(None)),
            )
        ))


async def _run(count: int, sweep: bool, reset_watermark: bool, run_id: str) -> list[str]:
    # 1) short txn: read mailbox creds + org config + the sync watermark
    async with SessionLocal() as s:
        mailbox = await s.scalar(select(Mailbox))
        if not mailbox or not mailbox.enabled:
            log.warning("fetch aborted: no enabled mailbox")
            raise LookupError("no mailbox configured for this org")
        mailbox_id = mailbox.id
        sync_epoch = mailbox.sync_epoch
        provider = mailbox.provider
        if provider == "graph":
            creds = {
                "tenant_id": mailbox.tenant_id,
                "client_id": mailbox.client_id,
                "client_secret": crypto.decrypt(mailbox.client_secret_enc),
                "mailbox": mailbox.username,
            }
        else:
            creds = {
                "imap_host": mailbox.imap_host,
                "imap_port": mailbox.imap_port,
                "username": mailbox.username,
                "password": crypto.decrypt(mailbox.password_enc),
            }
        # No send credentials are read here any more. The auto-send branch below
        # went through the orchestration workflow, which resolves the sending
        # mailbox per email rather than fixing one for the whole run.
        cfg = await s.scalar(select(AgentConfig))
        auto_reply_enabled = bool(cfg and cfg.auto_reply_enabled)

        since_uid = None if reset_watermark else mailbox.last_synced_uid
        since_at = None if reset_watermark else mailbox.last_synced_at
        # NULL on both means this mailbox has never been synced (or a rescan was
        # requested) — nothing to narrow by, so the first batch below naturally
        # pulls from the very start of the mailbox's history.

        # The UID epoch dedup is currently scoped to (see _known_uids/Email.uid_validity).
        # Graph ids need no server-side epoch tracking, but are still namespaced by
        # `sync_epoch` (a fixed "graph" sentinel, undifferentiated across mailbox
        # generations, risked a stale-account's Graph rows being lumped in with a
        # newly-connected one, same class of bug as the IMAP case below — see
        # Mailbox.sync_epoch's docstring). For IMAP, None means no baseline
        # established yet for this generation (first sync ever, or the first since
        # Settings pointed this mailbox at a different account); the batch loop
        # below adopts whatever the server reports as the baseline the first time
        # it sees one, folding in `sync_epoch` so that baseline can never collide
        # with a prior generation's epoch even if the server's own report does.
        current_uid_validity = f"{sync_epoch}:graph" if provider == "graph" else mailbox.uid_validity

    sem = asyncio.Semaphore(_ANALYZE_CONCURRENCY)
    all_new_ids: list[str] = []
    total_fetched = total_processed = total_archived = 0
    swept = False
    batch_num = 0
    # Attachment bytes never persist to a row (see mail_client/graph_client) — held
    # here only long enough to reach analyze_and_persist's CRM-forwarding step below,
    # keyed by the email id assigned at insert time.
    attachments_by_id: dict[str, list[dict]] = {}

    # --- import phase: fetch + dedup + insert(skipped) + sweep + advance watermark ---
    while True:
        batch_num += 1
        batch_cap = min(count, _BATCH_SIZE) if count else _BATCH_SIZE
        known_uids = await _known_uids(current_uid_validity)

        if provider == "graph":
            messages, watermark_advance = await run_in_threadpool(
                graph_client.fetch_latest, count=batch_cap, known_uids=known_uids, since_at=since_at, **creds
            )
        else:
            messages, watermark_advance, fetched_uid_validity = await run_in_threadpool(
                mail_client.fetch_latest, count=batch_cap, known_uids=known_uids, since_uid=since_uid, **creds
            )
            # Namespaced by `sync_epoch` (see Mailbox.sync_epoch's docstring) —
            # never compare/adopt/persist the server's raw report directly.
            namespaced_uid_validity = f"{sync_epoch}:{fetched_uid_validity}" if fetched_uid_validity else None
            if namespaced_uid_validity and namespaced_uid_validity != current_uid_validity:
                # The epoch this batch just fetched under doesn't match what
                # `known_uids` (computed above, before this fetch) was scoped to —
                # either a real IMAP UIDVALIDITY reset (mailbox rebuild/migration on
                # the server) with `current_uid_validity` a stale real value, or this
                # mailbox has no *stored* baseline yet (`current_uid_validity` is
                # None: a first-ever sync, or a mailbox whose watermark was just
                # reset because Settings pointed it at a different account) while
                # rows already exist in the DB under a real epoch — e.g. switching
                # back to a previously-synced account, or an entirely different
                # mailbox that happens to report the same low UIDVALIDITY a fresh
                # mailbox typically starts at. Either way, `since_uid` (scoped to
                # the old/absent epoch) is meaningless now and this batch's
                # `messages` were deduped against the wrong `known_uids`, so they
                # can't be trusted — adopt the new epoch, persist it + clear the
                # watermark immediately (so a crash right after this doesn't lose
                # the update), and restart the loop to refetch (and re-dedup)
                # cleanly against the newly-adopted epoch.
                log.warning(
                    "sync epoch is now %s (was %s) — (re)establishing the sync "
                    "epoch and resetting the watermark so a stored UID under this epoch is "
                    "never mistaken for a new message, nor a new message silently dropped",
                    namespaced_uid_validity, current_uid_validity,
                )
                current_uid_validity = namespaced_uid_validity
                since_uid = None
                async with SessionLocal() as s:
                    mb = await s.get(Mailbox, mailbox_id)
                    if mb:
                        mb.uid_validity = current_uid_validity
                        mb.last_synced_uid = None
                    await s.commit()
                continue
        log.info("batch=%d: pulled %d message(s)", batch_num, len(messages))
        if not messages:
            break

        new: list[str] = []
        async with SessionLocal() as s:
            # Dedup against the same `known_uids` already fetched once above (and
            # already handed to the provider to skip) instead of a per-message
            # SELECT round trip — this loop used to issue one query per message
            # in the batch for what `known_uids` already tells us in memory.
            fresh = [m for m in messages if m["uid"] not in known_uids]

            if sweep and fresh and not swept:
                now = datetime.now(timezone.utc)
                # A bulk UPDATE, not a SELECT-then-mutate — the earlier ORM-load
                # form (`select(Email)...`) pulled every prior email's full body/
                # summary/draft_reply text over the wire just to flip two flags,
                # which is what was blowing through Neon's data-transfer quota on
                # every sweep. This flips the flags in the DB directly.
                result = await s.execute(
                    sa_update(Email)
                    .where(Email.archived_at.is_(None))
                    .values(archived_at=now, archived_by="cron")
                )
                total_archived = max(result.rowcount, 0)
                swept = True
                if total_archived:
                    log.info("sweep: archived %d prior email(s)", total_archived)

            for m in fresh:
                content_type = m.get("contentType", "text")
                body = m["body"]
                if content_type == "html":
                    # Server-side sanitization, ahead of the frontend's sandboxed
                    # iframe — defense in depth against a malicious sender's HTML.
                    body = nh3.clean(body)
                row = Email(
                    uid=m["uid"], uid_validity=current_uid_validity,
                    sender=m["from"], from_email=m["fromEmail"],
                    subject=m["subject"], body=body, content_type=content_type,
                    received_at=m["receivedAt"], summary_status="skipped",
                )
                s.add(row)
                await s.flush()
                new.append(row.id)
                attachments_by_id[row.id] = m.get("attachments") or []

            # Advance the watermark to what this batch *examined* (not just what
            # ended up fresh) — a transient single-message fetch failure or an
            # already-known message still counts as "looked at", so the next
            # batch/run doesn't re-scan it. Never regresses.
            mb = await s.get(Mailbox, mailbox_id)
            if mb and provider == "graph" and watermark_advance:
                if not mb.last_synced_at or watermark_advance > mb.last_synced_at:
                    mb.last_synced_at = watermark_advance
                since_at = mb.last_synced_at
            elif mb and watermark_advance:
                if not mb.last_synced_uid or int(watermark_advance) > int(mb.last_synced_uid):
                    mb.last_synced_uid = watermark_advance
                since_uid = mb.last_synced_uid
                if current_uid_validity:
                    mb.uid_validity = current_uid_validity

            run = await s.get(AgentRun, run_id)
            if run:
                run.fetched += len(messages)
                run.processed += len(new)
                run.archived = total_archived
            await s.commit()
        log.info("batch=%d: %d new email(s) after dedup", batch_num, len(new))

        total_fetched += len(messages)
        total_processed += len(new)
        all_new_ids.extend(new)

        if count and total_processed >= count:
            break
        if total_processed >= _MAX_PER_RUN:
            log.info(
                "hit the per-run import ceiling (%d) — remaining backlog continues on the next run",
                _MAX_PER_RUN,
            )
            break
        if len(messages) < batch_cap:
            break  # the mailbox had fewer than a full batch left — caught up

    # --- analysis phase: summarize only the most recent slice, once, after import ---
    rows = await _select_for_analysis(_AUTO_ANALYZE_COUNT)
    _, high, all_ok = await analyze_and_persist(
        rows, auto_reply_enabled=auto_reply_enabled, sem=sem,
        attachments_by_id=attachments_by_id,
    )

    async with SessionLocal() as s:
        run = await s.get(AgentRun, run_id)
        if run:
            run.high_priority = high
            run.status = "success" if all_ok else "partial"
        await s.commit()
    log.info(
        "run recorded: fetched=%d imported=%d analyzed=%d high=%d archived=%d run=%s",
        total_fetched, total_processed, len(rows), high, total_archived, run_id,
    )

    return all_new_ids
