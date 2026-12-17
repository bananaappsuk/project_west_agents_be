from fastapi import Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from platform_common import Auth

from . import safeguarding
from .config import settings
from .db import get_session

# audience = app_key: only voice-agent tokens are accepted here.
auth = Auth(jwks_url=settings.auth_jwks_url, issuer=settings.auth_issuer, audience=settings.app_key)


def require(*needed: str):
    """Allow if the token holds any of `needed` — or the app admin scope."""

    async def dependency(claims: dict = Depends(auth.claims)) -> dict:
        granted = set((claims.get("scope") or "").split())
        if f"{settings.app_key}:admin" in granted or (set(needed) & granted):
            return claims
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"missing scope: {' or '.join(needed)}")

    return dependency


async def safeguarding_clearance(
    claims: dict = Depends(auth.claims),
    session: AsyncSession = Depends(get_session),
) -> bool:
    """Whether this caller may see safeguarding-restricted recordings.

    A second axis, not a stronger scope: `require()` above says whether someone
    may use the recordings API at all, and this says whether the restricted
    rows are among the ones they get back. `{app}:admin` satisfies the first
    and not the second, deliberately -- see `safeguarding.py`.

    Derived only from the verified token and the database, never from anything
    in the query string or body, and resolved per request so that revoking
    clearance takes effect on the next call rather than whenever the token
    happens to expire.
    """
    try:
        return await safeguarding.has_clearance(session, claims)
    except safeguarding.GroupClaimUnavailable as exc:
        # Fail closed, but never silently: an empty group claim is
        # indistinguishable from "member of nothing", and swallowing it would
        # revoke clearance from everyone affected without a trace.
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
