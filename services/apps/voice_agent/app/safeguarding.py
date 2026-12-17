"""May this caller see safeguarding-restricted recordings?

One question, one answer, because the Voice Agent had no answer to it at all.
`GET /recordings`, `GET /recordings/{id}` and `GET /recordings/{id}/audio` ran
on a flat `recordings.read` scope and applied no restriction filter, so every
signed-in reader could list a safeguarding disclosure, read its transcript and
download its audio. The policy those routes were written against is stated in
two places in this service and was enforced in neither of them:

  * `api.py`'s alerts route says the restricted alert "carries no detail about
    the call ... the recording itself stays behind the normal permission
    check";
  * `orchestration.RecordingAuthorizationPort.can_view` refuses a restricted
    recording to every human principal.

This module is that missing check.

**The same clearance as the Mail Agent, deliberately.** Clearance is read from
`safeguarding_clearance`, the table the Mail Agent writes from its own
access-resolver, and from membership of the same Entra group. One grant
therefore means the same thing in both channels, which is the requirement the
QA handover states for restricted routing: "the same taxonomy the Mail Agent
uses -- the channel must not change the outcome". A second, voice-only notion
of clearance would be a way for the two to disagree about one person.

**Read-only, and without a model.** The table belongs to the Mail Agent, which
owns its shape and its migrations. Declaring a second mapped class for it here
would put the table in this service's `create_all` as well, and two
declarations of one table are how schemas drift. A single `SELECT` asks all
this service needs to know and claims no ownership.

**Not an admin bypass.** `{app}:admin` opens the other endpoints in `deps.py`
and does not open this one, matching both `can_view` ("the administrative role
is not the clinical one") and the Mail Agent, where clearance is a group grant
rather than a scope. An administrator is not thereby a safeguarding lead.
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger("voice_agent.safeguarding")

#: The Entra group whose members hold safeguarding clearance. The same literal
#: as `mail_agent/app/access_resolver.py:SAFEGUARDING_GROUP_ID` -- copied rather
#: than imported because the two services are separate deployments with
#: separately vendored libraries, which is the convention the rest of this
#: codebase already follows for shared values.
SAFEGUARDING_GROUP_ID = "a5d90455-e675-458b-ae6d-3c915e22155f"

#: The route a safeguarding disclosure is sent down. The same value as
#: `orchestration.RESTRICTED_ROUTE`, held here so the API path can ask the
#: question without importing the orchestration module -- which would pull the
#: submission decider into the import graph of every HTTP request. The two are
#: pinned equal by `tests/test_restricted_access.py`.
RESTRICTED_ROUTE = "safeguarding_restricted"

#: Asked against the Mail Agent's table. `revoked_at IS NULL` matches
#: `access_resolver._has_clearance_record` exactly: a revoked grant is kept for
#: audit and must not read as a live one.
_CLEARANCE_SQL = text(
    "SELECT 1 FROM safeguarding_clearance "
    "WHERE user_id = :user_id AND revoked_at IS NULL LIMIT 1"
)


def group_ids_of(claims: dict) -> list[str] | None:
    """The verified token's Entra group claim, or None when it is unusable.

    None means "this token cannot answer the question", which is different from
    "member of nothing" and is why it is not an empty list. Entra omits the
    claim entirely once a user is in too many groups, substituting
    `_claim_names`/`_claim_sources`; an empty set there would silently strip
    clearance from exactly the people most likely to hold it.
    """
    raw = claims.get("groups")
    if isinstance(raw, (list, tuple)):
        return [str(g) for g in raw if g]
    if "_claim_names" in claims or "_claim_sources" in claims:
        return None
    return []


async def has_clearance(session: AsyncSession, claims: dict) -> bool:
    """Whether restricted recordings may be shown to this caller.

    Two independent grants, either of which is enough, both resolved per
    request rather than baked into the token so that a revocation takes effect
    on the next request:

      * membership of `SAFEGUARDING_GROUP_ID` on the verified token;
      * a live row in the Mail Agent's `safeguarding_clearance`.

    Fails closed everywhere. An unreadable clearance table returns False rather
    than raising, because the caller's alternative to "you cannot see this" is
    a 500 that tells them a restricted recording exists -- and because the one
    thing this function must never do on a bad day is return True.
    """
    groups = group_ids_of(claims)
    if groups is None:
        # Said out loud, not silently. The caller is told their token cannot
        # answer the question; `deps.py` turns this into a 403.
        raise GroupClaimUnavailable(
            "group membership unavailable for this token; "
            "safeguarding clearance cannot be resolved"
        )
    if SAFEGUARDING_GROUP_ID in groups:
        return True

    user_id = (claims.get("sub") or "").strip()
    if not user_id:
        return False
    try:
        row = (await session.execute(_CLEARANCE_SQL, {"user_id": user_id})).first()
    except Exception:  # noqa: BLE001 -- see the docstring: unknown means refused
        log.exception(
            "safeguarding clearance lookup failed for %s; treating as uncleared",
            user_id,
        )
        return False
    return row is not None


class GroupClaimUnavailable(Exception):
    """A token whose group claim Entra dropped for overage."""
