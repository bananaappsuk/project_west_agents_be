"""Client for the CRM's agent surface.

Two endpoints, and that is the whole of this agent's write access to the CRM:

  * ``POST /intake/attachment``  -- store the Word draft, get a storage key
  * ``POST /intake/report-draft`` -- attach it to the report and raise the
    gaps the agent could not confirm

Architecture row 13 is why the list is that short: *"AI does not directly
write CRM business tables or bypass native validation."* The agent cannot
create a report, cannot move a report's status, and cannot write a narrative
field. It hands over a document and a list of things a person should look at,
and the CRM decides what to do with both.

Auth is the same two headers the email and voice agents send, checked against
the CRM's ``INTAKE_CLIENTS``.
"""

from __future__ import annotations

import logging

import httpx

from .config import settings

log = logging.getLogger("report_agent.crm")

#: Long enough for a Word document over a slow link, short enough that a
#: hung CRM does not hold a drafting run open indefinitely.
TIMEOUT = 30.0


class CrmDisabled(RuntimeError):
    """Raised when the CRM is not configured.

    Its own type so a caller can tell "we are not wired up to the CRM" from
    "the CRM refused". The first is a deployment state; the second is a fact
    about the request.
    """


def _headers() -> dict[str, str]:
    return {
        "X-Client-Id": settings.crm_client_id,
        "X-API-Key": settings.crm_api_key,
    }


def _require_enabled() -> None:
    if not settings.crm_enabled:
        raise CrmDisabled("CRM delivery is disabled for this service")
    if not (settings.crm_client_id and settings.crm_api_key):
        # Named plainly. A half-configured client would fail with a 401 that
        # reads like the CRM's fault.
        raise CrmDisabled("CRM credentials are not configured")


async def upload_draft(
    data: bytes, *, file_name: str, content_type: str
) -> str:
    """Store the document. Returns the CRM's storage key.

    Upload first, reference second, so a large document is never re-sent
    because a later field failed validation -- which is the reason the CRM
    splits these two calls at all.
    """
    _require_enabled()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.post(
            f"{settings.crm_base_url}/intake/attachment",
            files={"file": (file_name, data, content_type)},
            headers=_headers(),
        )
        response.raise_for_status()
        body = response.json()
    key = body.get("storage_key")
    if not key:
        raise RuntimeError("the CRM accepted the upload but returned no storage key")
    return key


async def deliver_draft(payload: dict) -> dict:
    """Attach an uploaded draft to its report and raise its gaps.

    Returns the CRM's acknowledgement, which says which report and document
    it became and how many flags were raised. A repeat of the same
    ``agent_run_id`` comes back with ``duplicate: true`` rather than an
    error -- the agent retries, and a retry that 409s is one somebody has to
    go and interpret.
    """
    _require_enabled()
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.post(
            f"{settings.crm_base_url}/intake/report-draft",
            json=payload,
            headers=_headers(),
        )
        response.raise_for_status()
        return response.json()
