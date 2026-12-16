"""Tell the CRM which way each call went, for calls sent before it stored that.

Every call analysed from now on carries `call_direction` on its activity log.
Calls the CRM already has were sent without one, so their review items say
nothing about direction -- and approving one of them would file an outgoing
call as INBOUND.

What fills it is `POST /intake/activity` again: for a call the CRM already
has, it fills empty columns and overwrites nothing (`_fill_gaps` in the CRM's
`intake_staging_service`). So this re-posts the activity log for each call
with its direction, and with every optional field left out, so the direction
is the only thing it can fill.

What it does NOT do, deliberately:

  * no re-analysis -- the model is not called and no row here is changed;
  * no change to anything already set in the CRM -- a direction already
    recorded there is kept, and no other column is sent;
  * no new review item -- the call's ask (referral, communication, change
    request) is not re-sent, so nothing new enters the review queue;
  * calls with no known direction are skipped, not sent as INBOUND.

Run `backfill_call_direction.py` first, so the calls here know their direction.

    cd services/apps/voice_agent
    .venv/Scripts/python.exe backfill_crm_call_direction.py                 # dry run
    .venv/Scripts/python.exe backfill_crm_call_direction.py --apply
    .venv/Scripts/python.exe backfill_crm_call_direction.py --apply --ext-id A --ext-id B

`--ext-id` (repeatable) limits it to those calls, for trying it on a few first.
Safe to run more than once: a second run finds the direction already there.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import select  # noqa: E402

from app import crm_client, crm_sync  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import Recording  # noqa: E402


def _occurred_at(row) -> str:
    """Required by the CRM's schema. Only stored if the CRM has no row for
    this call yet; for one it already has, it is ignored."""
    if row.call_started_at is not None:
        return row.call_started_at.isoformat()
    if row.call_date:
        return f"{row.call_date}T00:00:00Z"
    return datetime.now(timezone.utc).isoformat()


def _ext_ids(argv: list[str]) -> list[str]:
    out = []
    for i, arg in enumerate(argv):
        if arg == "--ext-id" and i + 1 < len(argv):
            out.append(argv[i + 1])
    return out


async def main(apply: bool, only: list[str]) -> None:
    if not settings.crm_enabled:
        print("CRM sync is switched off. Nothing to do.")
        return

    async with SessionLocal() as session:
        stmt = (
            select(Recording)
            .where(
                Recording.direction.is_not(None),
                # Only calls the CRM has already been told about.
                Recording.activity_ref.is_not(None),
            )
            .order_by(Recording.created_at.desc())
        )
        if only:
            stmt = stmt.where(Recording.ext_id.in_(only))
        rows = list(await session.scalars(stmt))
    await engine.dispose()

    inbound = sum(1 for r in rows if r.direction == "inbound")
    outbound = sum(1 for r in rows if r.direction == "outbound")
    print(f"{len(rows)} call(s) to send  (incoming {inbound}, outgoing {outbound})")
    if only:
        missing = sorted(set(only) - {r.ext_id for r in rows})
        if missing:
            print(f"  not found or no direction/activity yet: {', '.join(missing)}")

    if not apply:
        for row in rows[:5]:
            print(f"  would send {row.ext_id} -> {crm_sync.crm_direction(row.direction)}")
        if len(rows) > 5:
            print(f"  ... and {len(rows) - 5} more")
        print("\nDry run. Re-run with --apply to send them.")
        return

    filled = new = failed = 0
    for row in rows:
        payload = {
            "agent": "VOICE_AGENT",
            "contact_channel": "CALL",
            "occurred_at": _occurred_at(row),
            "summary": row.summary or "(no summary)",
            # NO_ACTION, as the recording-keys backfill does: this is not a
            # statement about the call's outcome, which was reported when it
            # was first submitted.
            "outcome": "NO_ACTION",
            "external_ref": row.ext_id,
            "call_direction": crm_sync.crm_direction(row.direction),
        }
        try:
            res = await crm_client.submit_activity(payload)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAILED {row.ext_id}: {type(exc).__name__}")
            continue
        if res.get("duplicate"):
            filled += 1
        else:
            # The CRM had no row for this call (e.g. a test database), so it
            # created a plain log entry. Reported so it is never a surprise.
            new += 1
            print(f"  {row.ext_id}: the CRM had no row for it; created log entry {res.get('activity_ref')}")

    print(f"\nsent to existing CRM rows {filled}, new CRM rows {new}, failed {failed}")


if __name__ == "__main__":
    asyncio.run(main(apply="--apply" in sys.argv, only=_ext_ids(sys.argv)))
