"""Client for the Agent Factory report agents: notes and QA."""

from __future__ import annotations

import httpx

from .config import settings

#: A model call over a page or two of notes. Bounded, and shorter than the
#: CRM's own wait on this service, so a slow model is reported here as a
#: failure rather than the CRM giving up first.
TIMEOUT = 90.0


async def fill_from_notes(notes: str, report_type: str | None) -> dict:
    """Return the factory's answer for the notes: text for each report box.

    The factory's generic invoke wraps the payload under the "email" input slot;
    the notes agent's graph reads that slot as the notes payload and answers
    under "analysis". Raises on any transport or HTTP failure.
    """
    url = (
        f"{settings.agent_factory_url.rstrip('/')}/agents/{settings.app_key}/notes/invoke"
    )
    headers: dict[str, str] = {}
    if settings.agent_factory_internal_key:
        headers["X-Internal-Key"] = settings.agent_factory_internal_key
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            url,
            json={"email": {"notes": notes, "report_type": report_type}},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
    analysis = data.get("analysis") if isinstance(data, dict) else None
    if not isinstance(analysis, dict):
        raise ValueError("the notes agent returned no answer")
    return analysis


async def draft_from_typed(boxes: dict[str, str], report_type: str | None) -> dict:
    """Return the factory's suggested write-up of the boxes a supervisor typed.

    The same generic invoke as `fill_from_notes`, to the factory's typed-notes
    agent. Raises on any transport or HTTP failure, or an answer that is not
    an object.
    """
    url = f"{settings.agent_factory_url.rstrip('/')}/agents/{settings.app_key}/typed/invoke"
    headers: dict[str, str] = {}
    if settings.agent_factory_internal_key:
        headers["X-Internal-Key"] = settings.agent_factory_internal_key
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            url,
            json={"email": {"boxes": boxes, "report_type": report_type}},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
    analysis = data.get("analysis") if isinstance(data, dict) else None
    if not isinstance(analysis, dict):
        raise ValueError("the typed-notes agent returned no answer")
    return analysis


async def check_quality(payload: dict) -> dict:
    """Return the factory's QA answer for a report: the supervisor's checklist.

    The same generic invoke as `fill_from_notes`, to the factory's QA agent,
    which reads the "email" slot as the report payload and answers under
    "analysis". Raises on any transport or HTTP failure, or an answer that is
    not an object.
    """
    url = f"{settings.agent_factory_url.rstrip('/')}/agents/{settings.app_key}/qa/invoke"
    headers: dict[str, str] = {}
    if settings.agent_factory_internal_key:
        headers["X-Internal-Key"] = settings.agent_factory_internal_key
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(url, json={"email": payload}, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    analysis = data.get("analysis") if isinstance(data, dict) else None
    if not isinstance(analysis, dict):
        raise ValueError("the QA agent returned no answer")
    return analysis
