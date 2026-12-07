"""When a call happened, from the source through to what the CRM is told.

The time of day used to be discarded at fetch: `_to_meta` kept `startTime[:10]`
and threw the rest away, so every call reached the CRM stamped midnight, and a
call submitted while its date was still blank was stamped with the day it was
submitted rather than the day it happened.

These cover the three links that fixed it -- the source keeping the instant,
the pipeline parsing it, and `crm_sync` preferring it over the two
approximations -- and, as much as anything, that the fallbacks still work for
rows recorded before the field existed.
"""

from datetime import datetime, timezone

import pytest

from app import bt_client, crm_sync, pipeline

# Marked per test rather than for the module: the source and parsing checks
# below are synchronous, and a module-level asyncio mark warns on every one.


# ── the source keeps the instant ────────────────────────────────────────────
def test_the_call_log_record_keeps_its_time_of_day():
    meta = bt_client._to_meta({
        "id": "SYNTH-1",
        "direction": "Inbound",
        "from": {"phoneNumber": "+441000000000"},
        "to": {"name": "Reception"},
        "startTime": "2026-11-16T11:00:14.733Z",
        "duration": 95,
        "recording": {"id": "r1", "contentUri": "https://example.test/r1"},
    })
    assert meta["date"] == "2026-11-16", "the date column keeps its old shape"
    assert meta["started_at"] == "2026-11-16T11:00:14.733Z"


def test_a_record_with_no_start_time_offers_none_rather_than_a_guess():
    """`date` still falls back to today, because it may not be empty. The
    instant does not: a guessed time would be indistinguishable from a real
    one, where None tells every reader downstream to fall back openly."""
    meta = bt_client._to_meta({
        "id": "SYNTH-2",
        "direction": "Inbound",
        "from": {"phoneNumber": "+441000000000"},
        "to": {"name": "Reception"},
        "duration": 10,
        "recording": {},
    })
    assert meta["started_at"] is None


def test_demo_recordings_carry_a_time_too():
    """Otherwise demo data exercises only the fallback and looks exactly like
    the bug this replaced."""
    for meta in bt_client._fetch_demo(5):
        assert meta["started_at"], "every demo call needs an instant"
        assert meta["started_at"][:10] == meta["date"]


# ── the pipeline parses it ──────────────────────────────────────────────────
@pytest.mark.parametrize(
    "given,expected",
    [
        ("2026-11-16T11:00:14.733Z",
         datetime(2026, 11, 16, 11, 0, 14, 733000, tzinfo=timezone.utc)),
        ("2026-11-16T11:00:14+00:00",
         datetime(2026, 11, 16, 11, 0, 14, tzinfo=timezone.utc)),
        # Naive input is read as UTC, matching the source rather than the
        # machine the agent happens to run on.
        ("2026-11-16T11:00:14",
         datetime(2026, 11, 16, 11, 0, 14, tzinfo=timezone.utc)),
    ],
)
def test_a_start_time_is_parsed_to_an_instant(given, expected):
    assert pipeline._parse_started_at(given) == expected


@pytest.mark.parametrize("given", ["", None, "   ", "not a date", "16/11/2026"])
def test_an_unusable_start_time_is_none_and_never_raises(given):
    """The value comes from an external API. Losing the time of day is a far
    smaller fault than losing the recording, so this must not throw."""
    assert pipeline._parse_started_at(given) is None


def test_an_instant_that_is_already_a_datetime_is_passed_through():
    moment = datetime(2026, 11, 16, 11, 0, tzinfo=timezone.utc)
    assert pipeline._parse_started_at(moment) == moment


# ── what the CRM is told ────────────────────────────────────────────────────
CALL = {
    "ext_id": "SYNTH-CALL-TIME",
    "call_date": "2026-11-20",
    "caller": "Fictional Caller",
    "phone": "01000 000000",
    "agent": "Reception",
    "duration": "4:12",
    "transcript": "SYNTHETIC. No real call.",
}

STAGED = {"activity_ref": "PW-A-REVIEW-1", "applied": False, "reference": None,
          "duplicate": False, "missing_fields": [], "needs_completion": False}


class _Crm:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def _record(self, kind, payload):
        self.calls.append((kind, payload))
        return dict(STAGED)

    async def submit_referral(self, payload):
        return await self._record("referral", payload)

    async def submit_communication(self, payload):
        return await self._record("communication", payload)

    async def submit_change_request(self, payload):
        return await self._record("change_request", payload)

    async def submit_activity(self, payload):
        return await self._record("activity", payload)

    def body(self, kind):
        return next(p for k, p in self.calls if k == kind)


@pytest.fixture
def crm(monkeypatch):
    double = _Crm()
    monkeypatch.setattr(crm_sync, "crm_client", double)
    monkeypatch.setattr(crm_sync.settings, "crm_enabled", True, raising=False)
    return double


@pytest.mark.asyncio
async def test_the_real_instant_is_what_the_crm_is_told(crm):
    await crm_sync.after_call_analysis(
        CALL,
        {"intent": "NONE", "summary": "A synthetic summary."},
        call_started_at=datetime(2026, 11, 20, 14, 32, 5, tzinfo=timezone.utc),
    )
    assert crm.body("communication")["occurred_at"] == "2026-11-20T14:32:05+00:00"


@pytest.mark.asyncio
async def test_without_an_instant_it_falls_back_to_midnight_as_before(crm):
    """Rows recorded before the column existed have no instant. They must keep
    working, and keep the behaviour they already had."""
    await crm_sync.after_call_analysis(
        CALL, {"intent": "NONE", "summary": "A synthetic summary."}
    )
    assert crm.body("communication")["occurred_at"] == "2026-11-20T00:00:00Z"


@pytest.mark.asyncio
async def test_the_instant_beats_the_date_when_they_disagree(crm):
    """The specific failure behind "3 December at 00:00": the date was the
    weaker source and must not win."""
    await crm_sync.after_call_analysis(
        {**CALL, "call_date": "2026-12-03"},
        {"intent": "NONE", "summary": "A synthetic summary."},
        call_started_at=datetime(2026, 11, 16, 9, 54, 15, tzinfo=timezone.utc),
    )
    assert crm.body("communication")["occurred_at"].startswith("2026-11-16")


@pytest.mark.asyncio
async def test_the_activity_log_and_the_submission_agree_on_when(crm):
    """Two rows describing one call must not disagree about when it happened."""
    moment = datetime(2026, 11, 20, 14, 32, 5, tzinfo=timezone.utc)
    await crm_sync.after_call_analysis(
        CALL, {"intent": "NONE", "summary": "A synthetic summary."},
        call_started_at=moment,
    )
    assert crm.body("activity")["occurred_at"] == crm.body("communication")["occurred_at"]
