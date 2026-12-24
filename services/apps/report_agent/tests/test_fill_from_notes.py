"""Filling the report's boxes from a supervisor's notes.

`POST /reports/fill-from-notes` is the CRM's door: it hands over the text of
the supervisor's notes and gets back text for each box. Pinned here:

  * it is behind the same shared secret as `/drafts/from-crm`, failing closed;
  * it writes nothing -- the answer is a suggestion the supervisor saves;
  * a factory failure is a clear 502, never a 500 and never a half answer;
  * only the report's own boxes come back, whatever the factory says.

No test reaches the factory: `agent_client.fill_from_notes` is replaced.

    python -m pytest tests/test_fill_from_notes.py -q
"""

from __future__ import annotations

import httpx

from app.main import app

PATH = "/reports/fill-from-notes"
BODY = {"notes": "Child arrived at 10:00 with the foster carer.", "report_type": "SESSION_RECORD"}


async def _post(json: dict, secret: str | None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    headers = {"X-Request-Secret": secret} if secret is not None else {}
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post(PATH, json=json, headers=headers)


class TestTheDoor:
    async def test_an_unsigned_caller_is_refused(self, monkeypatch) -> None:
        from app.config import settings

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        assert (await _post(BODY, None)).status_code == 401

    async def test_an_unset_secret_refuses_everything(self, monkeypatch) -> None:
        from app.config import settings

        monkeypatch.setattr(settings, "crm_request_secret", "")
        for presented in ("", "anything"):
            assert (await _post(BODY, presented)).status_code == 401, presented

    async def test_a_wrong_secret_is_refused(self, monkeypatch) -> None:
        from app.config import settings

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        assert (await _post(BODY, "wrong")).status_code == 401

    async def test_the_factory_is_not_called_for_a_refused_caller(self, monkeypatch) -> None:
        from app import agent_client
        from app.config import settings

        called = []

        async def fake(notes, report_type):
            called.append(notes)
            return {}

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        monkeypatch.setattr(agent_client, "fill_from_notes", fake)
        await _post(BODY, "wrong")
        assert called == []


class TestTheAnswer:
    async def test_the_boxes_come_back(self, monkeypatch) -> None:
        from app import agent_client
        from app.config import settings

        seen = {}

        async def fake(notes, report_type):
            seen["args"] = (notes, report_type)
            return {"arrival_summary": "The child arrived at 10:00.", "observations": ""}

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        monkeypatch.setattr(agent_client, "fill_from_notes", fake)
        response = await _post(BODY, "the-real-secret")
        assert response.status_code == 200
        body = response.json()
        assert body["arrival_summary"] == "The child arrived at 10:00."
        assert body["observations"] == ""
        assert seen["args"] == (BODY["notes"], BODY["report_type"])

    async def test_only_the_reports_own_boxes_come_back(self, monkeypatch) -> None:
        """A key the factory adds is dropped, and so is a value that is not text."""
        from app import agent_client
        from app.config import settings

        async def fake(notes, report_type):
            return {
                "observations": "Played with blocks.",
                "safeguarding_concern": True,
                "status": "APPROVED",
                "activities": 42,
            }

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        monkeypatch.setattr(agent_client, "fill_from_notes", fake)
        body = (await _post(BODY, "the-real-secret")).json()
        assert set(body) == {
            "consultation_notes",
            "arrival_summary",
            "observations",
            "activities",
            "departure_summary",
            "concerns_raised",
            "actions_required",
            "recommendations",
            "timekeeping",
            "handover",
            "visual_check",
            "observation_of_initial_interaction",
            "stimulation",
            "emotional_warmth",
            "ensuring_safety",
            "guidance_and_boundaries",
            "basic_care",
            "food_provision",
            "parents_presentation_and_attitude",
            "challenges_resolution",
            "summary_any_changes_needed_or_recommended_observation",
        }
        assert body["observations"] == "Played with blocks."
        assert body["activities"] == ""

    async def test_the_template_headings_come_back(self, monkeypatch) -> None:
        from app import agent_client
        from app.config import settings

        async def fake(notes, report_type):
            return {"timekeeping": "Dad arrived 5 minutes late.", "food_provision": "Crisps."}

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        monkeypatch.setattr(agent_client, "fill_from_notes", fake)
        body = (await _post(BODY, "the-real-secret")).json()
        assert body["timekeeping"] == "Dad arrived 5 minutes late."
        assert body["food_provision"] == "Crisps."
        assert body["handover"] == ""

    async def test_a_factory_failure_is_a_clear_502(self, monkeypatch) -> None:
        from app import agent_client
        from app.config import settings

        async def fake(notes, report_type):
            raise httpx.ConnectError("http://factory.internal refused")

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        monkeypatch.setattr(agent_client, "fill_from_notes", fake)
        response = await _post(BODY, "the-real-secret")
        assert response.status_code == 502
        assert "factory.internal" not in response.text

    async def test_empty_notes_are_refused_before_the_factory(self, monkeypatch) -> None:
        from app import agent_client
        from app.config import settings

        called = []

        async def fake(notes, report_type):
            called.append(notes)
            return {}

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        monkeypatch.setattr(agent_client, "fill_from_notes", fake)
        response = await _post({"notes": ""}, "the-real-secret")
        assert response.status_code == 422
        assert called == []


def test_it_is_not_a_decision_route() -> None:
    """The surface test forbids submit/approve/reject/review/release paths."""
    for forbidden in ("submit", "approve", "reject", "review", "release"):
        assert forbidden not in PATH
