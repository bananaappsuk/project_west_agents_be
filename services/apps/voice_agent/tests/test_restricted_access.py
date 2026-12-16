"""Safeguarding-restricted recordings must not be served to uncleared readers.

The gap this closes: `GET /recordings`, `GET /recordings/{id}` and
`GET /recordings/{id}/audio` ran on a flat `recordings.read` scope and applied
no restriction filter at all, so any signed-in reader could list a safeguarding
disclosure, read its transcript and download its audio. Two places in this
service already stated the opposite policy -- the alerts route says "the
recording itself stays behind the normal permission check", and
`RecordingAuthorizationPort.can_view` refuses a restricted recording to every
human principal -- so this was an omission, not a decision.

The dangerous failure is not a wrong filter. It is a NEW route added later that
nobody remembers to guard, which would serve restricted rows and raise no error
at all. So the first test enumerates the real router rather than a hand-kept
list, in the same shape as the Mail Agent's `test_route_scope_coverage.py`.

No database: these call the handlers directly with a fake session and assert on
the statement that was built, which is where the restriction lives.
"""

from __future__ import annotations

import inspect

import pytest

from app import safeguarding
from app.api import (
    _get_recording,
    get_recording_by_ext,
    list_recordings,
    router,
)
from app.deps import safeguarding_clearance

pytestmark = pytest.mark.asyncio


#: Routes that legitimately take no clearance, each with the reason it is safe.
#: Adding to this set is a deliberate act and should be argued for in review.
CLEARANCE_NOT_REQUIRED = {
    # Raises a deliberately detail-free pointer ("Restricted safeguarding call
    # requires attention") so that a safeguarding matter is not invisible to the
    # people who must escalate it. It quotes no label, caller or summary for a
    # restricted call, and its `flags` carry only `safeguarding_indicator` and
    # `urgent`, which the alert type already says. The recording itself is
    # reached through the guarded routes.
    "/voice/alerts",
    # Server-to-server, from the CRM, authenticated by a shared secret rather
    # than a user token -- there is no user whose clearance could gate it. It
    # matches on an external_ref the CRM only knows because this service sent
    # it, and returns 204 with no body.
    "/voice/crm-callback",
}


def _recording_routes():
    """Routes whose handler can reach a `Recording` row.

    Found from what the handler actually touches, not from its path: a route is
    dangerous because of the rows it reaches. `/voice/recordings/by-ext/...`
    and the internal-note routes would both slip past a path-prefix rule that
    only looked for a `{rec_id}` segment.
    """
    for r in router.routes:
        endpoint = getattr(r, "endpoint", None)
        if endpoint is None:
            continue
        try:
            source = inspect.getsource(endpoint)
        except (OSError, TypeError):  # pragma: no cover - C callables
            continue
        if "_get_recording" in source or "select(Recording)" in source:
            yield getattr(r, "path", ""), endpoint


class TestTheRouteGuard:
    async def test_every_route_that_reaches_a_recording_requires_clearance(self):
        """The regression guard. A new unguarded route fails here, loudly."""
        missing = []
        for path, endpoint in _recording_routes():
            if path in CLEARANCE_NOT_REQUIRED:
                continue
            params = inspect.signature(endpoint).parameters
            depends_on_clearance = any(
                getattr(p.default, "dependency", None) is safeguarding_clearance
                for p in params.values()
            )
            if not depends_on_clearance:
                missing.append(path)
        assert not missing, (
            "these routes reach a Recording without resolving safeguarding "
            f"clearance: {sorted(set(missing))}"
        )

    async def test_the_guard_is_actually_examining_something(self):
        """A guard that matched nothing would pass for the wrong reason."""
        paths = {p for p, _ in _recording_routes()}
        assert "/voice/recordings" in paths
        assert "/voice/recordings/{rec_id}" in paths
        assert "/voice/recordings/{rec_id}/audio" in paths

    async def test_the_audio_route_is_guarded(self):
        """Named separately because it is the one that returns the call itself."""
        audio = [
            e for p, e in _recording_routes()
            if p == "/voice/recordings/{rec_id}/audio"
        ]
        assert audio, "the audio route disappeared; this test needs rewriting"
        params = inspect.signature(audio[0]).parameters
        assert any(
            getattr(p.default, "dependency", None) is safeguarding_clearance
            for p in params.values()
        )


class FakeSession:
    """Captures the statement it was handed and answers with `result`."""

    def __init__(self, result=None):
        self.result = result
        self.statements = []

    async def scalar(self, stmt):
        self.statements.append(stmt)
        return self.result

    async def scalars(self, stmt):
        self.statements.append(stmt)
        return []

    @property
    def sql(self) -> str:
        return " ".join(str(s) for s in self.statements)


RESTRICTION = "recordings.route !="


class TestTheChokePoint:
    async def test_cleared_is_keyword_only_and_has_no_default(self):
        """So a forgotten call site is a TypeError the suite catches, rather
        than an endpoint that quietly serves restricted rows."""
        sig = inspect.signature(_get_recording)
        assert "cleared" in sig.parameters
        p = sig.parameters["cleared"]
        assert p.kind is inspect.Parameter.KEYWORD_ONLY
        assert p.default is inspect.Parameter.empty

    async def test_an_uncleared_lookup_excludes_the_restricted_route(self):
        session = FakeSession(result=None)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await _get_recording(session, "rec-1", cleared=False)
        assert exc.value.status_code == 404
        assert RESTRICTION in session.sql

    async def test_a_cleared_lookup_does_not_exclude_it(self):
        session = FakeSession(result=None)
        from fastapi import HTTPException

        with pytest.raises(HTTPException):
            await _get_recording(session, "rec-1", cleared=True)
        assert RESTRICTION not in session.sql

    async def test_a_withheld_recording_is_404_not_403(self):
        """Absent, not redacted. A 403 would confirm the recording exists and
        that somebody else may read it, and for a safeguarding disclosure that
        inference is itself the leak."""
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await _get_recording(FakeSession(result=None), "rec-1", cleared=False)
        assert exc.value.status_code == 404
        assert "not found" in str(exc.value.detail).lower()
        assert "restrict" not in str(exc.value.detail).lower()


class TestTheOtherTwoQueries:
    async def test_the_list_excludes_restricted_rows_when_uncleared(self):
        session = FakeSession()
        await list_recordings(status_filter="all", claims={}, cleared=False,
                              session=session)
        assert RESTRICTION in session.sql

    async def test_the_list_keeps_them_for_a_cleared_reader(self):
        session = FakeSession()
        await list_recordings(status_filter="all", claims={}, cleared=True,
                              session=session)
        assert RESTRICTION not in session.sql

    async def test_by_ext_applies_the_same_rule(self):
        """A different column, so it cannot route through `_get_recording` and
        has to restate the rule -- which is exactly the kind of duplicate that
        gets forgotten."""
        from fastapi import HTTPException

        session = FakeSession(result=None)
        with pytest.raises(HTTPException):
            await get_recording_by_ext(ext_id="x", claims={}, cleared=False,
                                       session=session)
        assert RESTRICTION in session.sql

    async def test_by_ext_keeps_them_for_a_cleared_reader(self):
        from fastapi import HTTPException

        session = FakeSession(result=None)
        with pytest.raises(HTTPException):
            await get_recording_by_ext(ext_id="x", claims={}, cleared=True,
                                       session=session)
        assert RESTRICTION not in session.sql


class FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class ClearanceSession:
    def __init__(self, row=None, raises=False):
        self._row = row
        self._raises = raises
        self.queried = False

    async def execute(self, stmt, params=None):
        self.queried = True
        if self._raises:
            raise RuntimeError("clearance table unreadable")
        return FakeResult(self._row)


class TestWhoIsCleared:
    GROUP = safeguarding.SAFEGUARDING_GROUP_ID

    async def test_group_membership_grants_it(self):
        session = ClearanceSession()
        assert await safeguarding.has_clearance(
            session, {"sub": "u1", "groups": [self.GROUP]}
        )
        # Settled from the token; no need to ask the database at all.
        assert not session.queried

    async def test_a_live_clearance_record_grants_it(self):
        session = ClearanceSession(row=(1,))
        assert await safeguarding.has_clearance(session, {"sub": "u1", "groups": []})
        assert session.queried

    async def test_neither_means_no(self):
        session = ClearanceSession(row=None)
        assert not await safeguarding.has_clearance(
            session, {"sub": "u1", "groups": ["some-other-group"]}
        )

    async def test_the_admin_scope_does_not_grant_it(self):
        """The administrative role is not the clinical one -- the same line
        `RecordingAuthorizationPort.can_view` takes about `{app}:admin`."""
        session = ClearanceSession(row=None)
        claims = {"sub": "u1", "groups": [], "scope": "voice-agent:admin"}
        assert not await safeguarding.has_clearance(session, claims)

    async def test_a_dropped_group_claim_is_refused_out_loud(self):
        """Entra omits `groups` for overage. An empty set there is
        indistinguishable from "member of nothing" and would strip clearance
        from exactly the people most likely to hold it."""
        session = ClearanceSession(row=(1,))
        with pytest.raises(safeguarding.GroupClaimUnavailable):
            await safeguarding.has_clearance(
                session, {"sub": "u1", "_claim_names": {"groups": "src1"}}
            )

    async def test_an_unreadable_clearance_table_fails_closed(self):
        session = ClearanceSession(raises=True)
        assert not await safeguarding.has_clearance(
            session, {"sub": "u1", "groups": []}
        )

    async def test_a_token_with_no_subject_is_not_cleared(self):
        session = ClearanceSession(row=(1,))
        assert not await safeguarding.has_clearance(session, {"groups": []})


class TestTheRuleIsOneRule:
    async def test_the_restricted_route_matches_orchestration(self):
        """Two constants, one value. `safeguarding.py` holds its own so the API
        path need not import the orchestration module -- which would pull the
        submission decider into every request's import graph -- and this is what
        stops the two drifting."""
        from app.orchestration import RESTRICTED_ROUTE

        assert safeguarding.RESTRICTED_ROUTE == RESTRICTED_ROUTE

    async def test_the_group_matches_the_mail_agents(self):
        """One grant must mean the same thing in both channels: the QA handover
        requires restricted routing to use "the same taxonomy the Mail Agent
        uses -- the channel must not change the outcome"."""
        assert safeguarding.SAFEGUARDING_GROUP_ID == "a5d90455-e675-458b-ae6d-3c915e22155f"
