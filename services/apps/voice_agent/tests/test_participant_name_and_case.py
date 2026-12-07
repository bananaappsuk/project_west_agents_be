"""The name on a call, and the case the CRM says it belongs to.

Two unrelated-looking things in one file because they are the same defect seen
twice: a field that said something it had not earned.

`participant_name` is the first. RingCentral supplies no CallerID name for
almost every inbound call -- 91 of 96 on this deployment -- and `bt_client`
falls back to the number. Right for a value that has to be *something*, wrong
once it reaches a column headed "who was on this call", where a coordinator
reads a phone number as the answer to a question about a person.

`crm_case` is the second. The CRM now works out which case a call was probably
about and tells us. That is arithmetic over a transcription, and it arrives
long before anybody has looked at it -- so the one thing this agent must never
do is store or show it as though a person had decided. Hence a status on every
value, a whitelist on the way in, and a refusal to write a suggestion over a
confirmation.

Every name, number and reference below is invented.

    .venv/Scripts/python.exe -m pytest tests/test_participant_name_and_case.py -q
"""

from __future__ import annotations

import pytest

from app import crm_sync
from app.crm_sync import _suggestions_of, participant_name, suggested_case
from app.schemas import _crm_case


# ── who was on the call ─────────────────────────────────────────────────────
def test_a_real_caller_id_name_wins():
    """The phone network's name beats a transcription of somebody saying one.
    This only fills a gap; it never overrides."""
    assert (
        participant_name("Invented Caller", {"caller_name_stated": "Different Name"})
        == "Invented Caller"
    )


@pytest.mark.parametrize(
    "caller",
    ["+44 7700 900123", "07700900123", "+447700900123", "0044 7700 900123", ""],
)
def test_a_number_where_a_name_goes_is_replaced_by_the_name_they_gave(caller):
    assert participant_name(caller, {"caller_name_stated": "Invented Caller"}) == (
        "Invented Caller"
    )


@pytest.mark.parametrize("caller", ["+44 7700 900123", ""])
def test_nothing_is_invented_when_the_caller_never_said_a_name(caller):
    """None, not the number. The number is still sent, in the field that is
    for a number -- and a blank name is a true statement where a phone number
    under "who called" is a false one."""
    assert participant_name(caller, {}) is None


def test_a_name_containing_digits_is_still_a_name():
    """Only an all-digits value is treated as a number. A real name is never
    discarded because somebody's reference crept into it."""
    assert participant_name("Ward 7 Reception", {"caller_name_stated": "X"}) == (
        "Ward 7 Reception"
    )


def test_a_short_number_is_left_alone():
    """An extension is more plausibly something a person typed as their name
    than a phone number worth overriding."""
    assert participant_name("4821", {"caller_name_stated": "X"}) == "4821"


def test_an_overlong_spoken_name_is_cut_to_what_the_crm_accepts():
    """The CRM's column is 150 characters and refuses the whole submission over
    a longer one. A display field must never cost a call."""
    assert len(participant_name("+447700900123", {"caller_name_stated": "N" * 400})) == 150


# ── reading the CRM's suggestion ────────────────────────────────────────────
def test_the_crms_suggestion_is_kept_field_by_field():
    kept = _suggestions_of(
        {
            "match_suggestions": [
                {
                    "case_ref": "PW-2026-0041",
                    "family_name": "Invented",
                    "confidence": 87,
                    "band": "likely",
                    "reasons": ["The caller's number is a number held on this case."],
                    "case_id": "e0e0e0e0-0000-0000-0000-000000000000",
                    "something_new": "added by a later CRM",
                }
            ]
        }
    )
    assert kept[0]["case_ref"] == "PW-2026-0041"
    assert kept[0]["confidence"] == 87
    # A whitelist, so a field the CRM adds later cannot start being stored here
    # without somebody deciding that it should. `case_id` is its internal row
    # id and means nothing on this side.
    assert "case_id" not in kept[0]
    assert "something_new" not in kept[0]


@pytest.mark.parametrize(
    "ack",
    [
        {},
        {"match_suggestions": None},
        {"match_suggestions": "not a list"},
        {"match_suggestions": [None, "not a dict", {}, {"family_name": "no ref"}]},
    ],
)
def test_an_ack_that_offers_nothing_usable_is_simply_empty(ack):
    """A CRM too old to know the field, and a CRM answering with the wrong
    shape, are the same fact here. Neither may cost the call."""
    assert _suggestions_of(ack) == []


def test_an_unbounded_list_is_bounded():
    many = [{"case_ref": "PW-%04d" % i} for i in range(50)]
    assert len(_suggestions_of({"match_suggestions": many})) == 5


# ── a suggestion is a suggestion ────────────────────────────────────────────
def test_nothing_to_suggest_leaves_the_column_empty():
    """None, not an empty object. "The CRM said nothing" and "the CRM looked
    and shrugged" are different, and only the first belongs in a NULL."""
    assert suggested_case([]) is None


def test_a_suggestion_always_says_it_is_one():
    built = suggested_case([{"case_ref": "PW-2026-0041", "confidence": 87}])
    assert built["status"] == "suggested"


def test_the_runners_up_are_kept():
    """A coordinator reading "87% -- Okafor" with no idea that another case
    scored 81 is being shown a decision where there was a close call."""
    built = suggested_case(
        [
            {"case_ref": "PW-2026-0041", "confidence": 87},
            {"case_ref": "PW-2026-0042", "confidence": 81},
        ]
    )
    assert [alt["case_ref"] for alt in built["alternatives"]] == ["PW-2026-0042"]


def test_a_confirmation_cannot_be_produced_here():
    """The whole of this module writes suggestions. Only `api.crm_callback`,
    reading a callback that carries a coordinator's decision, writes the other
    kind -- so re-analysing an old call can never promote a guess."""
    source = (crm_sync.__file__ or "").replace(".pyc", ".py")
    with open(source, encoding="utf-8") as handle:
        body = handle.read()
    assert '"confirmed"' not in body


# ── what reaches the screen ─────────────────────────────────────────────────
class Row:
    def __init__(self, crm_case):
        self.crm_case = crm_case


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "not a dict",
        {},
        # No status: a reader could not tell a guess from a decision, which is
        # the one thing this column exists to keep apart.
        {"case_ref": "PW-2026-0041"},
        # A status nobody here knows how to render.
        {"status": "probably", "case_ref": "PW-2026-0041"},
        # A status with no case, which names nothing.
        {"status": "confirmed", "case_ref": ""},
    ],
)
def test_anything_unreadable_shows_nothing_rather_than_something_wrong(stored):
    assert _crm_case(Row(stored)) == {}


def test_a_good_value_passes_through_with_only_the_known_fields():
    out = _crm_case(
        Row(
            {
                "status": "suggested",
                "case_ref": "PW-2026-0041",
                "confidence": 87,
                "band": "likely",
                "reasons": ["A date of birth given on the call matches a child."],
                "internal": "not for the screen",
            }
        )
    )
    assert out["status"] == "suggested"
    assert out["confidence"] == 87
    assert "internal" not in out
