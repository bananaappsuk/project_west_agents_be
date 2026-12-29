"""Which proposal kinds have already been raised for one communication.

Why this exists
---------------
`/intake/proposal` does not deduplicate. Every POST creates another row in a
coordinator's queue, which is the right default for the CRM -- it cannot know
whether a second proposal is a correction or a repeat -- but it makes the
caller responsible for not sending one twice, and the caller is us.

Re-analysis is routine here, not exceptional. `orchestration` says so itself,
where it guards the suggested case: "a re-analysis of an old call must not
demote a confirmed case back to a guess -- which is exactly what re-running the
backlog would otherwise do." That same re-run would raise every open commitment
and every unresolved match again, across 182 recordings and nearly 3,000
emails.

A repeated follow-up is noise. A repeated case match is worse: an unresolved
match is a standing condition, true until somebody settles it, so every re-run
adds another copy of a question nobody has answered yet -- and the lane those
land in exists precisely so that the unanswered ones are visible.

What it deliberately does not do
--------------------------------
It records that a kind was raised, not what was in it. A row saying
CALL_FOLLOW_UP was proposed does not say which promises it covered, so a call
whose analysis later finds a commitment it missed the first time will not raise
one. That is the trade, and it is the safe direction: a missed follow-up is
still in the transcript and still in `commitments`, while a queue of duplicates
buries the items that matter under copies of the ones already seen.

It also holds no opinion about whether a proposal was *decided*. A coordinator
who rejects a match has answered the question; nothing here re-asks it, and
nothing here would notice if they had not. Deciding lives in the CRM, which is
where the record of the decision belongs.

The voice agent carries a copy of this module whose code is identical, as it
carries copies of `crm_sync`, `case_review` and `commitments`: the two services
deploy separately and share no library. `test_proposals_raised` fails if the
two ever stop matching.

    .venv/Scripts/python.exe -m pytest tests/test_proposals_raised.py -q
"""

from __future__ import annotations

from datetime import datetime, timezone

#: The most kinds one row can record. There are four proposal kinds in the CRM
#: and a machine may raise three of them, so this cannot be reached by correct
#: behaviour; it is here so that a malformed stored value cannot grow without
#: bound on a row that is written on every re-analysis.
MAX_KINDS = 16


def already_raised(raised, kind: str) -> bool:
    """Whether `kind` has been proposed for this row before.

    False for anything unreadable, which is the direction that keeps working:
    a row whose column holds a string, a list or a null has no record of this
    kind being raised, and the worst that follows is one duplicate proposal.
    Treating unreadable as "already raised" would silently stop proposing
    altogether, and nothing would show that it had.
    """
    if not isinstance(raised, dict):
        return False
    return bool(str(raised.get(kind) or "").strip())


def with_raised(raised, kind: str, *, at: datetime | None = None) -> dict:
    """The column's new value, recording that `kind` has now been raised.

    Returns a new dict rather than mutating: the caller holds a value loaded
    from the database and may not write it, and a function that quietly edits
    its argument is the wrong shape for something called on a hot path and
    tested for what it returns.

    The timestamp is for a person reading the row, not for logic -- nothing
    reads it back. `already_raised` asks only whether there is a value there.
    """
    out = {k: v for k, v in raised.items() if isinstance(v, str)} if isinstance(raised, dict) else {}
    out[kind] = (at or datetime.now(timezone.utc)).isoformat()
    if len(out) > MAX_KINDS:
        # Keep the newest, and the one just set regardless of its age relative
        # to them -- it is the only entry here that is known to be true. Set
        # aside first rather than trimmed around, because trimming to the bound
        # and then putting it back is how this came to be one over the bound.
        # Only reachable from a stored value nothing here wrote.
        stamp = out.pop(kind)
        out = dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True)[: MAX_KINDS - 1])
        out[kind] = stamp
    return out
