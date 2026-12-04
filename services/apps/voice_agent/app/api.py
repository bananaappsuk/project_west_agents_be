from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone

import hmac

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

# crm_sync is deliberately absent: `voice.submit_to_crm` inside the workflow
# is the only CRM submission path in this service (AC-5, E-2). agent_client
# stays for POST /recordings/upload, which analyses an uploaded file and --
# as it always has -- does not submit it to the CRM.
from . import agent_client, archive, bt_client, pipeline, s3_client, source_config, transcribe
from .config import settings
from .db import get_session
from .deps import require
from .models import AgentRun, Notification, Recording
from .schemas import (
    RelabelIn,
    ReplyDraftIn,
    serialize_notification,
    serialize_recording,
)

log = logging.getLogger("voice_agent.api")

# All voice endpoints live under /voice so they never collide with the mail agent's
# /settings, /agent, etc. at the gateway.
router = APIRouter(prefix="/voice")

READ = f"{settings.app_key}:recordings.read"
WRITE = f"{settings.app_key}:recordings.write"

_FREQ_MINUTES = {"hourly": 60, "every6h": 360, "daily": 1440}


async def _get_recording(session: AsyncSession, rec_id: str) -> Recording:
    r = await session.scalar(select(Recording).where(Recording.id == rec_id))
    if not r:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recording not found")
    return r


# ---------- recordings ----------
@router.get("/recordings")
async def list_recordings(
    status_filter: str = Query("all", alias="status"),
    claims: dict = Depends(require(READ)),
    session: AsyncSession = Depends(get_session),
):
    q = select(Recording).order_by(Recording.call_date.desc())
    if status_filter in ("new", "old"):
        q = q.where(Recording.status == status_filter)
    rows = await session.scalars(q)
    return [serialize_recording(r) for r in rows]


@router.get("/alerts")
async def list_alerts(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    """Mirrors mail_agent's GET /alerts: high-priority and high-risk calls, not a
    separate table — recomputed from the recordings themselves each time so it can
    never drift from what /voice/recordings actually shows."""
    # Filter in SQL rather than pulling every recording (transcript/summary/
    # ai_reply included) over the wire just to discard most of them in Python.
    # Matches mail_agent's /alerts now that both channels share one taxonomy: a
    # safeguarding call must raise the same restricted alert as a safeguarding
    # email (brief §5.5), and an unclassifiable one goes to the same exception
    # queue (§5.8). The safeguarding test is on `route`, not `category`, because
    # the cross-cutting indicator sends an item down the restricted route even
    # when its primary category is something else.
    rows = await session.scalars(
        select(Recording).where(
            or_(
                Recording.priority == "High",
                Recording.risk == "High",
                Recording.route == "safeguarding_restricted",
                Recording.route == "exception",
            ),
        )
    )
    alerts = []
    for r in rows:
        restricted = r.route == "safeguarding_restricted"
        title = r.label or r.caller or "Unknown caller"
        if restricted:
            # Carries no detail about the call, for the same reason the mail
            # equivalent withholds the subject line: §7.2 restricts safeguarding
            # information to authorised staff, so the alert is a pointer and the
            # recording itself stays behind the normal permission check.
            alert_type, message = "safeguarding", "Restricted safeguarding call requires attention"
        elif r.route == "exception":
            alert_type, message = "exception", f'Call could not be classified, needs review: "{title}"'
        elif r.risk == "High":
            alert_type, message = "risk", f'High-risk call flagged: "{title}"'
        else:
            alert_type, message = "priority", f'High-priority call: "{title}"'
        alerts.append({
            "id": f"a-{r.id}",
            "recordingId": r.id,
            "type": alert_type,
            "message": message,
            "priority": "High" if restricted else r.priority,
            "flags": list(r.flags or []),
            "createdAt": r.created_at.isoformat() if r.created_at else None,
        })
    return alerts


@router.get("/actions")
async def list_actions(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    """Backs the dashboard's "Actions to take" card: a focused list of recordings that
    need a human decision right now — an AI-drafted reply still awaiting approval, or a
    call flagged high-risk — as opposed to /alerts (broader: any high-priority OR
    high-risk call) or /stats (aggregate counts only, no actual items). Column-projected
    like /alerts and /stats, not full rows — see the comment on /alerts for why."""
    rows = list(await session.execute(
        select(
            Recording.id, Recording.label, Recording.caller, Recording.call_date,
            Recording.category, Recording.priority, Recording.risk,
            Recording.reply_status, Recording.needs_reply,
        ).where(
            or_(
                and_(Recording.needs_reply.is_(True), Recording.reply_status.in_(["pending", "edited"])),
                Recording.risk == "High",
            ),
        ).order_by(Recording.call_date.desc())
    ))
    items = []
    for r in rows:
        reasons = []
        if r.needs_reply and r.reply_status in ("pending", "edited"):
            reasons.append("reply")
        if r.risk == "High":
            reasons.append("risk")
        items.append({
            "id": r.id,
            "title": r.label or r.caller or "Unknown caller",
            "date": r.call_date,
            "category": r.category,
            "priority": r.priority,
            "risk": r.risk,
            "replyStatus": r.reply_status,
            "reasons": reasons,
        })
    return {"count": len(items), "items": items[:20]}


@router.post("/recordings/fetch", status_code=status.HTTP_202_ACCEPTED)
async def fetch_recordings(
    background_tasks: BackgroundTasks,
    count: int = 12,
    sweep: bool = True,
    claims: dict = Depends(require(WRITE)),
    session: AsyncSession = Depends(get_session),
):
    """Kicks off a fetch+analyze run in the background and returns immediately —
    a full sync can take minutes on a large batch (sequential LLM calls, 5 at a
    time), far longer than any request should stay open. Poll GET /voice/agent/status
    (its `running` flag) to know when it's done — that's real server state, so it
    stays correct no matter which page you're on."""
    # Checks that credentials are actually PRESENT, not merely that a row exists.
    # The old guard passed whenever a voice_settings row was enabled, and the
    # settings reader created one the moment anyone loaded the dashboard - so on a
    # fresh database this route fell through to BT Cloud's demo fallback and filled
    # it with fabricated recordings indistinguishable from real ones once stored.
    src = source_config.load()
    if not src.configured:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, src.reason)

    if pipeline.is_running():
        raise HTTPException(status.HTTP_409_CONFLICT, "a sync is already in progress")

    background_tasks.add_task(pipeline.fetch_and_process, count, sweep=sweep)
    return {"status": "started"}


@router.post("/recordings/backfill-audio", status_code=status.HTTP_202_ACCEPTED)
async def backfill_recording_audio(
    background_tasks: BackgroundTasks,
    limit: int = 50,
    claims: dict = Depends(require(WRITE)),
):
    """Copy audio into the archive for calls synced before archiving existed.

    Runs in the background like a sync: each recording is a download plus an
    upload, so a batch takes minutes. Re-run it until `stored` stops rising —
    rows drop out of the query as they are filled in, so it never repeats work.

    Only worth running while RingCentral still holds the originals; calls it has
    already aged out are counted as skipped and left alone.
    """
    if limit < 1 or limit > 500:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "limit must be between 1 and 500"
        )

    # Checked here as well as in the worker so an operator gets a straight
    # answer now, rather than a 202 followed by silence and a line in the log.
    arc = archive.load()
    if not arc.configured:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            arc.reason or "archiving is not configured",
        )
    if pipeline.is_backfilling():
        raise HTTPException(status.HTTP_409_CONFLICT, "a backfill is already in progress")

    background_tasks.add_task(pipeline.backfill_audio, limit)
    return {"status": "started", "limit": limit}


@router.post("/recordings/reprocess-analysis", status_code=status.HTTP_202_ACCEPTED)
async def reprocess_recording_analysis(
    background_tasks: BackgroundTasks,
    limit: int = 25,
    claims: dict = Depends(require(WRITE)),
):
    """Re-read calls analysed before the agent extracted who was calling.

    For the backlog: calls synced while identifying details were only pulled out
    of referrals, and while a call with no spoken case number was never sent to
    the CRM at all. This re-runs the analysis over the transcript already on the
    row -- no re-transcribing, no audio fetch -- which fills in `extracted` and
    submits the contact for review.

    Runs in the background like a sync, because each recording is a model call
    plus a CRM submission. Re-run it until `done` stops rising: a recording
    drops out once it has been reprocessed, so batches work through the backlog
    instead of repeating it.

    The default batch is small on purpose. These land in a coordinator's review
    queue, and a backlog arriving all at once is a queue nobody works through.
    """
    if limit < 1 or limit > 500:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "limit must be between 1 and 500"
        )
    if pipeline.is_reprocessing():
        raise HTTPException(
            status.HTTP_409_CONFLICT, "a reprocess is already in progress"
        )

    background_tasks.add_task(pipeline.reprocess_analysis, limit)
    return {"status": "started", "limit": limit}


@router.post("/recordings/upload")
async def upload_recording(
    file: UploadFile = File(...),
    save_audio: bool = Form(False),
    label: str | None = Form(None),
    claims: dict = Depends(require(WRITE)),
    session: AsyncSession = Depends(get_session),
):
    """Hand the agent an audio file directly instead of waiting on the cron sync.
    Reuses the same transcription + analysis steps the BT Cloud/S3 pipeline uses.
    `save_audio` opts into keeping the file for playback afterward — the default
    mirrors the rest of the product's discard-after-transcribe policy.

    It prefers the archive bucket (app/archive.py), which is where synced calls
    now keep their audio too, so an uploaded file and a RingCentral call end up
    in the same place. Where archiving is not configured it falls back to the
    older behaviour of writing into the S3 *source* bucket, which is only
    possible when the deployment reads its recordings from one.

    Unlike the sync pipeline, a failure here is reported rather than swallowed:
    somebody ticked a box and is waiting to hear whether it worked."""
    audio = await file.read()
    content_type = file.content_type or "audio/mpeg"
    transcript, segments = await run_in_threadpool(transcribe.transcribe_detailed, audio, content_type)

    source_type, ext_id = "upload", str(uuid.uuid4())
    audio_key: str | None = None
    if save_audio:
        arc = archive.load()
        if arc.configured:
            audio_key = await run_in_threadpool(
                archive.store_recording, ext_id, audio, content_type
            )
            if not audio_key:
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY,
                    "could not save audio to the archive bucket — see the service log",
                )
        else:
            src = source_config.load()
            if src.source_type != source_config.S3 or not src.configured:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "saving audio needs storage configured in the environment: "
                    "either the archive (ARCHIVE_AUDIO_ENABLED with ARCHIVE_BUCKET "
                    "and keys) or an S3 recording source (VOICE_SOURCE_TYPE=s3 "
                    "with S3_BUCKET and keys)",
                )
            ext = "wav" if "wav" in content_type else "mp3"
            key = f"uploads/{ext_id}.{ext}"
            try:
                await run_in_threadpool(
                    s3_client.upload_object,
                    key=key, body=audio, content_type=content_type,
                    **src.transcribe_creds,
                )
            except Exception as exc:
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"could not save audio: {exc}") from exc
            source_type, ext_id = "s3", key

    caller = file.filename or "Uploaded recording"
    try:
        res = await agent_client.analyze_call({
            "caller": caller, "phone": "", "agent": "Uploaded", "duration": "", "transcript": transcript,
        })
        a = res.get("analysis") or {}
        analysis_status = "done"
    except Exception as exc:
        log.warning("upload analysis FAILED: %s", exc)
        a, analysis_status = {}, "failed"

    row = Recording(
        ext_id=ext_id, source_type=source_type,
        label=(label or "").strip() or None,
        caller=caller, phone="", agent="Uploaded",
        call_date=date.today().isoformat(), duration="",
        transcript=transcript or "(no transcript available)",
        audio_key=audio_key,
        transcript_segments=segments,
        summary=a.get("summary", ""), category=a.get("category") or "unclassified",
        flags=list(a.get("flags") or []),
        route=a.get("route") or "exception",
        priority=a.get("priority", "Medium"), risk=a.get("risk", "Low"), sentiment=a.get("sentiment", "Neutral"),
        needs_reply=bool(a.get("needs_reply", False)), ai_reply=a.get("suggested_reply", "") or "",
        reply_status="pending" if a.get("needs_reply") else "none",
        analysis_status=analysis_status, status="new",
    )
    session.add(row)
    await session.commit()
    return serialize_recording(row)


#: What a CRM `review_status` means for a recording's `crm_status`.
#:
#: `None` is "acknowledge and change nothing". A status that is absent from
#: this map entirely is also left alone -- deliberately, because the previous
#: version mapped everything it did not recognise onto "pending_approval",
#: which meant a garbled or out-of-order delivery could show an applied
#: referral as still awaiting review.
CRM_STATUS_MAP: dict[str, str | None] = {
    "APPLIED": "sent",
    "REJECTED": "rejected",
    "APPLY_FAILED": "failed",
    # Decided, but the CRM has not carried it out yet; still waiting here too.
    "APPROVED": "pending_approval",
    "PENDING_REVIEW": "pending_approval",
    # Nothing was proposed, so there is nothing for this call to be waiting on.
    "NOT_REQUIRED": None,
}

#: States that mean the CRM has finished with a submission. Never overwritten
#: by a later "still waiting" callback. The vocabulary is `Recording.crm_status`
#: in models.py; "none" and "skipped" are absent because nothing was submitted
#: for them, so a decision arriving later is news rather than a regression.
#: ("skipped" is no longer produced -- every analysed call is submitted now --
#: but rows written before that change still carry it, and a callback about one
#: of them is still news.)
#:
#: `crm_sync._submission_outcome` already warns about the same failure in the
#: other direction: treating an old acknowledgement as "pending_approval"
#: files a record that genuinely exists as waiting for an approval nobody will
#: ever be asked for -- "silent, and only visible once somebody wonders why the
#: queue never empties".
CRM_DECIDED = frozenset({"sent", "rejected", "failed"})


def _secret_matches(presented: str, expected: str) -> bool:
    """Constant-time comparison of the shared callback secret.

    Compared as bytes, not as str: `hmac.compare_digest` rejects a str holding
    any non-ASCII character with a TypeError, so comparing the header directly
    turned a malformed request into a 500 and made the endpoint look broken
    rather than simply unauthorised. Encoding both sides first compares bytes,
    which carries no such restriction and is still constant time.
    """
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


@router.post("/crm-callback", status_code=status.HTTP_204_NO_CONTENT)
async def crm_callback(
    body: dict,
    x_callback_secret: str = Header(default=""),
    session: AsyncSession = Depends(get_session),
):
    """The CRM telling us what a coordinator decided about one submission.

    Since the CRM stopped creating records on submission, "we sent it" and
    "it exists" are different facts, and only the CRM knows when the second
    becomes true. Without this the dashboard would show every call as
    awaiting approval for ever.

    Not behind the normal bearer auth: the caller is a server, not a signed-in
    user. It proves itself with a shared secret, compared with
    `hmac.compare_digest` so the comparison cannot be timed. An unset secret
    refuses everything rather than waving callers through -- this endpoint can
    change what the CRM state of a call says, so an unconfigured deployment
    must fail closed.
    """
    expected = settings.crm_callback_secret
    if not expected or not _secret_matches(x_callback_secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad callback secret")

    ext_id = (body.get("external_ref") or "").strip()
    if not ext_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "external_ref is required")

    r = await session.scalar(select(Recording).where(Recording.ext_id == ext_id))
    if not r:
        # Not an error worth retrying: the CRM holds submissions from both
        # agents and only one of them owns any given ext_id. Acknowledged so
        # the CRM marks it delivered and stops retrying something that will
        # never match here.
        log.info("crm callback: no recording for ext_id=%s, acknowledged", ext_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    review_status = (body.get("review_status") or "").upper()
    if review_status not in CRM_STATUS_MAP:
        # Acknowledged but ignored. Writing a guessed state here is how a call
        # the CRM actually applied ends up displayed as still awaiting
        # approval: the previous version sent every unrecognised status to
        # "pending_approval", including on a duplicate delivery.
        log.warning(
            "crm callback: unrecognised review_status for ext_id=%s, no change",
            ext_id,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    target = CRM_STATUS_MAP[review_status]
    if target is None:
        # A decision the CRM has not taken yet, or one with nothing to convey.
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if target == "pending_approval" and r.crm_status in CRM_DECIDED:
        # Out of order, or a duplicate of an older callback. A call that has
        # been applied or refused must not walk backwards to awaiting-review
        # because a retry arrived late.
        log.info(
            "crm callback: ext_id=%s already %s, not reverting to pending",
            ext_id,
            r.crm_status,
        )
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # Idempotent: the same callback delivered twice writes the same value.
    r.crm_status = target
    if target == "sent":
        r.crm_reference = body.get("applied_reference") or r.crm_reference
        # A person has decided. `case_ref` on the callback is the case they
        # filed it against, if it became a case record at all -- a referral
        # becomes a referral submission and carries none, which is why this is
        # conditional rather than assumed.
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
            # resolves -- the reference above is for a person to read, not for
            # a URL. Stored only when the CRM sent one, so the key is absent
            # rather than null on a callback from a CRM that predates it, and
            # the screen offers a link only when it has somewhere to point.
            case_id = str(body.get("case_id") or "").strip()
            if case_id:
                case["case_id"] = case_id
            r.crm_case = case

    await session.commit()
    log.info("crm callback ext_id=%s -> %s", ext_id, r.crm_status)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/recordings/by-ext/{ext_id:path}")
async def get_recording_by_ext(
    ext_id: str,
    claims: dict = Depends(require(READ)),
    session: AsyncSession = Depends(get_session),
):
    """Find a call by the id its source gave it, rather than ours.

    The CRM only ever learns a recording's `ext_id` -- that is what travels on
    every intake submission as `external_ref`. Our own uuid never leaves this
    service, so without this a coordinator reviewing an agent's summary had no
    way back to the call it came from.

    Declared above GET /recordings/{rec_id}: that route would otherwise match
    "by-ext" as a recording id and 404 every link.

    `:path` because a BT Cloud ext_id can contain characters that would
    otherwise end the segment.
    """
    r = await session.scalar(select(Recording).where(Recording.ext_id == ext_id))
    if not r:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "recording not found")
    return serialize_recording(r)


@router.get("/recordings/{rec_id}")
async def get_recording(rec_id: str, claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    return serialize_recording(await _get_recording(session, rec_id))


@router.patch("/recordings/{rec_id}/label")
async def relabel_recording(
    rec_id: str, body: RelabelIn, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)
):
    """Rename a recording's display name — purely cosmetic (doesn't touch `caller`,
    which for a real call is the actual caller ID, not something to relabel)."""
    r = await _get_recording(session, rec_id)
    trimmed = body.label.strip()
    r.label = trimmed or None
    await session.commit()
    return serialize_recording(r)


async def _fetch_recording_audio(r: Recording) -> tuple[bytes, str]:
    """Re-fetches a recording's audio from its source on demand — nothing is stored
    locally (see pipeline.py: audio is discarded right after transcription). S3-sourced
    recordings are re-fetched from the bucket; BT Cloud recordings are re-fetched from
    RingCentral using a fresh/cached access token (see bt_client.fetch_audio) — only
    possible for recordings synced after content_uri started being captured, with a JWT
    still configured. Shared by GET .../audio (playback) and
    POST .../retry-analysis (re-transcribing a recording whose transcript never came
    through).

    Note it keys off the RECORDING's `source_type`, not the currently configured one:
    a row captured from a source the deployment has since moved away from has no
    retrievable audio, and must 404 rather than be fetched with the wrong credentials.

    The archive is tried first and is exempt from that rule: a stored copy is
    ours, addressed by a key on the row itself, so it stays playable however the
    deployment's source is configured now. A failure there falls through to the
    source rather than erroring, because an archive that is temporarily
    unreachable should not make audio that RingCentral still holds unplayable.
    """
    if r.audio_key:
        try:
            return await run_in_threadpool(archive.fetch, r.audio_key)
        except Exception as exc:
            log.warning("archive fetch failed for %s (%s): %s", r.id, r.audio_key, exc)

    src = source_config.load()
    if r.source_type != src.source_type or not src.configured:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "audio not available for this recording")

    if r.source_type == source_config.S3:
        try:
            return await run_in_threadpool(s3_client.download, key=r.ext_id, **src.transcribe_creds)
        except Exception as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"could not fetch audio: {exc}") from exc

    if r.source_type == source_config.BT_CLOUD:
        if not r.content_uri:
            # Captured before content_uri was recorded: there is no address to
            # re-fetch from, and no credential makes that retrievable.
            raise HTTPException(status.HTTP_404_NOT_FOUND, "audio not available for this recording")
        try:
            return await run_in_threadpool(
                bt_client.fetch_audio, content_uri=r.content_uri, **src.creds
            )
        except Exception as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"could not fetch audio: {exc}") from exc

    raise HTTPException(status.HTTP_404_NOT_FOUND, "audio not available for this recording")


@router.get("/recordings/{rec_id}/audio")
async def get_recording_audio(rec_id: str, claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    r = await _get_recording(session, rec_id)
    audio, content_type = await _fetch_recording_audio(r)
    return Response(content=audio, media_type=content_type)


@router.post("/recordings/{rec_id}/retry-analysis")
async def retry_analysis(rec_id: str, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    """(Re-)transcribes (if the transcript never came through) and (re-)analyzes
    exactly this one recording — the per-call "Generate summary" action, for a
    call whose transcript and/or summary is missing (source unreachable at sync
    time, the LLM call failed, OPENAI_API_KEY unset when it was first synced, ...).
    Re-fetches audio on demand the same way GET .../audio does — nothing is stored
    locally between syncs. Goes through the same fields the sync pipeline persists
    (summary/category/..., CRM sync), not just a bare re-transcribe."""
    if not pipeline.try_claim_analyzing(rec_id):
        # Already being analyzed by another call (the sync's own post-fetch
        # analyze step re-queuing this same stuck-pending row, or a second click
        # landing before the first returned) — reject rather than racing it. See
        # pipeline.py's `_analyzing` docstring for why a race here would let a
        # retry that visibly succeeds get silently overwritten back to "failed".
        raise HTTPException(status.HTTP_409_CONFLICT, "this recording is already being analyzed")
    try:
        r = await _get_recording(session, rec_id)
        transcript = r.transcript
        if not transcript or transcript == "(no transcript available)":
            audio, content_type = await _fetch_recording_audio(r)
            transcript, segments = await run_in_threadpool(
                transcribe.transcribe_detailed, audio, content_type
            )
            if not transcript:
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, "transcription returned no text for this recording")
            r.transcript = transcript
            r.transcript_segments = segments

        r.analysis_status = "pending"
        await session.commit()

        payload = {
            "ext_id": r.ext_id, "call_date": r.call_date, "caller": r.caller,
            "phone": r.phone, "agent": r.agent, "duration": r.duration, "transcript": transcript,
        }
        # The analysis and the CRM submission both happen inside the workflow
        # now (Ticket 3 AC-5). This endpoint no longer calls the Agent Factory
        # and no longer calls `crm_sync`: `voice.submit_to_crm` is the only
        # submission path in the service, which is what E-2 asks for.
        #
        # The response shape is unchanged -- `serialize_recording` of the row the
        # workflow persisted -- so the review UI needs no change. The 409 above
        # is unchanged too.
        #
        # `start_retry` allocates a *distinct* run for this deliberate retry,
        # under a transaction-scoped advisory lock, so two people pressing the
        # button at once produce one run and one refusal rather than two
        # submissions (Q-2).
        from .orchestration import (
            ALREADY_RUNNING,
            principal_from_claims,
            RecordingAuthorizationPort,
            build_orchestrator,
            start_retry,
        )
        from platform_orchestration import WorkflowState

        # The commit here is what makes a re-fetched transcript durable before
        # the workflow reads the row back.
        await session.commit()

        orchestrator = build_orchestrator(
            RecordingAuthorizationPort(settings.app_key)
        )
        outcome = await start_retry(
            orchestrator, rec_id, principal=principal_from_claims(claims)
        )
        if outcome is ALREADY_RUNNING:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "this recording is already being analyzed",
            )
        run = await orchestrator.run_to_completion(
            outcome.id, principal=principal_from_claims(claims)
        )
        if run.state is not WorkflowState.SUCCEEDED:
            log.warning(
                "retry-analysis workflow %s ended %s: %s",
                run.id, run.state.value, run.last_error,
            )

        await session.refresh(r)
        return serialize_recording(r)
    finally:
        pipeline.release_analyzing(rec_id)


# ---------- human-in-the-loop reply ----------
@router.post("/recordings/{rec_id}/reply/draft")
async def save_reply_draft(rec_id: str, body: ReplyDraftIn, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    r = await _get_recording(session, rec_id)
    r.ai_reply = body.body
    r.reply_status = "edited"
    await session.commit()
    return serialize_recording(r)


async def _set_reply_status(rec_id: str, new_status: str, session: AsyncSession) -> dict:
    r = await _get_recording(session, rec_id)
    r.reply_status = new_status
    await session.commit()
    return serialize_recording(r)


@router.post("/recordings/{rec_id}/reply/approve")
async def approve_reply(rec_id: str, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    return await _set_reply_status(rec_id, "approved", session)


@router.post("/recordings/{rec_id}/reply/reject")
async def reject_reply(rec_id: str, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    return await _set_reply_status(rec_id, "rejected", session)


@router.post("/recordings/{rec_id}/reply/send")
async def send_reply(rec_id: str, claims: dict = Depends(require(WRITE)), session: AsyncSession = Depends(get_session)):
    return await _set_reply_status(rec_id, "sent", session)


# ---------- dashboard stats ----------
@router.get("/stats")
async def stats(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    # Only the small classification columns these counts need — not full rows,
    # which would drag every recording's transcript/summary/ai_reply (the
    # largest columns in the schema) over the wire just to tally counters.
    rows = list(await session.execute(
        select(
            Recording.status, Recording.reply_status, Recording.risk,
            Recording.category, Recording.sentiment, Recording.agent,
        )
    ))
    src = source_config.load()

    # The controlled PW taxonomy (agent_factory/app/taxonomy.py). Listed here rather
    # than imported because the agent factory is a separate service — the frontend
    # holds the display labels, so this only needs the codes, in brief Reference 1's
    # own order. A breakdown row is emitted even at zero so the chart keeps a stable
    # set of series between refreshes.
    categories = [
        "general_enquiry", "new_referral", "referral_update", "returned_part_2",
        "case_correspondence", "payment_or_finance", "complaint", "safeguarding_concern",
        "report_or_document", "scheduling_change", "court_or_legal", "supplier_or_admin",
        "unclassified",
    ]
    sentiments = ["Positive", "Neutral", "Negative"]
    agents = sorted({r.agent for r in rows if r.agent})

    return {
        "total": len(rows),
        "new": sum(1 for r in rows if r.status == "new"),
        "pending": sum(1 for r in rows if r.reply_status == "pending"),
        "highRisk": sum(1 for r in rows if r.risk == "High"),
        # Healthy means the agent can actually reach a source, not merely that a
        # settings row exists. An unconfigured deployment reports Down.
        "syncStatus": "Healthy" if (settings.cron_enabled and src.configured) else "Down",
        "categoryBreakdown": [{"name": c, "count": sum(1 for r in rows if r.category == c)} for c in categories],
        "sentimentBreakdown": [{"name": s, "count": sum(1 for r in rows if r.sentiment == s)} for s in sentiments],
        "agentPerformance": [
            {
                "name": a,
                "total": sum(1 for r in rows if r.agent == a),
                "pending": sum(1 for r in rows if r.agent == a and r.reply_status == "pending"),
                "highRisk": sum(1 for r in rows if r.agent == a and r.risk == "High"),
            }
            for a in agents
        ],
    }


# ---------- recording source (read-only; configured in the environment) ----------
@router.get("/settings")
async def get_settings(claims: dict = Depends(require(READ))):
    """What recording source this deployment is pointed at, and whether it is usable.

    Read-only. The source is configured from environment variables and does not
    change at runtime (see source_config.py), so there is nothing here to write.
    Kept as a route because "is the JWT actually set on this environment?" is the
    first question asked when a sync produces nothing, and answering it from the
    service itself beats reading someone's deployment dashboard over their shoulder.

    Secrets are reported as booleans and never returned, not even partially.
    """
    return source_config.public_view()


# `POST /settings` and `POST /settings/test` are deliberately gone. They wrote
# credentials into the voice_settings row, which is no longer where the source is
# read from -- so keeping them would have let someone save a configuration that the
# running service then ignored. Connection problems now surface against the real
# deployed configuration: GET /settings reports whether it is complete, and
# POST /recordings/fetch refuses with the same reason when it is not.


@router.get("/notifications")
async def list_notifications(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    rows = await session.scalars(
        select(Notification).order_by(Notification.created_at.desc()).limit(30)
    )
    return [serialize_notification(n) for n in rows]


@router.post("/notifications/read-all", status_code=status.HTTP_204_NO_CONTENT)
async def mark_all_read(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    rows = await session.scalars(select(Notification).where(Notification.read.is_(False)))
    for n in rows:
        n.read = True
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- agent / cron status ----------
@router.get("/agent/status")
async def agent_status(claims: dict = Depends(require(READ)), session: AsyncSession = Depends(get_session)):
    src = source_config.load()
    enabled = settings.cron_enabled and src.configured
    runs = list(await session.scalars(select(AgentRun).order_by(AgentRun.run_at.desc())))
    last = runs[0] if runs else None

    daily: dict[str, dict] = {}
    for r in runs:
        day = r.run_at.date().isoformat()
        d = daily.setdefault(day, {"day": day, "processed": 0, "highRisk": 0})
        d["processed"] += r.processed
        d["highRisk"] += r.high_risk

    next_run = ""
    if enabled and last:
        interval = _FREQ_MINUTES.get(src.cron_frequency, 360)
        next_run = (last.run_at + timedelta(minutes=interval)).isoformat()

    return {
        "running": pipeline.is_running(),
        "config": {
            "cronFrequency": src.cron_frequency,
            "cronTime": src.cron_time,
            "enabled": enabled,
        },
        "stats": {
            "totalRuns": len(runs),
            "lastRunAt": last.run_at.isoformat() if last else "",
            "nextRunAt": next_run,
            "lastFetchCount": last.fetched if last else 0,
            "totalFetched": sum(r.fetched for r in runs),
            # See mail_agent's api.py for why this is `processed`, not `fetched`:
            # "fetched" is the raw per-run scan count, which can re-scan the same
            # window run after run with nothing new — "processed" is genuinely new.
            "totalProcessed": sum(r.processed for r in runs),
            "totalHighRisk": sum(r.high_risk for r in runs),
        },
        "history": [
            {"runAt": r.run_at.isoformat(), "fetched": r.fetched, "processed": r.processed,
             "highRisk": r.high_risk, "status": r.status, "errorMessage": r.error_message}
            for r in runs[:5]
        ],
        "daily": sorted(daily.values(), key=lambda d: d["day"])[-7:],
    }
