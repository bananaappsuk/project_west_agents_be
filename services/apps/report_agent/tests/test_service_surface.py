"""The service's shape: what it exposes, and what it refuses.

Two things are pinned here, and the second is the one that would be easy to
lose.

**The endpoints exist and are protected.** A route that 404s because a router
was never included looks identical, from the outside, to a route that is
deliberately absent -- and a route that 200s without a token is a hole. Both
are checked by asking.

**There is no submit, approve or release.** The agent drafts. Submission is
the supervisor's act and approval is the coordinator's, both in the CRM behind
the CRM's own human gates, and an endpoint here that could reach either would
be a second path to a decision somebody is supposed to take. That is
architecture row 13's whole point, and a route added later in good faith is
exactly how it would be breached.

    python -m pytest tests/test_service_surface.py -q
"""

from __future__ import annotations

import httpx
import pytest

# The settings this needs are established in `tests/conftest.py`, which is the
# only place early enough: `app.config` builds its `Settings` once at import,
# and pytest reaches other test modules first.
from app.main import app


async def _get(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.get(path)


async def _post(path: str, json: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post(path, json=json or {})


class TestItIsUp:
    async def test_health_needs_no_token(self) -> None:
        """So a deployment can tell "not started" from "not authorised"."""
        response = await _get("/health")
        assert response.status_code == 200
        assert response.json()["service"] == "report_agent"


class TestTheDraftingEndpointsExistAndAreProtected:
    @pytest.mark.parametrize(
        "path",
        ["/reports/capabilities", "/reports/drafts"],
    )
    async def test_a_get_is_routed_and_refuses_an_unsigned_caller(
        self, path: str
    ) -> None:
        """401, not 404. A 404 would mean the router was never included, and
        from outside that is indistinguishable from a deliberate absence."""
        response = await _get(path)
        assert response.status_code == 401, path

    async def test_creating_a_draft_refuses_an_unsigned_caller(self) -> None:
        response = await _post(
            "/reports/drafts", {"session_reference": "S-0001"}
        )
        assert response.status_code == 401

    async def test_an_unknown_path_is_a_404(self) -> None:
        """The control for the tests above: this service really does answer
        404 for something absent, so their 401s mean what they appear to."""
        assert (await _get("/reports/nothing-here")).status_code == 404


class TestThereIsNoWayToDecideAReportHere:
    """Row 13, as a property of the surface rather than a comment.

    Each of these would be a different wrong: submitting on a supervisor's
    behalf, approving without a coordinator, or releasing a document to a
    recipient with no human authorising it.
    """

    @pytest.mark.parametrize(
        "path",
        [
            "/reports/submit",
            "/reports/approve",
            "/reports/review",
            "/reports/release",
            "/reports/drafts/any-id/submit",
            "/reports/drafts/any-id/approve",
        ],
    )
    async def test_no_decision_endpoint_exists(self, path: str) -> None:
        """404, specifically. A 401 here would mean the endpoint exists and is
        merely unauthorised, which is the thing being ruled out."""
        assert (await _post(path)).status_code == 404, path

    def test_the_router_declares_no_decision_route(self) -> None:
        """Checked against the router as well as over HTTP, so a route added
        with a different path but the same power still has to get past a test
        somebody has to edit deliberately."""
        from app import api

        paths = {route.path for route in api.router.routes}
        for forbidden in ("submit", "approve", "reject", "review", "release"):
            assert not any(forbidden in path for path in paths), (
                f"the report agent must not expose a {forbidden!r} route: "
                "decisions belong to the CRM, behind its own human gate"
            )


class TestWhatItSaysItCanDo:
    def test_only_the_drafting_capability_is_claimed(self) -> None:
        """The architecture gives this agent two role-based capabilities and
        one is built. A tile that offered QA and distribution because the
        architecture names them would lead nowhere -- so the service reports
        what it can actually do, and says what the other half waits on.
        """
        import inspect

        from app import api

        source = inspect.getsource(api.capabilities)
        assert "supervisor_drafting" in source
        assert "coordinator_qa_and_distribution" in source
        assert "blocked_by" in source
