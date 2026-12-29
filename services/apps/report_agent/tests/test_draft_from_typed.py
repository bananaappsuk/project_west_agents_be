"""Suggesting a write-up of typed notes: `POST /reports/draft-from-typed`.

Behind the CRM's shared secret, writes nothing, and a factory failure is a
clear 502. No test reaches the factory.
"""

from __future__ import annotations

import httpx
import pytest

from app import agent_client
from app.config import settings
from app.main import app

PATH = "/reports/draft-from-typed"
BODY = {"boxes": {"observations": "played lego"}, "report_type": "SESSION_RECORD"}
ANSWER = {
    "drafted": True,
    "suggestions": {"observations": "They played with Lego."},
    "groups": [["observations"]],
    "kept_as_written": [],
}


async def _post(json: dict, secret: str | None) -> httpx.Response:
    headers = {"X-Request-Secret": secret} if secret is not None else {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post(PATH, json=json, headers=headers)


@pytest.fixture
def factory(monkeypatch):
    calls: list = []

    async def fake(boxes, report_type):
        calls.append((boxes, report_type))
        return ANSWER

    monkeypatch.setattr(settings, "crm_request_secret", "right")
    monkeypatch.setattr(agent_client, "draft_from_typed", fake)
    return calls


@pytest.mark.parametrize("presented", [None, "", "wrong"])
async def test_a_wrong_secret_never_reaches_the_factory(factory, presented) -> None:
    assert (await _post(BODY, presented)).status_code == 401
    assert factory == []


async def test_an_unset_secret_refuses_everything(factory, monkeypatch) -> None:
    monkeypatch.setattr(settings, "crm_request_secret", "")
    assert (await _post(BODY, "")).status_code == 401


async def test_only_typed_boxes_go_and_the_suggestion_comes_back(factory) -> None:
    response = await _post(BODY, "right")
    assert response.status_code == 200
    assert response.json() == ANSWER
    assert factory == [({"observations": "played lego"}, "SESSION_RECORD")]


async def test_a_failure_is_a_clear_502(factory, monkeypatch) -> None:
    async def broken(*_):
        raise httpx.ConnectError("http://factory.internal refused")

    monkeypatch.setattr(agent_client, "draft_from_typed", broken)
    response = await _post(BODY, "right")
    assert response.status_code == 502
    assert "factory.internal" not in response.text
