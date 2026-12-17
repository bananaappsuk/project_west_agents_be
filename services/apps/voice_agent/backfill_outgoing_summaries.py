"""Re-write the summary of outgoing calls analysed before the model knew the direction.

Until the call's direction was given to the model, every call was summarised
as if the other party had rung Project West -- so an outgoing call could read
"Gussie contacted Project West ..." when Project West rang Gussie. New calls
are now summarised with their direction. This fixes the ones already saved.

For each outgoing call (`direction = 'outbound'`) whose analysis is done and
which has a transcript, it asks the agent factory to analyse the call again,
with its direction, exactly as a new call is analysed -- and keeps ONLY the
new summary.

What it does NOT do, deliberately:

  * change any column other than `summary` -- category, flags, route,
    priority, risk, sentiment, intent, extracted fields, the reply draft and
    its status, and the CRM status all stay exactly as they are;
  * tell the CRM anything -- the CRM's review items keep their summaries;
  * touch incoming calls, or calls whose direction is unknown;
  * re-transcribe anything -- the saved transcript is used.

Two steps, so a person reads every new summary before any is saved:

  1. Dry run (the default). Calls the model and writes old and new summaries
     to the review file given by --file. Nothing in the database changes.

         .venv/Scripts/python.exe backfill_outgoing_summaries.py --file C:/path/review.json

  2. Apply. Reads that same file and saves exactly the summaries in it -- the
     model is NOT called again, so what is saved is what was reviewed.

         .venv/Scripts/python.exe backfill_outgoing_summaries.py --file C:/path/review.json --apply

     A call is only updated if its summary is still the old one from the
     file and it is still an outgoing call, so a summary changed in the
     meantime is never overwritten. Safe to run more than once: a second run
     finds every summary already saved.

`--ext-id` (repeatable) limits either step to those calls, for trying a few
first. The review file holds call summaries, which are personal data: keep it
out of the repository and delete it when done.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sqlalchemy import select, update  # noqa: E402

from app import agent_client  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import Recording  # noqa: E402
from app.orchestration import CALL_PAYLOAD_FIELDS  # noqa: E402

OUTBOUND = "outbound"


def call_payload(row) -> dict:
    """What the model is sent: the same fields, built the same way, as the
    live analysis step in `orchestration.py` sends for a new call."""
    payload = {f: getattr(row, f, "") or "" for f in CALL_PAYLOAD_FIELDS}
    return {**payload, "direction": getattr(row, "direction", None) or ""}


def new_summary(result: dict) -> str:
    """The summary from an agent-factory response; "" if there is none."""
    analysis = (result or {}).get("analysis") or {}
    return str(analysis.get("summary") or "").strip()


def changes_to_apply(entries: list[dict], ext_ids: set[str]) -> list[dict]:
    """The reviewed entries that would change something: a non-empty new
    summary that differs from the old one, limited to `ext_ids` if given."""
    out = []
    for e in entries:
        if ext_ids and e.get("ext_id") not in ext_ids:
            continue
        new = (e.get("new_summary") or "").strip()
        if not new or new == (e.get("old_summary") or ""):
            continue
        out.append(e)
    return out


async def dry_run(path: str, ext_ids: set[str]) -> None:
    async with SessionLocal() as session:
        query = select(Recording).where(
            Recording.direction == OUTBOUND,
            Recording.analysis_status == "done",
        )
        if ext_ids:
            query = query.where(Recording.ext_id.in_(ext_ids))
        rows = list((await session.execute(query.order_by(Recording.call_date))).scalars())

    print(f"{len(rows)} outgoing call(s) with a finished analysis.")
    entries: list[dict] = []
    failed = skipped = 0
    for i, row in enumerate(rows, 1):
        if not (row.transcript or "").strip():
            skipped += 1
            print(f"  [{i}/{len(rows)}] {row.ext_id}: no transcript, skipped")
            continue
        try:
            result = await agent_client.analyze_call(call_payload(row))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  [{i}/{len(rows)}] {row.ext_id}: model call failed ({type(exc).__name__})")
            continue
        summary = new_summary(result)
        if not summary:
            failed += 1
            print(f"  [{i}/{len(rows)}] {row.ext_id}: model returned no summary")
            continue
        entries.append({
            "id": row.id,
            "ext_id": row.ext_id,
            "call_date": row.call_date,
            "old_summary": row.summary or "",
            "new_summary": summary,
        })
        print(f"  [{i}/{len(rows)}] {row.ext_id}: new summary ready")

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False, indent=2)
    print(
        f"\n{len(entries)} new summary(ies) written to {path}"
        f"\nfailed {failed}, skipped {skipped} -- these keep their current summary"
        "\nDry run: nothing saved. Read the file, then re-run with --apply."
    )


async def apply(path: str, ext_ids: set[str]) -> None:
    with open(path, encoding="utf-8") as fh:
        entries = json.load(fh)
    todo = changes_to_apply(entries, ext_ids)
    print(f"{len(todo)} summary(ies) to save from {path}.")

    saved = 0
    async with SessionLocal() as session:
        for e in todo:
            result = await session.execute(
                update(Recording)
                .where(
                    Recording.id == e["id"],
                    Recording.direction == OUTBOUND,
                    # Only if nobody has changed it since the dry run.
                    Recording.summary == (e.get("old_summary") or ""),
                )
                .values(summary=e["new_summary"].strip())
            )
            if result.rowcount:
                saved += result.rowcount
            else:
                print(f"  {e['ext_id']}: not saved -- already done, or changed since the dry run")
        await session.commit()
    print(f"\nsaved {saved}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", required=True, help="review file: written by the dry run, read by --apply")
    parser.add_argument("--apply", action="store_true", help="save the summaries in --file")
    parser.add_argument("--ext-id", action="append", default=[], help="limit to this call (repeatable)")
    args = parser.parse_args()
    ext_ids = set(args.ext_id)
    try:
        if args.apply:
            await apply(args.file, ext_ids)
        else:
            await dry_run(args.file, ext_ids)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
