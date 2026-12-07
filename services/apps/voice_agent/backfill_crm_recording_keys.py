"""Tell the CRM where the audio is, for calls submitted before it was sent.

Every call analysed from now on carries its recording's object key to the CRM
in `source_payload`, so the review screen can play the call back. Calls
submitted before that change have a `source_payload` without one, and nothing
in the ordinary flow will add it: the CRM collapses a repeat submission onto
the row that already exists, and the acting endpoints return that row
unchanged rather than rewriting a proposal nobody has decided on.

What does fill it is `POST /intake/activity`, which merges keys its row's
`source_payload` does not yet have (see `_fill_gaps` in the CRM's
`intake_staging_service`). So this re-posts the activity log for each call,
with the key, and nothing else.

Why a script rather than an endpoint: it runs once per deployment, against
rows that already exist, and it is not part of any flow. A permanent write
endpoint for it would be a permanent way to re-post submissions.

What it does NOT do, deliberately:

  * no re-analysis -- the model is not called, nothing is re-transcribed, and
    no analysis field on any row is touched. `POST /recordings/reprocess-
    analysis` is the thing that re-analyses, and this is not it;
  * no new review items -- the CRM collapses on (source_system, external_ref),
    which every one of these rows already has, so each post returns the
    existing row;
  * no change to a decided row -- a coordinator's approval or rejection is
    final, and `_fill_gaps` runs only on the undecided path.

Safe to run more than once: the second run merges keys that are already there,
which changes nothing.

    cd services/apps/voice_agent
    .venv/Scripts/python.exe backfill_crm_recording_keys.py          # dry run
    .venv/Scripts/python.exe backfill_crm_recording_keys.py --apply
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import select  # noqa: E402

from app import crm_sync  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import Recording  # noqa: E402


async def main(apply: bool) -> None:
    if not settings.crm_enabled:
        print("CRM sync is switched off. Nothing to do.")
        return

    async with SessionLocal() as session:
        rows = list(
            await session.scalars(
                select(Recording)
                .where(
                    Recording.audio_key.is_not(None),
                    Recording.audio_key != "",
                    # Only calls the CRM has already been told about: this
                    # fills a gap on an existing review item and must never be
                    # the thing that creates one.
                    Recording.activity_ref.is_not(None),
                )
                .order_by(Recording.created_at.desc())
            )
        )

    print(f"{len(rows)} call(s) have archived audio and a CRM activity.")
    if not apply:
        for row in rows[:5]:
            print(f"  would send {row.ext_id} -> {row.audio_key}")
        if len(rows) > 5:
            print(f"  ... and {len(rows) - 5} more")
        print("\nDry run. Re-run with --apply to send them.")
        return

    sent = failed = 0
    for row in rows:
        ref = await crm_sync._log_activity(
            # Required by the CRM's schema, and the row already has one from
            # the original submission -- this value is only used if the row
            # somehow does not, so a blank call_date must not send a null.
            occurred_at=(
                f"{row.call_date}T00:00:00Z"
                if row.call_date
                else datetime.now(timezone.utc).isoformat()
            ),
            summary=row.summary,
            # NO_ACTION, always. The outcome on the row was already reported
            # when the call was first submitted, and the CRM ignores a repeat
            # of it; claiming anything else here would be this script making a
            # statement about a call it has not looked at.
            outcome="NO_ACTION",
            outcome_reference=None,
            case_ref=None,
            # Left out on purpose. `_fill_gaps` never overwrites a value the
            # original submission supplied, so a name sent here would be
            # ignored -- and these rows hold a phone number under
            # `participant_name` precisely because it was supplied. Correcting
            # that is the CRM's own `tidy_participant_name`, which runs over
            # the same backlog from POST /admin/agent-activity/rematch.
            caller=None,
            phone=row.phone,
            duration=row.duration,
            ext_id=row.ext_id,
            source_payload=crm_sync._source_payload(row.agent, row.audio_key or ""),
        )
        if ref:
            sent += 1
        else:
            failed += 1
            print(f"  FAILED {row.ext_id}")

    print(f"\nsent {sent}, failed {failed}")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(apply="--apply" in sys.argv))
