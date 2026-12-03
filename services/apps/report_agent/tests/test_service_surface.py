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


async def _post_with_secret(
    path: str, json: dict, secret: str, *, tolerate_errors: bool = False
) -> httpx.Response:
    """POST with the shared-secret header the CRM door expects.

    `raise_app_exceptions=False` where asked, because the pass behind the door
    reaches for a database this suite deliberately does not have: without it
    the handler's exception propagates and the test cannot see the status.
    """
    transport = httpx.ASGITransport(
        app=app, raise_app_exceptions=not tolerate_errors
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post(path, json=json, headers={"X-Request-Secret": secret})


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


class TestTheCrmsDoorOntoDrafting:
    """`POST /reports/drafts/from-crm`: the hop that was missing entirely.

    `POST /drafts` wants a bearer token this service validates against the
    platform auth service. The CRM has no credential there -- it authenticates
    people with Entra and has never held a token for this audience -- so a
    supervisor who filled in the observation form had nowhere to send it, and
    the drafting pass had to be started by hand outside the application.

    The door proves its caller with a shared secret, as the voice agent's
    `/crm-callback` already does. These tests pin that it fails closed, that it
    cannot be timed into revealing the secret, and that getting through it
    grants no more than the token door would.
    """

    async def test_the_route_exists_and_refuses_an_unsigned_caller(self) -> None:
        """401, not 404: the route is there and the secret is what is missing."""
        response = await _post(
            "/reports/drafts/from-crm", {"session_reference": "S-0001"}
        )
        assert response.status_code == 401

    async def test_an_unset_secret_refuses_everything(self, monkeypatch) -> None:
        """Fail closed. This endpoint spends model budget and writes a document
        into the CRM, so an unconfigured deployment must refuse rather than
        wave callers through -- including a caller presenting an empty header,
        which would otherwise compare equal to an empty expected secret."""
        from app.config import settings

        monkeypatch.setattr(settings, "crm_request_secret", "")
        for presented in ("", "anything"):
            response = await _post_with_secret(
                "/reports/drafts/from-crm",
                {"session_reference": "S-0001"},
                presented,
            )
            assert response.status_code == 401, presented

    async def test_a_wrong_secret_is_refused(self, monkeypatch) -> None:
        from app.config import settings

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        response = await _post_with_secret(
            "/reports/drafts/from-crm", {"session_reference": "S-0001"}, "wrong"
        )
        assert response.status_code == 401

    def test_a_non_ascii_secret_is_compared_not_crashed_on(self) -> None:
        """`hmac.compare_digest` raises TypeError on a str holding any
        non-ASCII character, so comparing the header directly would turn a
        malformed request into a 500 and make the endpoint look broken rather
        than merely unauthorised. The voice agent learned this the same way.

        Tested against the comparison rather than over HTTP: httpx refuses to
        encode a non-ASCII header value at all, so the request cannot be made
        from here. A real client can still send one -- HTTP headers are
        latin-1 -- which is exactly why the encode is in `_secret_matches`.
        """
        from app.api import _secret_matches

        assert _secret_matches("secrét", "secrét") is True
        assert _secret_matches("secrét", "the-real-secret") is False
        assert _secret_matches("中文", "the-real-secret") is False

    async def test_the_right_secret_gets_past_the_door(self, monkeypatch) -> None:
        """Past authentication, specifically -- not to a working draft.

        The suite has no database by construction, so the pass behind this door
        cannot run here and the request ends in a server error. What matters is
        that it is no longer *401*: the secret was accepted and the handler was
        reached. A drafting pass end to end is proved against a real CRM, not
        here.
        """
        from app.config import settings

        monkeypatch.setattr(settings, "crm_request_secret", "the-real-secret")
        response = await _post_with_secret(
            "/reports/drafts/from-crm",
            {"session_reference": "S-0001"},
            "the-real-secret",
            tolerate_errors=True,
        )
        assert response.status_code != 401
        assert response.status_code != 404

    def test_getting_through_grants_only_the_drafting_scope(self) -> None:
        """The door is authenticated by a secret, so what it grants matters.

        `principal_from_claims` grants a *service* principal outright, with no
        scope check at all -- so a synthesised principal must not claim to be
        one. It carries the draft scope and nothing else, which means this door
        can reach nothing the bearer-token door would refuse.
        """
        from app import api, orchestration

        principal = orchestration.principal_from_claims(
            {"sub": "crm", "scope": api.SCOPE_DRAFT}
        )
        assert principal.scopes == {api.SCOPE_DRAFT}
        assert principal.service is False, (
            "a shared-secret door must not mint a service principal: "
            "can_start grants those without checking a scope"
        )
        assert principal.user_id == "crm", "the audit trail must name the caller"

    def test_the_two_doors_run_the_same_pass(self) -> None:
        """Both delegate to `_run_drafting`, so they cannot drift apart.

        If one door grew its own copy of the drafting logic, the CRM's route
        and the token route would stop being the same capability -- and only
        one of them would be the one anybody tested.
        """
        import inspect

        from app import api

        for handler in (api.create_draft, api.create_draft_for_crm):
            source = inspect.getsource(handler)
            assert "_run_drafting(" in source, handler.__name__
