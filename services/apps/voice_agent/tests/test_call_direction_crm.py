"""Which way a call went, as sent to the CRM.

`Recording.direction` ("inbound" / "outbound" / None) goes on the activity log
as `call_direction`, and on a communication as `direction`, in the CRM's
uppercase spelling. A call whose direction is not known is sent exactly as
every call was before: no `call_direction`, and INBOUND on a communication.

All data is synthetic.

    .venv/Scripts/python.exe -m pytest tests/test_call_direction_crm.py -q
"""

from __future__ import annotations

import pytest

from app import crm_sync
from tests.test_intent_routing import CALL, analysis, crm  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "stored,expected",
    [
        ("inbound", "INBOUND"),
        ("outbound", "OUTBOUND"),
        (" Outbound ", "OUTBOUND"),
        (None, None),
        ("", None),
        ("sideways", None),
    ],
)
async def test_the_crm_spelling_of_a_direction(stored, expected):
    assert crm_sync.crm_direction(stored) == expected


async def test_an_outgoing_call_is_sent_as_outbound(crm):  # noqa: F811
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", case_ref="PW-C-0001"), direction="outbound"
    )
    assert crm.body("communication")["direction"] == "OUTBOUND"
    assert crm.body("activity")["call_direction"] == "OUTBOUND"


async def test_an_incoming_call_is_sent_as_inbound(crm):  # noqa: F811
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", case_ref="PW-C-0001"), direction="inbound"
    )
    assert crm.body("communication")["direction"] == "INBOUND"
    assert crm.body("activity")["call_direction"] == "INBOUND"


async def test_an_unknown_direction_is_sent_as_before(crm):  # noqa: F811
    await crm_sync.after_call_analysis(
        CALL, analysis(intent="CASE_COMMUNICATION", case_ref="PW-C-0001")
    )
    assert crm.body("communication")["direction"] == "INBOUND"
    assert crm.body("activity")["call_direction"] is None


@pytest.mark.parametrize("intent", ["REFERRAL", "RESCHEDULE", "NONE"])
async def test_every_kind_of_call_carries_it_on_the_activity_log(crm, intent):  # noqa: F811
    """Referrals and change requests have no direction of their own in the
    CRM's schemas; the activity log is what carries it for them."""
    await crm_sync.after_call_analysis(CALL, analysis(intent=intent), direction="outbound")
    assert crm.body("activity")["call_direction"] == "OUTBOUND"


async def test_a_change_request_and_a_referral_are_sent_unchanged(crm):  # noqa: F811
    """No new keys on those payloads: the CRM reads the direction from the
    activity log, so nothing it validates differently is sent."""
    await crm_sync.after_call_analysis(CALL, analysis(intent="RESCHEDULE"), direction="outbound")
    await crm_sync.after_call_analysis(CALL, analysis(intent="REFERRAL"), direction="outbound")
    assert "direction" not in crm.body("change_request")
    assert "call_direction" not in crm.body("change_request")
    assert "direction" not in crm.body("referral")
    assert "call_direction" not in crm.body("referral")


async def test_the_direction_is_not_in_the_crm_payload_fields():
    """`recording_payload` is what `crm_sync` builds the CRM's requests from,
    so the direction is passed beside it, never inside it, and those requests
    are unchanged. The model is given the direction on a copy of the payload
    instead -- see `test_the_model_is_told_which_way_the_call_went` in
    test_voice_intake_parity.py."""
    from app.orchestration import CALL_PAYLOAD_FIELDS

    assert "direction" not in CALL_PAYLOAD_FIELDS
