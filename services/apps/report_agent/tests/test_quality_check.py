"""The supervisor's AI quality check of a report.

`POST /reports/quality-check` is the CRM's door: it hands over the report as
saved, the supervisor's original notes and the session record, and gets back
the checklist. Pinned here:

  * it is behind the same shared secret as `/fill-from-notes`, failing closed;
  * it writes nothing and decides nothing -- the answer is a list of findings;
  * a factory failure, or an answer that is not a checklist, is a clear 502,
    never a 500 and never a half answer;
  * what the CRM sends reaches the factory as sent, and nothing else does.

No test reaches the factory: `agent_client.check_quality` is replaced.

    python -m pytest tests/test_quality_check.py -q
"""

from __future__ import annotations

import httpx

from app.main import app

PATH = "/reports/quality-check"
SECRET = "the-real-secret"
BODY = {
    "report": {
        "observations": "I took Sam to the room at 10:05. Dad hugged Sam.",
        "departure_summary": "Sam waved goodbye.",
    },
    "report_type": "SESSION_RECORD",
    "safeguarding_concern": False,
    "original_notes": "10.05 took Sam to room. Dad hugged him.",
    "session": {
        "reference": "PW-M-000001",
        "booked_start": "21/12/2026 10:00",
        "people": [{"name": "Pat Carer", "role": "Foster carer", "protected": True}],
    },
}
ANSWER = {
    "checked": True,
    "checks": [
        {
            "check": "timekeeping",
            "label": "Times and order of events",
            "result": "issue",
            "reason": "No actual start time is recorded.",
            "field": "timekeeping",
            "question": "What time did Family Time actually begin?",
        },
        {
            "check": "facts_supported",
            "label": "Every statement is supported",
            "result": "pass",
            "reason": "Matches the notes.",
            "field": "",
            "question": "",
        },
    ],
    "summary": "Nearly ready: add the actual start time.",
    "issues": 1,
    "original_notes_used": True,
}


async def _post(json: dict, secret: str | None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    headers = {"X-Request-Secret": secret} if secret is not None else {}
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post(PATH, json=json, headers=headers)


def _factory(monkeypatch, answer=None, *, raises: Exception | None = None) -> list:
    """Replace the factory call; returns the payloads it was given."""
    from app import agent_client
    from app.config import settings

    seen: list = []

    async def fake(payload):
        seen.append(payload)
        if raises is not None:
            raise raises
        return ANSWER if answer is None else answer

    monkeypatch.setattr(settings, "crm_request_secret", SECRET)
    monkeypatch.setattr(agent_client, "check_quality", fake)
    return seen


class TestTheDoor:
    async def test_an_unsigned_caller_is_refused(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        assert (await _post(BODY, None)).status_code == 401
        assert seen == []

    async def test_an_unset_secret_refuses_everything(self, monkeypatch) -> None:
        from app.config import settings

        seen = _factory(monkeypatch)
        monkeypatch.setattr(settings, "crm_request_secret", "")
        for presented in ("", "anything"):
            assert (await _post(BODY, presented)).status_code == 401, presented
        assert seen == []

    async def test_a_wrong_secret_is_refused(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        assert (await _post(BODY, "wrong")).status_code == 401
        assert seen == []


class TestWhatIsSent:
    async def test_the_report_notes_and_session_reach_the_factory(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        assert (await _post(BODY, SECRET)).status_code == 200
        sent = seen[0]
        assert sent["report"]["observations"] == BODY["report"]["observations"]
        # Every box is sent, empty where the report has nothing.
        assert sent["report"]["handover"] == ""
        assert sent["report"]["safeguarding_detail"] == ""
        assert sent["original_notes"] == BODY["original_notes"]
        assert sent["report_type"] == "SESSION_RECORD"
        assert sent["session"]["people"][0] == {
            "name": "Pat Carer",
            "role": "Foster carer",
            "attended": None,
            "protected": True,
        }

    async def test_a_box_that_is_not_the_reports_is_refused(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        body = {**BODY, "report": {**BODY["report"], "status": "APPROVED"}}
        assert (await _post(body, SECRET)).status_code == 422
        assert seen == []

    async def test_a_report_is_required(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        assert (await _post({"report_type": "SESSION_RECORD"}, SECRET)).status_code == 422
        assert seen == []

    async def test_an_oversized_box_is_refused(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        body = {**BODY, "report": {"observations": "x" * 20001}}
        assert (await _post(body, SECRET)).status_code == 422
        assert seen == []

    async def test_the_session_and_notes_are_optional(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        response = await _post({"report": {"observations": "Played."}}, SECRET)
        assert response.status_code == 200
        assert seen[0]["original_notes"] == ""
        assert seen[0]["session"]["people"] == []
        # A typed report carries no uploaded report text.
        assert seen[0]["submitted_report"] == ""

    async def test_an_uploaded_reports_text_reaches_the_factory(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        body = {"report": {}, "submitted_report": "Handover\nI collected Sam at 10:05."}
        assert (await _post(body, SECRET)).status_code == 200
        assert seen[0]["submitted_report"] == "Handover\nI collected Sam at 10:05."

    async def test_it_is_the_supervisors_check_unless_told_otherwise(
        self, monkeypatch
    ) -> None:
        seen = _factory(monkeypatch)
        assert (await _post(BODY, SECRET)).status_code == 200
        assert seen[0]["stage"] == "supervisor"
        assert seen[0]["session"]["family_name"] == ""

    async def test_the_coordinators_stage_reaches_the_factory(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        body = {
            **BODY,
            "stage": "coordinator",
            "session": {"family_name": "Testington", "requester": "Sample Council"},
        }
        assert (await _post(body, SECRET)).status_code == 200
        assert seen[0]["stage"] == "coordinator"
        assert seen[0]["session"]["family_name"] == "Testington"
        assert seen[0]["session"]["requester"] == "Sample Council"

    async def test_an_unknown_stage_is_refused(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        assert (await _post({**BODY, "stage": "judge"}, SECRET)).status_code == 422
        assert seen == []

    async def test_an_oversized_uploaded_report_is_refused(self, monkeypatch) -> None:
        seen = _factory(monkeypatch)
        body = {"report": {}, "submitted_report": "x" * 60001}
        assert (await _post(body, SECRET)).status_code == 422
        assert seen == []


class TestTheAnswer:
    async def test_the_checklist_comes_back(self, monkeypatch) -> None:
        _factory(monkeypatch)
        response = await _post(BODY, SECRET)
        assert response.status_code == 200
        assert response.json() == ANSWER

    async def test_not_checked_is_passed_on_honestly(self, monkeypatch) -> None:
        _factory(monkeypatch, {"checked": False, "checks": [], "summary": "", "issues": 0})
        body = (await _post(BODY, SECRET)).json()
        assert body["checked"] is False
        assert body["checks"] == []

    async def test_a_factory_failure_is_a_clear_502(self, monkeypatch) -> None:
        _factory(monkeypatch, raises=httpx.ConnectError("http://factory.internal refused"))
        response = await _post(BODY, SECRET)
        assert response.status_code == 502
        assert "factory.internal" not in response.text

    async def test_an_answer_that_is_not_a_checklist_is_a_502(self, monkeypatch) -> None:
        bad = {**ANSWER, "checks": [{**ANSWER["checks"][0], "result": "approved"}]}
        _factory(monkeypatch, bad)
        assert (await _post(BODY, SECRET)).status_code == 502

    async def test_a_key_the_factory_adds_is_dropped(self, monkeypatch) -> None:
        _factory(monkeypatch, {**ANSWER, "status": "APPROVED"})
        body = (await _post(BODY, SECRET)).json()
        assert "status" not in body


def test_it_is_not_a_decision_route() -> None:
    """The surface test forbids submit/approve/reject/review/release paths."""
    for forbidden in ("submit", "approve", "reject", "review", "release"):
        assert forbidden not in PATH
