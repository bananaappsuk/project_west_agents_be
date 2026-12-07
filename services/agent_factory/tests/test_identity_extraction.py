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


# ── the shape test, which runs before the other two ─────────────────────────
#
# From a real call. The caller spelled out their email address; the model had
# it and, before `caller_email_stated` existed, nowhere honest to put it, so it
# wrote "TAYO,45@hotmail.com" into the callback number. Both existing tests
# passed it: its digits are "45", and "45" was said aloud. The screen then
# showed an email address under the heading "Callback number".
def test_an_email_address_is_not_a_callback_number():
    said = "It's T-A-Y-O, the number's 45 at hotmail.com. Hotmail."
    assert tidy("TAYO,45@hotmail.com", dialled="+447712341186", transcript=said) == ""


def test_a_tidy_email_address_is_not_one_either():
    """The same value without the stray comma. The "@" is what decides it, not
    how mangled the rest happens to be."""
    assert tidy("tayo45@hotmail.com", transcript="tayo45 at hotmail.com") == ""


def test_a_value_with_no_digits_at_all_is_dropped():
    """The quieter half of the same hole. `_digits("Tayo")` is empty, so the
    old guard's `if stated:` was false and it skipped every check -- a name in
    the callback-number field went through untouched."""
    assert tidy("Tayo", dialled="+447712341186", transcript="My name is Tayo.") == ""


@pytest.mark.parametrize("too_short", ["45", "900123", "12345678"])
def test_too_few_digits_is_not_a_phone_number(too_short):
    """Nine digits is the UK subscriber line. Anything shorter is a fragment --
    a house number, an age, half a number -- and a fragment shown as a callback
    number is worse than a blank."""
    assert tidy(too_short, transcript=f"it is {too_short}, yes") == ""


def test_nine_digits_is_enough_to_be_a_number():
    """The boundary, kept rather than dropped: the rule is a floor, and a
    genuine number given without its leading zero must survive it."""
    assert tidy("7700900123", transcript="ring 7700900123") == "7700900123"


def test_the_shape_test_does_not_cost_a_real_number():
    """The guard that existed before this one still has to work. A number
    spoken aloud, different from the line dialled, is still kept."""
    assert (
        tidy("07700 900123", dialled="+443707793917",
             transcript="You can ring me back on 07700 900123 after three.")
        == "07700 900123"
    )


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
        "caller_email_stated", "mentioned_names", "mentioned_references",
    }
    assert identity & set(MailAnalysis.model_fields) == set()
    assert identity & set(CrmFields.model_fields) == set()
    assert identity <= set(CallAnalysis.model_fields)


# ── the email guard ─────────────────────────────────────────────────────────
#
# Transcript snippets below are copied from real recordings. Callers spell an
# address out rather than saying it, so the model has to assemble one, and
# assembling is where it can invent. The guard keeps what the call bears out:
# a valid shape, a domain the transcript confirms, and not a generic
# organisational mailbox.
def email(stated: str, transcript: str = "") -> str:
    result = analysis(caller_email_stated=stated)
    _tidy_identity(result, {"phone": "", "transcript": transcript})
    return result.caller_email_stated


@pytest.mark.parametrize(
    "stated, transcript",
    [
        ("tayo45@hotmail.com",
         "Again, I'll spell it. It's T-A-Y-O, the number's 45 at hotmail.com."),
        ("kyletheron98@hotmail.com",
         "It is kyletheron98 at hotmail.com, I believe. 98 at hotmail"),
        ("x98@live.co.uk",
         "T for Tango, I for India, F for Fox. 98 at live.co.uk. At live, okay."),
        ("kaisha123n@hotmail.co.uk",
         "And then hotmail.co.uk. So that's K-A-I-S-H-A-1-2-3. N, at hotmail.co.uk."),
        ("sonas@gmail.com",
         "check the email address. It's Oneela, S-O-N-A-S, at gmail.com."),
    ],
)
def test_an_address_the_call_bears_out_is_kept(stated, transcript):
    assert email(stated, transcript) == stated


def test_a_spoken_dot_counts_as_a_dot():
    """"gmail dot com" and "gmail.com" are the same domain said two ways."""
    assert email("tomas@gmail.com", "B-U-C-A-S, T-O-M-A-S, at gmail dot com.") == (
        "tomas@gmail.com"
    )


def test_a_domain_nobody_said_is_dropped():
    """The whole point. A model that hears hotmail.com and writes hotmail.co.uk
    has produced a deliverable address belonging to somebody else."""
    assert email("tayo45@hotmail.co.uk", "the number's 45 at hotmail.com.") == ""


def test_a_truncated_domain_is_not_confirmed_by_the_longer_one():
    """"hotmail.co" is inside "hotmail.co.uk", so a plain substring test would
    read the text that contradicts it as proof of it."""
    assert email("kaisha123n@hotmail.co", "And then hotmail.co.uk. So that's K-A-I.") == ""


def test_an_address_invented_whole_is_dropped():
    assert email("someone@gmail.com", "no address was mentioned on this call") == ""


def test_the_centres_own_mailbox_is_not_the_callers_address():
    """Staff read it out -- "send it to info@..." -- and one address heard on a
    call is not the same thing as the caller's."""
    assert email("info@projectwest.co.uk", "info at projectwest.co.uk? Thanks.") == ""
    assert email("referrals@projectwest.co.uk", "referrals at projectwest.co.uk") == ""


@pytest.mark.parametrize("junk", ["not an email", "", "a@b", "@gmail.com", "x@"])
def test_anything_not_shaped_like_an_address_is_dropped(junk):
    assert email(junk, "at gmail.com and a@b and x@ were all said") == ""


def test_it_is_lower_cased():
    """Stored one way, so the CRM's email match is a comparison and not a
    guess about capitalisation."""
    assert email("Tayo45@Hotmail.Com", "T-A-Y-O 45 at hotmail.com") == (
        "tayo45@hotmail.com"
    )


def test_a_call_with_no_transcript_confirms_nothing():
    """Same answer the callback-number guard gives: without the words, an
    address cannot be checked, so it is not kept."""
    assert email("tayo45@hotmail.com") == ""
