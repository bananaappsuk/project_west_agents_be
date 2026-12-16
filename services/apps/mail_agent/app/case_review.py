"""When a communication's case needs a coordinator, and why.

A reading rule, not a submission decision -- which is why it lives here and not
in `crm_sync`. That module decides what the CRM is told and is reachable from
exactly one place on purpose (AC-5, E-2: `test_single_crm_path`), so the screen
that shows a coordinator what to look at cannot be allowed to import it. This
module imports nothing, so the serializer and the alert queue can both share one
definition without either of them reaching the submission path.

The voice agent carries a copy of this module whose code is identical, as the
two services carry copies of `crm_sync` -- they are deployed separately and share
no library. A coordinator reading one queue and then the other must be shown the
same judgement, so a change here belongs in both.

`CASE_BOUND_INTENTS` restates a set `crm_sync` also holds. That duplication is
deliberate and is held in step by `test_case_review`, which asserts the two are
equal: an import would undo the separation this module exists to keep.

    .venv/Scripts/python.exe -m pytest tests/test_case_review.py -q
"""

from __future__ import annotations

#: Two candidates this close are a close call rather than a clear winner.
#: Mirrors `CLOSE_CALL_POINTS` in both agent UIs, and comes from the worked
#: example in `crm_sync.suggested_case` -- 87 against 81, which it calls a close
#: call -- so the gap a reader sees quoted in a comment and the gap this code
#: acts on are the same one.
CLOSE_CALL_POINTS = 10

#: The only band that settles a match on its own. Anything weaker needs a
#: person even when it is the only candidate the CRM found: "possible" is the
#: CRM telling us it is unsure, and passing that on as a filed case is exactly
#: the silent mislinking this guards against.
SETTLED_BAND = "likely"

#: Intents that only make sense against a case that already exists, so one of
#: these arriving with no case at all is a gap rather than a normal outcome. A
#: referral has no case yet by definition and a general enquiry may never have
#: one, so neither is missing anything when the CRM suggests nothing -- listing
#: them here instead would bury the real gaps under routine traffic.
#:
#: Equal to `crm_sync._COMMUNICATION_INTENTS`, and `test_case_review` fails if it
#: ever stops being: these are exactly the emails submitted as a communication,
#: so the set this expects a case for must not drift from the set that gets one.
CASE_BOUND_INTENTS = frozenset({"CASE_COMMUNICATION", "RESCHEDULE", "CANCEL"})

#: Why a communication needs a coordinator to look at its case. Two distinct
#: situations, deliberately not collapsed into one boolean: the CRM offered a
#: match that is too weak or too close to act on, versus the CRM offered
#: nothing at all for something that plainly concerns an existing case. The
#: first needs verifying, the second needs finding.
REVIEW_UNVERIFIED = "unverified_match"
REVIEW_UNMATCHED = "unmatched"


#: Submission states that mean the CRM was never asked. The same two
#: `api.CRM_DECIDED` leaves out, and for the same reason its comment gives:
#: "nothing was submitted for them". A communication the CRM never saw has not
#: failed to match a case -- it has not been offered one, which is a different
#: fact and belongs to the CRM status, not here. Without this the queue would
#: fill up on any deployment with the integration switched off, reporting a
#: configuration as a backlog of unmatched communications.
#: ("skipped" is no longer produced, but rows written before that change carry
#: it.)
NEVER_SUBMITTED = frozenset({"none", "skipped", ""})

def _points(value) -> float | None:
    """A confidence as points out of 100, or None when it cannot be read.

    Mirrors `confidenceLabel` in the agent UIs, including its convention that a
    value in (0, 1] is a fraction rather than a one-percent score: the CRM
    documents percentages, but a client sending 0.87 is likelier to mean 87%
    than 0.87%, and both UIs already read it that way.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    points = float(value)
    if points != points or points in (float("inf"), float("-inf")):
        return None
    if 0 < points <= 1:
        points *= 100
    if points < 0 or points > 100:
        return None
    return points


def is_suggestion(raw) -> bool:
    """Whether a stored `crm_case` holds a suggestion a reader could act on.

    The same three tests `schemas._crm_case` applies before serving the value,
    for the same reason: a suggestion with no `case_ref` names no case, so it
    is an absent opinion rather than a weak one. Kept in step by
    `test_case_review.TestTheSameSuggestionBothSides`, because an alert about a
    suggestion the panel refuses to show would send a coordinator to a screen
    with nothing on it.
    """
    return (
        isinstance(raw, dict)
        and raw.get("status") == "suggested"
        and bool(str(raw.get("case_ref") or "").strip())
    )


def match_is_ambiguous(raw: dict) -> bool:
    """Whether a suggested match is too weak or too close to act on unchecked.

    Ambiguous unless the CRM put it in the settled band *and* nothing came
    close behind it. An unreadable or absent confidence counts as ambiguous:
    the acceptance criterion is that ambiguous matches require verification, so
    where the evidence does not establish a clear winner the answer is a person,
    not an assumption.

    Caller's job to establish this is a suggestion at all (`is_suggestion`); a
    confirmation has already been verified and is never ambiguous.
    """
    if str(raw.get("band") or "").strip().lower() != SETTLED_BAND:
        return True
    top = _points(raw.get("confidence"))
    if not top:
        # Absent, unreadable, or a flat zero -- all three are the CRM declining
        # to put a number behind this, and none of them is support for acting on
        # it unchecked. Zero is tested here and not in `_points`, because zero on
        # a *runner-up* is a real and readable score that argues for a clear
        # winner, not against one.
        return True
    for other in raw.get("alternatives") or []:
        if not isinstance(other, dict):
            # Unreadable runner-up: it may well be the close one.
            return True
        runner_up = _points(other.get("confidence"))
        if runner_up is None or abs(top - runner_up) <= CLOSE_CALL_POINTS:
            return True
    return False


def case_review_reason(raw, intent: str, crm_status: str = "") -> str | None:
    """Why this communication's case needs a coordinator, or None if it does not.

    The single definition behind the alert queue, the list badge and the
    dashboard count, so none of the three can disagree with the others about
    what needs attention.

    None covers four different satisfactory outcomes, which is why it is not an
    error state: a coordinator has already confirmed the case, the CRM matched
    one clearly enough to stand, there was never a case to match (a new
    referral, a supplier, a general enquiry), or the CRM has not been asked yet.

    `crm_status` defaults to "" -- which reads as never submitted -- so that a
    caller who has not got it cannot accidentally be told something was
    unmatched. Anything the CRM has actually answered must pass its real status.
    """
    if isinstance(raw, dict) and raw.get("status") == "confirmed":
        return None
    if is_suggestion(raw):
        # A suggestion exists, so the CRM plainly was asked, whatever the
        # submission column now says. Checked before the status for that reason:
        # a stored opinion is evidence, and refusing to read it because a
        # callback has not landed yet would hide the one case most in need of a
        # person.
        return REVIEW_UNVERIFIED if match_is_ambiguous(raw) else None
    if (crm_status or "").strip().lower() in NEVER_SUBMITTED:
        return None
    if (intent or "").strip().upper() in CASE_BOUND_INTENTS:
        return REVIEW_UNMATCHED
    return None
