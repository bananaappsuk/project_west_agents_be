"""What either side said they would do, and the guard on it.

The first extraction written for Case Management rather than for case matching.
Scenarios 03 ("a coordinator promises to confirm arrangements by Friday") and 04
(observation notes not submitted by the expected time) are both nothing but this
field: you cannot notice that a promise was not kept without first recording
that it was made.

The guard it is tested against is `_tidy_commitments`, and its central rule is
the one these tests spend most of their length on: an entry whose `quote` is not
in the source is discarded. A commitment is an assertion that a person said
something, and this is the only place that can still check it -- by the time a
coordinator sees a task, the transcript is somewhere else.

    .venv/Scripts/python.exe -m pytest tests/test_commitments.py -q
"""

from __future__ import annotations

from datetime import date

import pytest

from app.llm import (
    CallAnalysis,
    Commitment,
    MailAnalysis,
    _email_day,
    _normalised,
    _tidy_commitments,
)

TRANSCRIPT = (
    "Hello, it's Alexander Shaw. I wanted to check the Friday session is still "
    "going ahead. Yes, that's confirmed. I'll email you the updated times "
    "tomorrow. Thank you. And I'll send the consent form back to you by the "
    "end of the week."
)


def call(**kw) -> CallAnalysis:
    return CallAnalysis(
        summary="s", priority="Low", risk="Low", sentiment="Neutral",
        needs_reply=False, confidence=0.5, **kw,
    )


def mail(**kw) -> MailAnalysis:
    return MailAnalysis(
        summary="s", priority="Low", needs_reply=False, confidence=0.5, **kw
    )


def commitment(**kw) -> Commitment:
    base = {"what": "do the thing", "quote": "I'll email you the updated times"}
    return Commitment(**{**base, **kw})


# ── the quote has to be real ────────────────────────────────────────────────

def test_a_commitment_quoted_from_the_transcript_is_kept():
    result = call(commitments=[commitment()])
    _tidy_commitments(result, TRANSCRIPT)
    assert len(result.commitments) == 1
    assert result.commitments[0].quote == "I'll email you the updated times"


def test_a_commitment_whose_quote_is_not_in_the_transcript_is_dropped():
    """The rule this file exists for. The promise reads plausibly and nobody
    made it."""
    result = call(commitments=[commitment(quote="I'll ring you on Monday")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments == []


def test_a_paraphrased_quote_is_dropped_even_when_the_promise_is_real():
    """"I will email" for "I'll email" is a real promise recorded in words
    nobody used. Dropped, because the alternative is a field that sometimes
    holds what was said and sometimes holds what it meant, and no reader can
    tell which."""
    result = call(commitments=[commitment(quote="I will email you the updated times")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments == []


def test_whitespace_and_case_are_forgiven():
    """A quote re-wrapped across a line, or re-capitalised at a sentence start,
    is the same words. Only these two differences are forgiven."""
    result = call(
        commitments=[commitment(quote="  i'll EMAIL you\n   the updated times  ")]
    )
    _tidy_commitments(result, TRANSCRIPT)
    assert len(result.commitments) == 1


def test_punctuation_is_not_forgiven():
    """Changing the punctuation changes the words. `_normalised` deliberately
    leaves it alone."""
    result = call(commitments=[commitment(quote="I'll email you, the updated times")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments == []


def test_an_empty_source_drops_everything():
    """A call with no transcript can evidence nothing, so nothing survives --
    the same answer every other guard gives to something it cannot check."""
    result = call(commitments=[commitment()])
    _tidy_commitments(result, "")
    assert result.commitments == []


def test_an_entry_with_no_action_is_dropped():
    result = call(commitments=[commitment(what="   ")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments == []


def test_an_entry_with_no_quote_is_dropped():
    result = call(commitments=[commitment(quote="")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments == []


# ── the due date ────────────────────────────────────────────────────────────

#: The day the worked example happened. A Wednesday, as `_written_day` would
#: spell it to the model.
CALL_DAY = date(2026, 12, 2)


def test_a_due_date_on_or_after_the_call_is_kept():
    for due in ("2026-12-02", "2026-12-04", "2026-12-31"):
        result = call(commitments=[commitment(due=due)])
        _tidy_commitments(result, TRANSCRIPT, CALL_DAY)
        assert result.commitments[0].due == due, due


def test_a_due_date_before_the_call_is_blanked_but_the_commitment_survives():
    """The deliberate difference from `_tidy_schedule`, which drops the whole
    value. A reschedule with no time is useless; a promise with no deadline is
    still a promise, and a coordinator can supply the date."""
    result = call(commitments=[commitment(due="2026-11-30")])
    _tidy_commitments(result, TRANSCRIPT, CALL_DAY)
    assert len(result.commitments) == 1
    assert result.commitments[0].due == ""
    assert result.commitments[0].what == "do the thing"


def test_prose_in_the_due_field_is_blanked():
    result = call(commitments=[commitment(due="end of the week")])
    _tidy_commitments(result, TRANSCRIPT, CALL_DAY)
    assert result.commitments[0].due == ""


def test_a_datetime_is_reduced_to_its_day():
    result = call(commitments=[commitment(due="2026-12-04T09:30:00Z")])
    _tidy_commitments(result, TRANSCRIPT, CALL_DAY)
    assert result.commitments[0].due == "2026-12-04"


def test_without_a_day_to_compare_against_the_due_date_goes():
    """No usable date on the record means the one error this can catch cannot
    be checked for, so the date is dropped and the commitment kept."""
    result = call(commitments=[commitment(due="2026-12-04")])
    _tidy_commitments(result, TRANSCRIPT, None)
    assert len(result.commitments) == 1
    assert result.commitments[0].due == ""


# ── bounds ──────────────────────────────────────────────────────────────────

def test_the_list_is_capped():
    result = call(commitments=[commitment(what=f"thing {i}") for i in range(40)])
    _tidy_commitments(result, TRANSCRIPT)
    assert len(result.commitments) == 10


def test_a_runaway_quote_cannot_become_a_paragraph():
    long_source = "I'll do it. " + ("x" * 2000)
    result = call(commitments=[commitment(what="W" * 900, quote="x" * 900)])
    _tidy_commitments(result, long_source)
    assert len(result.commitments[0].what) == 200
    assert len(result.commitments[0].quote) == 400


def test_the_same_promise_twice_collapses():
    result = call(commitments=[commitment(), commitment()])
    _tidy_commitments(result, TRANSCRIPT)
    assert len(result.commitments) == 1


def test_two_promises_sharing_one_quote_both_survive():
    """"I'll send the notes and confirm the time" is one sentence and two
    undertakings. De-duplicating on the quote alone would lose one of them."""
    result = call(
        commitments=[
            commitment(what="email the updated times", owner="THEM"),
            commitment(what="chase the consent form", owner="US"),
        ]
    )
    _tidy_commitments(result, TRANSCRIPT)
    assert len(result.commitments) == 2


# ── owner ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("owner", ["US", "THEM", "UNCLEAR"])
def test_every_owner_value_survives(owner):
    result = call(commitments=[commitment(owner=owner)])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments[0].owner == owner


def test_owner_defaults_to_unclear():
    result = call(commitments=[Commitment(what="w", quote="I'll email you")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments[0].owner == "UNCLEAR"


def test_an_owner_name_is_trimmed_not_dropped():
    result = call(commitments=[commitment(owner_name="  Alexander Shaw  ")])
    _tidy_commitments(result, TRANSCRIPT)
    assert result.commitments[0].owner_name == "Alexander Shaw"


# ── email side ──────────────────────────────────────────────────────────────

BODY = "Thanks for your call. I'll confirm the arrangements by Friday."


def test_an_email_commitment_is_checked_against_subject_and_body_together():
    """`analyze_email` passes subject and body as one string, so a promise made
    in a subject line is still evidenced."""
    result = mail(commitments=[commitment(quote="I'll confirm the arrangements")])
    _tidy_commitments(result, f"Re: Friday session {BODY}")
    assert len(result.commitments) == 1


def test_an_email_commitment_nobody_wrote_is_dropped():
    result = mail(commitments=[commitment(quote="I'll call you on Monday")])
    _tidy_commitments(result, BODY)
    assert result.commitments == []


def test_the_email_day_comes_from_received_at():
    assert _email_day({"receivedAt": "2026-12-02T09:30:00Z"}).isoformat() == "2026-12-02"
    assert _email_day({"receivedAt": "2026-12-02"}).isoformat() == "2026-12-02"
    assert _email_day({"receivedAt": "not a date"}) is None
    assert _email_day({}) is None
    assert _email_day(None) is None


# ── the normaliser, on its own ──────────────────────────────────────────────

def test_normalised_collapses_whitespace_and_case_only():
    assert _normalised("  I'LL\n\tEmail  you ") == "i'll email you"
    assert _normalised("") == ""
    assert _normalised(None) == ""
