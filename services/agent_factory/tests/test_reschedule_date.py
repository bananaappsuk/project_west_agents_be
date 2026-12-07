"""The date a caller asks a session to be moved to.

These exist because of a defect found in production data. Every reschedule the
CRM holds -- all six of them -- carried a `preferred_start_at` in 2023, for
calls made in November and December 2026:

    PW-A-2026-0621  call 2026-11-25  asked for 2023-11-25
    PW-A-2026-0375  call 2026-11-19  asked for 2023-10-25
    PW-A-2026-0490  call 2026-11-21  asked for 2023-10-23
    PW-A-2026-0377  call 2026-11-19  asked for 2023-10-08
    PW-A-2026-0394  call 2026-11-19  asked for 2023-10-29
    PW-A-2026-1033  call 2026-12-02  asked for 2023-12-05

The cause was in the prompt, not the model: the message describing a call gave
the caller, the number, who answered, the duration and the transcript, and
never the date. Asked for "this Sunday", the model had nothing to count from
and fell back on whenever its training data takes now to be.

The last row is the clearest. The caller rang on Wednesday 2 December 2026
asking for "this Sunday" -- Sunday 6 December 2026. The model returned 5
December 2023, which was a Tuesday. Not a near miss: a guess.

The fix is in two halves. The prompt now carries the call's date, written out
with its weekday. These test the other half, which does not depend on the model
having used it.

    .venv/Scripts/python.exe -m pytest tests/ -q
"""

from __future__ import annotations

from datetime import date

import pytest

from app.llm import (
    CallAnalysis,
    CrmFields,
    MailAnalysis,
    _as_day,
    _call_day,
    _tidy_schedule,
    _written_day,
)

CALL_DAY = "2026-12-02"  # a Wednesday


def analysis(**kw) -> CallAnalysis:
    return CallAnalysis(
        summary="s", priority="Low", risk="Low", sentiment="Neutral",
        needs_reply=False, confidence=0.5, **kw,
    )


def tidy(stated: str, *, call_date: str = CALL_DAY) -> str:
    result = analysis(preferred_start_at=stated)
    _tidy_schedule(result, {"call_date": call_date})
    return result.preferred_start_at


# ── the guard ───────────────────────────────────────────────────────────────
def test_the_real_failure_is_rejected():
    """PW-A-2026-1033, with its own values. A session three years before the
    call asking for it is not a date anybody could act on."""
    assert tidy("2023-12-05T09:00:00Z") == ""


@pytest.mark.parametrize(
    "stated",
    [
        "2023-11-25T13:00:00Z",
        "2023-10-25T10:15:00Z",
        "2023-10-23T11:15:00Z",
        "2023-10-08T10:00:00Z",
        "2023-10-29T10:00:00",
    ],
)
def test_every_other_value_the_crm_holds_is_rejected(stated):
    """The remaining five, each against the day its own call was made. All of
    them are years behind it, so the day used here does not matter."""
    assert tidy(stated) == ""


def test_the_day_before_the_call_is_rejected_too():
    """The boundary that matters. Three years out is obvious; one day out is
    the shape a coordinator would not question."""
    assert tidy("2026-12-01T09:00:00Z") == ""


def test_the_right_answer_survives():
    """Sunday 6 December 2026 -- what "this Sunday" meant on that call."""
    assert tidy("2026-12-06T10:00:00Z") == "2026-12-06T10:00:00Z"


def test_later_the_same_day_is_allowed():
    """"Can we make it this afternoon instead" is an ordinary thing to ask, so
    the test is "before the call", not "after it"."""
    assert tidy("2026-12-02T15:00:00Z") == "2026-12-02T15:00:00Z"


def test_a_value_left_blank_stays_blank():
    """Most calls are not reschedules. The guard must not invent work."""
    assert tidy("") == ""


@pytest.mark.parametrize("junk", ["next Sunday", "this week", "ASAP", "10am"])
def test_prose_is_dropped_rather_than_passed_on(junk):
    """The CRM wants ISO 8601 and validates it on approval, so prose fails at
    the CRM's door anyway. Dropping it here leaves a coordinator an empty field
    and a recording, instead of a submission that dies somewhere else."""
    assert tidy(junk) == ""


def test_a_call_with_no_date_of_its_own_cannot_confirm_anything():
    """The same answer the callback-number and email guards give to anything
    they cannot check: without the call's own date there is nothing to compare
    against, so the value is not kept."""
    assert tidy("2026-12-06T10:00:00Z", call_date="") == ""
    assert tidy("2026-12-06T10:00:00Z", call_date="not a date") == ""


def test_the_guard_is_not_reached_without_a_call():
    """`_tidy_schedule` takes the call record optionally, exactly as
    `_tidy_identity` does, so it can be exercised on its own."""
    result = analysis(preferred_start_at="2026-12-06T10:00:00Z")
    _tidy_schedule(result)
    assert result.preferred_start_at == ""


# ── the pieces the prompt is built from ─────────────────────────────────────
def test_the_day_is_written_out_with_its_weekday():
    """The relative days callers use are weekdays. Working out that 2026-12-02
    is a Wednesday is a second thing for a model to get wrong, and saying it
    costs nothing."""
    assert _written_day(date(2026, 12, 2)) == "Wednesday 2 December 2026"


def test_the_day_of_the_month_has_no_leading_zero():
    """Built from the parts rather than one strftime: the directive for this
    differs between platforms (%-d, %#d), and a prompt that reads differently
    on two machines is a difference nobody chose."""
    assert _written_day(date(2026, 12, 7)) == "Monday 7 December 2026"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-12-02", date(2026, 12, 2)),
        ("2026-12-02T10:37:02.880000+00:00", date(2026, 12, 2)),
        ("", None),
        ("not a date", None),
        ("2026-13-02", None),
    ],
)
def test_the_call_date_is_read_from_the_record(raw, expected):
    assert _call_day({"call_date": raw}) == expected


def test_a_missing_record_gives_no_day():
    assert _call_day(None) is None
    assert _call_day({}) is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-12-06", date(2026, 12, 6)),
        ("2026-12-06T10:00:00", date(2026, 12, 6)),
        ("2026-12-06T10:00:00+00:00", date(2026, 12, 6)),
        # A trailing "Z" is what the model actually returns, and what
        # `fromisoformat` rejected before 3.11.
        ("2026-12-06T10:00:00Z", date(2026, 12, 6)),
        ("2026-12-06T10:00:00z", date(2026, 12, 6)),
        ("", None),
        ("soon", None),
    ],
)
def test_the_shapes_the_model_returns_are_all_read(raw, expected):
    assert _as_day(raw) == expected


# ── the mail agent is not touched ───────────────────────────────────────────
def test_the_field_is_shared_but_the_guard_is_not():
    """`preferred_start_at` lives on `CrmFields`, which both agents inherit --
    so the field itself was deliberately left alone. What is new is a guard
    applied in `analyze_call` only, and a line added to the call prompt only.
    An email asking to move a session is analysed exactly as it was before.

    This test is the record of that boundary: if `_tidy_schedule` is ever
    wired into `analyze_email`, somebody has to come here and say so.
    """
    import inspect

    from app import llm

    assert "preferred_start_at" in CrmFields.model_fields
    assert "preferred_start_at" in MailAnalysis.model_fields
    assert "preferred_start_at" in CallAnalysis.model_fields

    assert "_tidy_schedule" in inspect.getsource(llm.analyze_call)
    assert "_tidy_schedule" not in inspect.getsource(llm.analyze_email)
    assert "_tidy_schedule" not in inspect.getsource(llm._analyze_llm)
