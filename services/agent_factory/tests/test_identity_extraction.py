"""The identifiers pulled out of a call, and the guard on the callback number.

The first tests for this service. They exist because of a defect found in
production data rather than in review: `contact_number_stated` was being filled
from the "Caller: name (number)" context line at the top of the prompt instead
of from anything said in the call.

Across 64 real calls, not one produced a genuine spoken number. 56 came back
identical to the number dialled from; the other 8 were that same number in
national rather than international format, three of them with a digit corrupted
in the re-rendering -- 992 written back as 192 in one case.

The corrupted ones are what make this a guard rather than a tidy-up. A field
labelled "callback number", beside the number the phone system reported,
holding a near-copy with one digit wrong, is a number somebody might ring.

The shapes below are taken from those real failures, with the digits changed.

    .venv/Scripts/python.exe -m pytest tests/ -q
"""

from __future__ import annotations

import pytest

from app.llm import CallAnalysis, CrmFields, MailAnalysis, _digits, _tidy_identity


def analysis(**kw) -> CallAnalysis:
    """A minimal valid CallAnalysis; only the identity fields matter here."""
    return CallAnalysis(
        summary="s", priority="Low", risk="Low", sentiment="Neutral",
        needs_reply=False, confidence=0.5, **kw,
    )


def tidy(stated: str, *, dialled: str = "", transcript: str = "") -> str:
    result = analysis(contact_number_stated=stated)
    _tidy_identity(result, {"phone": dialled, "transcript": transcript})
    return result.contact_number_stated


# ── the callback-number guard ───────────────────────────────────────────────
def test_the_number_they_rang_on_is_not_also_a_callback_number():
    """The point of the field is a number DIFFERENT from the one dialled, so a
    copy of it carries nothing -- and reads as confirmation it has not earned."""
    assert tidy("+44 370 779 3917", dialled="+443707793917") == ""


def test_the_same_line_in_national_format_is_still_the_same_line():
    """"+447736566681" and "07736566681" differ in their prefix only. Compared
    on the last nine digits, which is the subscriber's own line."""
    assert tidy("07736566681", dialled="+447736566681") == ""


def test_a_corrupted_echo_is_dropped_rather_than_offered():
    """The dangerous case: a near-copy of the dialled number with one digit
    changed. Plausible enough to ring, and wrong."""
    assert tidy("07533018192", dialled="+447533018992", transcript="call me") == ""


def test_a_number_nobody_said_is_not_a_number_they_gave():
    """The decisive test. A number genuinely spoken is in the words."""
    assert tidy("07700 900123", dialled="+443707793917", transcript="nothing") == ""


def test_a_number_actually_spoken_is_kept():
    assert (
        tidy("07700 900123", dialled="+443707793917",
             transcript="You can ring me back on 07700 900123 after three.")
        == "07700 900123"
    )


def test_it_is_kept_when_spoken_even_with_no_caller_id_to_compare():
    """A withheld number is common. It must not cost a number they did give."""
    assert tidy("07700 900123", transcript="ring 07700900123") == "07700 900123"


def test_punctuation_differences_do_not_hide_a_spoken_number():
    """The transcript and the extracted value are spaced and punctuated
    differently. The digits are what match."""
    assert (
        tidy("07700-900-123", transcript="Best number is 07700 900 123, thanks.")
        == "07700-900-123"
    )


def test_a_number_spelled_out_in_words_is_dropped_and_that_is_accepted():
    """The documented cost of the "must appear in the transcript" rule. A
    caller reading digits aloud into a transcript that spells them out leaves
    nothing to match, so the number is dropped.

    Kept as a test rather than fixed: recognising spoken digits would mean
    parsing "oh", "double seven", "treble" and the rest, and getting that
    subtly wrong reintroduces the exact failure this guard exists to stop -- a
    plausible number with a digit out of place. A blank is recoverable; the
    recording and the transcript are both still there to read.
    """
    assert tidy("07700 900123", transcript="ring me on oh double seven hundred") == ""


def test_an_unverifiable_number_is_dropped_when_there_is_no_call_to_check():
    """Same answer the guard gives to anything it cannot confirm was spoken."""
    result = analysis(contact_number_stated="07700 900123")
    _tidy_identity(result)
    assert result.contact_number_stated == ""


@pytest.mark.parametrize(
    "value,expected",
    [("+44 (0)370-779 3917", "4403707793917"), ("", ""), (None, "")],
)
def test_digits_ignores_how_a_number_was_written(value, expected):
    assert _digits(value) == expected


# ── the rest of the identifiers ─────────────────────────────────────────────
def test_the_other_identifiers_are_trimmed_and_de_duplicated():
    """Case-insensitive, first spelling kept: a caller saying a child's name
    three times should produce one entry."""
    result = analysis(
        caller_name_stated="  Invented Caller  ",
        mentioned_names=["Fictional Child", "fictional child", "  ", "Second Name"],
    )
    _tidy_identity(result, {"phone": "", "transcript": ""})
    assert result.caller_name_stated == "Invented Caller"
    assert result.mentioned_names == ["Fictional Child", "Second Name"]


def test_a_confused_transcript_cannot_put_a_paragraph_where_a_name_goes():
    result = analysis(
        caller_name_stated="N" * 400,
        mentioned_references=[f"REF-{i}" for i in range(50)],
    )
    _tidy_identity(result, {"phone": "", "transcript": ""})
    assert len(result.caller_name_stated) == 150
    assert len(result.mentioned_references) == 20


# ── email must not be dragged along ─────────────────────────────────────────
def test_the_mail_agent_is_not_asked_for_any_of_this():
    """These live on `CallerIdentity`, mixed into `CallAnalysis` alone. Had they
    gone on the shared `CrmFields`, every email analysis would have changed
    too -- a different agent, a different prompt, a different CRM endpoint."""
    identity = {
        "caller_name_stated", "date_of_birth", "contact_number_stated",
        "mentioned_names", "mentioned_references",
    }
    assert identity & set(MailAnalysis.model_fields) == set()
    assert identity & set(CrmFields.model_fields) == set()
    assert identity <= set(CallAnalysis.model_fields)
