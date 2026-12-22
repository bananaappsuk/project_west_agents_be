"""What either side said they would do, in the shape this service stores.

A normaliser, not an extractor. The extraction happens in the agent factory
(`llm.Commitment`, guarded by `_tidy_commitments`, which drops any entry whose
quote it cannot find in the transcript). What arrives here is that result after
a trip through HTTP and `json.loads`: plain dicts, from another service, whose
prompt will change again.

So this re-checks the shape at the boundary rather than trusting it, the same
way `schemas._extracted` re-checks `extracted` before showing it. A field added
upstream does not reach the column, a malformed entry is dropped rather than
stored, and nothing here raises: a bad commitment costs that commitment, not
the call it came in on.

The mail agent carries a copy of this module whose code is identical, as it
does of `case_review` and `crm_sync` -- the two services are deployed separately
and share no library. A coordinator reading the call queue and then the mail
queue must be shown the same judgement, so a change here belongs in both.

This module imports nothing, and in particular not `crm_sync`. Commitments are
not identifiers: the CRM matches a case on `identity_of`'s payload, and an
import between the two is the first step towards a promise arriving there as
though it were a way of recognising a family.

    .venv/Scripts/python.exe -m pytest tests/test_commitments_storage.py -q
"""

from __future__ import annotations

#: The keys kept from one commitment, and the order they are stored in. A
#: whitelist for the reason `schemas._EXTRACTED_KEYS` is one: this is JSON
#: written from a prompt that will change, and a field added upstream should not
#: land in a column nobody decided it should land in.
_KEYS = ("what", "owner", "owner_name", "due", "quote")

#: The only owners there are. Anything else -- a new value upstream, a model
#: returning prose -- reads as UNCLEAR, which is the honest answer: this service
#: does not know who owes it. Never dropped for a bad owner, because the promise
#: is still real and a coordinator can read the quote.
_OWNERS = frozenset({"US", "THEM", "UNCLEAR"})

#: Matches `_COMMITMENT_MAX_ITEMS` in the agent factory. Restated rather than
#: imported, like `case_review.CASE_BOUND_INTENTS` restates a set `crm_sync`
#: also holds: the services share no library with it. A list longer than this
#: has already been capped upstream, so this only bounds what a changed or
#: misbehaving factory could write.
MAX_ITEMS = 10

#: Bounds on the two prose fields, matching the factory's own.
_MAX_WHAT = 200
_MAX_QUOTE = 400


def commitments_of(analysis: dict) -> list[dict]:
    """The commitments in `analysis`, normalised for storage.

    `[]` for an analysis that carries none, for one whose value is not a list,
    and for one whose entries are all unusable -- all three mean the same thing
    to a reader: nothing was promised, or nothing survived being checked.

    An entry is kept only if it has both `what` and `quote`. Those two are what
    make it legible: without `what` there is no promise to show, and without
    `quote` there is nothing to show it rests on. `due` and `owner_name` are
    optional, because a promise with no deadline and no named person is still a
    promise.
    """
    raw = analysis.get("commitments")
    if not isinstance(raw, list):
        return []

    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue

        what = str(item.get("what") or "").strip()[:_MAX_WHAT]
        quote = str(item.get("quote") or "").strip()[:_MAX_QUOTE]
        if not what or not quote:
            continue

        owner = str(item.get("owner") or "").strip().upper()
        entry = {
            "what": what,
            "owner": owner if owner in _OWNERS else "UNCLEAR",
            "owner_name": str(item.get("owner_name") or "").strip()[:150],
            "due": str(item.get("due") or "").strip()[:10],
            "quote": quote,
        }
        out.append({k: entry[k] for k in _KEYS})
        if len(out) >= MAX_ITEMS:
            break

    return out


def open_commitments(commitments: list | None) -> list[dict]:
    """The entries Project West owes, soonest deadline first.

    The one reading this service does on its own behalf rather than for a
    screen, and the seam the daily review will need: "what have we promised
    that is still outstanding". Owner `US` only -- what the other party
    undertook is context for a coordinator, not work for the centre.

    Undated entries sort last rather than being dropped. A promise with no
    deadline is the easiest kind to forget, so it belongs on the list; it simply
    cannot be ranked against the dated ones.

    Nothing here knows whether a commitment was *kept* -- that needs evidence
    this service does not hold, and is the follow-through capability, not this.
    "Open" here means "recorded and owed by us", nothing stronger, and the name
    is the weakest one that is still true.
    """
    if not isinstance(commitments, list):
        return []
    ours = [
        c for c in commitments
        if isinstance(c, dict) and c.get("owner") == "US" and c.get("what")
    ]
    # "" sorts after any real date because every ISO date is shorter-or-equal in
    # ordering terms than a sentinel that starts past the digits; spelled out as
    # a tuple rather than relied on, so the intent survives a reader.
    return sorted(ours, key=lambda c: (not c.get("due"), c.get("due") or ""))
