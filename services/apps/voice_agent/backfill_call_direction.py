"""Fill in Incoming / Outgoing for calls saved before `recordings.direction` existed.

RingCentral (BT Cloud) has always sent each call's direction, but until
`direction` was added the fetch used it only to decide which party is the
caller and then dropped it. New calls now keep it. Calls already saved have
NULL, which the UI shows as "direction unknown".

This asks RingCentral's call log for those calls again -- metadata only, no
audio, no transcription, no model -- and copies each call's direction onto the
saved row whose `ext_id` matches.

What it does NOT do, deliberately:

  * touch any column other than `direction`;
  * overwrite a direction that is already set (only NULL rows are updated);
  * touch uploads or S3 calls (only `source_type = 'bt_cloud'` rows);
  * guess: a call RingCentral no longer returns, or returns without a
    recognisable direction, stays NULL;
  * tell the CRM anything.

Safe to run more than once: a second run finds nothing left to fill.

The call-log endpoint is rate-limited (the "heavy" group, about 10 requests a
minute), so pages are fetched 1000 at a time with a pause between them, and a
429 waits as long as RingCentral asks.

Apply migrate_add_direction.sql to the voice database first, once. Then:

    cd services/apps/voice_agent
    .venv/Scripts/python.exe backfill_call_direction.py          # dry run
    .venv/Scripts/python.exe backfill_call_direction.py --apply
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from app import bt_client, source_config  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import Recording, normalize_direction  # noqa: E402

PER_PAGE = 1000
PAUSE_BETWEEN_PAGES = 7.0   # seconds; keeps well under ~10 requests a minute
MAX_PAGES = 50              # a hard stop, so a looping `nextPage` cannot run forever


def _get(client: httpx.Client, url: str, token: str, params: dict | None) -> dict:
    """One call-log request, waiting out a 429 rather than failing on it."""
    for _ in range(5):
        r = client.get(url, headers={"Authorization": f"Bearer {token}"}, params=params)
        if r.status_code == 429:
            wait = float(r.headers.get("Retry-After") or 60)
            print(f"  rate limited; waiting {wait:.0f}s")
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("RingCentral kept rate-limiting the call log; try again later")


def _fetch_directions(server: str, token: str, date_from: str) -> dict[str, str | None]:
    """{call-log record id or recording id: 'inbound' | 'outbound' | None}.

    Both ids are keyed because `ext_id` is the record id, falling back to the
    recording id (see `bt_client._to_meta`).
    """
    out: dict[str, str | None] = {}
    url = f"{server}/restapi/v1.0/account/~/call-log"
    params: dict | None = {
        "view": "Detailed",
        "withRecording": "true",
        "dateFrom": date_from,
        "perPage": PER_PAGE,
    }
    with httpx.Client(timeout=60.0) as client:
        for page in range(1, MAX_PAGES + 1):
            body = _get(client, url, token, params)
            records = body.get("records") or []
            for rec in records:
                direction = normalize_direction(rec.get("direction"))
                if rec.get("id"):
                    out[str(rec["id"])] = direction
                rec_id = (rec.get("recording") or {}).get("id")
                if rec_id:
                    out.setdefault(str(rec_id), direction)
            print(f"  page {page}: {len(records)} call(s)")
            next_uri = ((body.get("navigation") or {}).get("nextPage") or {}).get("uri")
            if not next_uri or not records:
                break
            # The next-page URI already carries every query parameter.
            url, params = next_uri, None
            time.sleep(PAUSE_BETWEEN_PAGES)
        else:
            print(f"  stopped after {MAX_PAGES} pages")
    return out


async def main(apply: bool) -> None:
    cfg = source_config.load()
    if cfg.source_type != source_config.BT_CLOUD or not cfg.configured:
        print(f"The BT Cloud source is not configured ({cfg.reason or cfg.source_type}). Nothing to do.")
        return

    async with SessionLocal() as session:
        rows = list(
            await session.execute(
                select(Recording.id, Recording.ext_id, Recording.call_date).where(
                    Recording.source_type == source_config.BT_CLOUD,
                    Recording.direction.is_(None),
                )
            )
        )

    print(f"{len(rows)} BT Cloud call(s) have no direction yet.")
    if not rows:
        await engine.dispose()
        return

    days = [r.call_date for r in rows if r.call_date]
    try:
        earliest = min(date.fromisoformat(d[:10]) for d in days)
    except ValueError:
        earliest = date.today() - timedelta(days=90)
    # A day early, so a call near midnight in another timezone is not missed.
    date_from = f"{(earliest - timedelta(days=1)).isoformat()}T00:00:00.000Z"
    print(f"Asking RingCentral for calls since {date_from[:10]} ...")

    creds = cfg.creds
    server = bt_client._server(creds["endpoint"])
    directions = bt_client._with_token_retry(
        server, creds["client_id"], creds["client_secret"], creds["jwt"],
        lambda token: _fetch_directions(server, token, date_from),
    )

    found: dict[str, str] = {}
    unmatched = no_direction = 0
    for row in rows:
        if row.ext_id not in directions:
            unmatched += 1
        elif directions[row.ext_id] is None:
            no_direction += 1
        else:
            found[row.id] = directions[row.ext_id]

    inbound = sum(1 for d in found.values() if d == "inbound")
    outbound = sum(1 for d in found.values() if d == "outbound")
    print(
        f"\nmatched {len(found)}  (incoming {inbound}, outgoing {outbound})\n"
        f"not returned by RingCentral {unmatched}, returned without a direction {no_direction}"
        " -- these stay unknown"
    )

    if not apply:
        print("\nDry run. Re-run with --apply to save them.")
        await engine.dispose()
        return

    updated = 0
    async with SessionLocal() as session:
        for row_id, direction in found.items():
            result = await session.execute(
                update(Recording)
                .where(Recording.id == row_id, Recording.direction.is_(None))
                .values(direction=direction)
            )
            updated += result.rowcount or 0
        await session.commit()
    print(f"\nsaved {updated}")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(apply="--apply" in sys.argv))
