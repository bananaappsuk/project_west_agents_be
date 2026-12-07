"""Getting a staff note to the CRM, and keeping trying until it lands.

One job, in its own module rather than inside `api.py`, because it has two
callers that must behave identically: the routes, which push as soon as
somebody saves, and the scheduler, which re-pushes whatever did not get
through.

Never raises. A CRM that is down must not cost somebody the note they just
wrote -- the save succeeds locally, the row stays marked dirty, and the sweep
carries it. That is the same rule `crm_sync` already follows for call
submissions: "a CRM problem only ever costs this one row's status".

Three states a row can be in, and they are deliberately distinguishable:

    crm_dirty  and not crm_locked  -> owed to the CRM, the sweep will carry it
    not dirty  and crm_synced_at   -> the CRM has the current version
    crm_locked                     -> a coordinator decided; we have stopped

`crm_locked` is set from the CRM's own answer, never guessed here. This
service cannot see a review status, and inferring one would be a second,
wronger copy of the CRM's rule.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select

from . import crm_client
from .config import settings
from .db import SessionLocal
from .models import InternalNote, Recording

log = logging.getLogger("voice_agent.internal_note_sync")

#: How many rows one sweep will carry. Each is an HTTP round trip to the CRM,
#: and a backlog that cannot be cleared in one pass is cleared over several --
#: the tick comes round every few minutes and the rows do not expire.
SWEEP_LIMIT = 25


def _payload(note: InternalNote, ext_id: str) -> dict:
    """What the CRM is sent. The note's whole current state, every time.

    `audio_key` is None when there is no take attached -- either none was ever
    recorded or somebody removed it -- and that is how a removal reaches the
    CRM: as an absent key rather than a separate instruction.
    """
    return {
        "external_ref": ext_id,
        "text": note.body or "",
        "audio_key": note.audio_key,
    }


async def push(recording_id: str) -> None:
    """Send one note to the CRM now. Never raises.

    Called straight after a save, so the common case -- a CRM that is up --
    lands immediately and the screen can say so. Anything else leaves the row
    dirty for the sweep, which is the whole reason the flag exists.

    Opens its own short session rather than taking the caller's: this makes an
    HTTP call, and a pooled connection must not be held across it. The same
    discipline `crm_sync` and the pipeline already follow.
    """
    if not settings.crm_enabled:
        return

    async with SessionLocal() as session:
        row = (
            await session.execute(
                select(InternalNote, Recording.ext_id)
                .join(Recording, Recording.id == InternalNote.recording_id)
                .where(InternalNote.recording_id == recording_id)
            )
        ).first()
        if row is None:
            return
        note, ext_id = row
        if note.crm_locked or not note.crm_dirty:
            return
        payload = _payload(note, ext_id)
        note_id = note.id

    await _deliver(note_id, payload)


async def sweep() -> dict[str, int]:
    """Re-send every note the CRM has not accepted yet. Never raises.

    Driven by the scheduler tick that already exists, so this adds no timer of
    its own. Returns counts for the log.

    Ordered oldest-first so a row that has been waiting longest goes first: a
    note nobody can see in the CRM is more useful delivered late than never,
    and a steady backlog should drain in order rather than starve its oldest
    entries.
    """
    if not settings.crm_enabled:
        return {"sent": 0, "locked": 0, "failed": 0, "examined": 0}

    async with SessionLocal() as session:
        rows = (
            await session.execute(
                select(InternalNote.id, InternalNote.body, InternalNote.audio_key,
                       Recording.ext_id)
                .join(Recording, Recording.id == InternalNote.recording_id)
                .where(
                    InternalNote.crm_dirty.is_(True),
                    InternalNote.crm_locked.is_(False),
                )
                .order_by(InternalNote.updated_at.asc())
                .limit(SWEEP_LIMIT)
            )
        ).all()

    if not rows:
        return {"sent": 0, "locked": 0, "failed": 0, "examined": 0}

    log.info("internal note sweep: %d note(s) owed to the CRM", len(rows))
    sent = locked = failed = 0
    for note_id, body, audio_key, ext_id in rows:
        outcome = await _deliver(
            note_id,
            {"external_ref": ext_id, "text": body or "", "audio_key": audio_key},
        )
        if outcome == "sent":
            sent += 1
        elif outcome == "locked":
            locked += 1
        else:
            failed += 1

    log.info(
        "internal note sweep done — %d sent, %d locked, %d failed",
        sent, locked, failed,
    )
    return {"sent": sent, "locked": locked, "failed": failed, "examined": len(rows)}


async def _deliver(note_id: str, payload: dict) -> str:
    """One attempt. Returns "sent", "locked" or "failed". Never raises.

    The row is re-read before it is written, rather than carrying an object
    across the HTTP call: somebody may have edited the note while the request
    was in flight, and marking that newer version clean would lose it. Only
    the row's sync state is touched here -- never its text or its key.
    """
    try:
        ack = await crm_client.put_internal_note(payload)
    except Exception as exc:  # noqa: BLE001 -- see the module docstring
        # The type only. An upstream error body can quote the note back at us,
        # and this one is staff discussing a family.
        log.warning(
            "internal note push failed for %s: %s", note_id, type(exc).__name__
        )
        return "failed"

    accepted = bool(ack.get("accepted"))
    async with SessionLocal() as session:
        note = await session.get(InternalNote, note_id)
        if note is None:
            return "failed"
        if accepted:
            # Clean only if nothing changed while the request was in flight.
            # `body`/`audio_key` are compared rather than a timestamp because
            # they are what was actually sent.
            if (note.body or "") == payload["text"] and note.audio_key == payload["audio_key"]:
                note.crm_dirty = False
            note.crm_synced_at = datetime.now(timezone.utc)
        else:
            # The CRM says a coordinator has decided it. Stop pushing, and
            # stop calling it dirty -- nothing is owed any more.
            note.crm_locked = True
            note.crm_dirty = False
            log.info(
                "internal note for %s is locked: %s",
                note_id, ack.get("message") or "the CRM has stopped accepting it",
            )
        await session.commit()

    return "sent" if accepted else "locked"
