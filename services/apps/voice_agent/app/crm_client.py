"""Client for the external CRM's intake API (pw-crm-be).

Auth is two headers on every call, checked against the CRM's INTAKE_CLIENTS config —
see crm_sync.py for what gets built into each payload and when these are called. No
attachment upload here — call recordings have no attachment path in the CRM's intake
contract (duration_seconds is sent instead, see crm_sync.py).
"""

from __future__ import annotations

import httpx

from .config import settings


def _headers() -> dict[str, str]:
    return {"X-Client-Id": settings.crm_client_id, "X-API-Key": settings.crm_api_key}


async def submit_referral(payload: dict) -> dict:
    """POST /intake/referral — returns {reference, status, duplicate, missing_fields, needs_completion}."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{settings.crm_base_url}/intake/referral", json=payload, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def submit_communication(payload: dict) -> dict:
    """POST /intake/communication — a contact against an existing case with nothing to
    action beyond logging it. Returns {..., change_request_id: null} — a reschedule/
    cancel can no longer be raised through this endpoint (see submit_change_request);
    sending request_type/meeting_reference/etc. here, or category CHANGE_OR_CANCEL_SESSION/
    CANCELLATION, now 422s."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{settings.crm_base_url}/intake/communication", json=payload, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def submit_change_request(payload: dict) -> dict:
    """POST /intake/change-request — the only endpoint that can raise a change request
    (a family asking to move or cancel a session). Requires case_ref, meeting_reference,
    and request_type (RESCHEDULE|CANCEL|OTHER) — no fallback if the session can't be
    identified; see crm_sync.py for what happens then. Returns
    {change_request_id, communication_id, case_ref, duplicate, message}."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{settings.crm_base_url}/intake/change-request", json=payload, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def submit_activity(payload: dict) -> dict:
    """POST /intake/activity — returns {activity_ref, duplicate}. Called once per recording,
    always, regardless of outcome — a cross-referencing record that the contact was handled
    at all, alongside whichever of submit_referral/submit_communication also ran (or didn't).
    See CRM_ACTIVITY_LOG_PROPOSAL.md for the agreed contract."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{settings.crm_base_url}/intake/activity", json=payload, headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def put_internal_note(payload: dict) -> dict:
    """PUT /intake/activity/internal-note — what staff said about a call.

    A replace, not an append: this sends the note's whole current state, so a
    retry writes the same thing and costs nothing. That matters, because the
    scheduler re-sends whatever did not get through.

    The only PUT on this client. The other four endpoints create something;
    this one overwrites a field on a review item that already exists, and the
    method says so.

    Returns `{activity_ref, accepted, review_status, message}`. `accepted` is
    false when a coordinator has already decided the contact -- which is not
    an error and not worth retrying: the CRM deliberately keeps the version
    that decision was made against, and this service stops pushing.

    The reference travels in the BODY rather than the path because a BT Cloud
    recording id can contain characters that would end a URL segment.
    """
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.put(
            f"{settings.crm_base_url}/intake/activity/internal-note",
            json=payload,
            headers=_headers(),
        )
        resp.raise_for_status()
        return resp.json()


async def submit_proposal(payload: dict) -> dict:
    """POST /intake/proposal — put something to a coordinator to decide.

    The only endpoint on this client that creates nothing. The other five
    record what happened; this one records what we are *unsure* about, and
    the CRM answers it in those terms: "Put to the team for a decision.
    Nothing has been changed."

    Three refusals are built into the CRM's schema rather than trusted to us,
    and they are the reason this is safe to call from an agent at all:

      * `proposed_by` is set from the authenticated client id and there is no
        field in the request to override it, so a proposal cannot be signed in
        another system's name;
      * there is no status field, so one cannot arrive already accepted;
      * deciding and recording an outcome live on `/proposals` behind a staff
        token, which a client id and key cannot produce.

    Returns `{id, kind, status, proposed_by, message}`. `status` is always
    AWAITING_DECISION -- anything else means the contract moved underneath us.
    """
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{settings.crm_base_url}/intake/proposal",
            json=payload,
            headers=_headers(),
        )
        resp.raise_for_status()
        return resp.json()
