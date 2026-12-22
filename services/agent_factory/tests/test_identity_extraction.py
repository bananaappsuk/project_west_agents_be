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
IDENTITY = {
    "caller_name_stated", "date_of_birth", "contact_number_stated",
    "caller_email_stated", "mentioned_names", "mentioned_references",
}


def test_neither_agent_is_dragged_along_by_the_other():
    """The guard this file has always carried, and the one that still matters:
    these must not live on the shared `CrmFields`.

    Had they gone there, adding one would have changed every email analysis as a
    side effect -- a different agent, a different prompt, a different CRM
    endpoint. Each agent now mixes in its own class instead (`CallerIdentity`
    for calls, `WriterIdentity` for email), so both ask for these, and each is
    asked in wording chosen for the thing it is reading: a transcript of
    somebody speaking, or a message somebody typed.

    Email asking for them at all is deliberate and recent. Until it did, an
    email that quoted no case reference had nothing identifying extracted and
    could not be matched to a case -- and `crm_sync` did not even submit it.
    """
    assert IDENTITY & set(CrmFields.model_fields) == set()
    assert IDENTITY <= set(CallAnalysis.model_fields)
    assert IDENTITY <= set(MailAnalysis.model_fields)


def test_the_two_agents_use_the_same_field_names():
    """Not cosmetic, and the reason `WriterIdentity` reuses names that read
    oddly for email ("caller", "stated").

    The CRM matches on these exact keys. A better-reading `writer_name_stated`
    would be carried all the way there and silently ignored, so the agent would
    look correct and match nothing.
    """
    from app.llm import CallerIdentity, WriterIdentity

    assert set(CallerIdentity.model_fields) == set(WriterIdentity.model_fields) == IDENTITY


def test_each_agent_is_asked_in_its_own_words():
    """The corollary: same names, different descriptions. `CallerIdentity` says
    "as they say it" and "spoken aloud", which is wrong guidance for reading an
    email and would degrade the answer if it were reused verbatim."""
    from app.llm import CallerIdentity, WriterIdentity

    for field in IDENTITY:
        spoken = CallerIdentity.model_fields[field].description or ""
        written = WriterIdentity.model_fields[field].description or ""
        assert spoken and written
        if field in ("caller_name_stated", "caller_email_stated", "contact_number_stated"):
            assert spoken != written, (
                "%s is described identically to both agents; the call wording "
                "talks about speech and does not fit an email" % field
            )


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


# ── the email tidy pass ─────────────────────────────────────────────────────
#
# Far shorter than the call guards above, and deliberately. Almost everything
# those defend against is an artefact of transcription -- a misheard digit, a
# number echoed back from the prompt's "Caller:" header, an address spelled out
# letter by letter. None of that exists in an email: the value in the field is
# the value the sender typed, and there is nothing to confirm it against.
#
# What does carry over is the mailbox check, because `caller_email_stated` means
# "write to me here instead" and two values are wrong in it whatever the model
# thought.
def _mail(**kw):
    from app.llm import MailAnalysis

    return MailAnalysis(
        summary="s", priority="Low", needs_reply=False, confidence=0.5, **kw
    )


def _tidied(stated: str, from_email: str = "writer@example.com") -> str:
    from app.llm import _tidy_writer_identity

    result = _mail(caller_email_stated=stated)
    _tidy_writer_identity(result, {"fromEmail": from_email})
    return result.caller_email_stated


def test_a_second_contact_address_is_kept():
    assert _tidied("new@example.com") == "new@example.com"
    # Normalised, so it cannot be stored two ways.
    assert _tidied("New@Example.COM") == "new@example.com"


def test_the_senders_own_address_is_not_a_second_way_to_reach_them():
    """It is already sent authoritatively as `participant_address`. Repeating it
    here claims the sender asked to be contacted somewhere else when they did
    not."""
    assert _tidied("writer@example.com", "writer@example.com") == ""
    assert _tidied("Writer@Example.com", "writer@example.com") == ""


def test_an_organisations_shared_mailbox_is_not_a_person():
    """A quoted footer puts Project West's own `info@` in front of the model on
    most replies, and matching on the local part alone means this holds for any
    organisation's domain rather than needing a setting naming ours."""
    assert _tidied("info@projectwest.org.uk") == ""
    assert _tidied("no-reply@somecouncil.gov.uk") == ""
    assert _tidied("enquiries@asolicitor.co.uk") == ""


def test_something_that_is_not_an_address_is_dropped():
    assert _tidied("I don't have email") == ""
    assert _tidied("07700 900123") == ""


def test_an_email_identifier_cannot_become_a_paragraph():
    from app.llm import _tidy_writer_identity

    result = _mail(
        caller_name_stated="N" * 400,
        mentioned_references=[f"REF-{i}" for i in range(50)],
    )
    _tidy_writer_identity(result, {"fromEmail": "writer@example.com"})
    assert len(result.caller_name_stated) == 150
    assert len(result.mentioned_references) == 20


def test_repeated_names_collapse_keeping_the_first_spelling():
    from app.llm import _tidy_writer_identity

    result = _mail(mentioned_names=["Fictional Child", "fictional child", "  Second  "])
    _tidy_writer_identity(result, {"fromEmail": "writer@example.com"})
    assert result.mentioned_names == ["Fictional Child", "Second"]


def test_without_the_email_a_stated_address_is_still_checked_for_shape():
    """`email` is optional so the trimming can be exercised alone. Without it a
    stated address cannot be compared against the sender's own, so it is kept --
    the harmless direction for a field a coordinator reads."""
    from app.llm import _tidy_writer_identity

    result = _mail(caller_email_stated="someone@example.com")
    _tidy_writer_identity(result)
    assert result.caller_email_stated == "someone@example.com"

    broken = _mail(caller_email_stated="not an address")
    _tidy_writer_identity(broken)
    assert broken.caller_email_stated == ""


# ── a date is not a case reference ──────────────────────────────────────────
#
# From the same live sample as the tests above: 11 recordings carried
# `mentioned_references`, 18 values between them, not one of them a case
# reference. Nine were dates. These assert the narrow filter that removes
# those nine shapes and, just as importantly, that it removes nothing else --
# the field is submitted to the CRM, and whether matching reads it is still an
# open question, so everything that could be a reference read back imperfectly
# has to survive.

DATES_THAT_GO = [
    "15",
    "15th",
    "24th",
    "17th of November",
    "17 November",
    "17 Nov",
    "17 Nov.",
    "17th of November 2026",
    "November 17th",
    "Nov 17",
    "Nov 17, 2026",
    "3rd of Sept",
]

REFERENCES_THAT_STAY = [
    "PW-2026-0075",          # Project West's own format
    "FD20P00123",            # a court reference
    "345",                   # three digits: too long to be a day
    "19-9",                  # a date to a human, a reference in shape
    "Hammersmith and Fulham",
    "CAFCAS",                # a misheard CAFCASS
    "court order",
    "May",                   # a month alone names no day, so it is not a date
]


@pytest.mark.parametrize("value", DATES_THAT_GO)
def test_a_date_alone_is_dropped_from_a_call(value):
    result = analysis(mentioned_references=[value])
    _tidy_identity(result, {"phone": "", "transcript": ""})
    assert result.mentioned_references == []


@pytest.mark.parametrize("value", REFERENCES_THAT_STAY)
def test_anything_that_could_be_a_reference_survives_a_call(value):
    result = analysis(mentioned_references=[value])
    _tidy_identity(result, {"phone": "", "transcript": ""})
    assert result.mentioned_references == [value]


@pytest.mark.parametrize("value", DATES_THAT_GO)
def test_a_date_alone_is_dropped_from_an_email(value):
    from app.llm import _tidy_writer_identity

    result = _mail(mentioned_references=[value])
    _tidy_writer_identity(result, {"fromEmail": "writer@example.com"})
    assert result.mentioned_references == []


@pytest.mark.parametrize("value", REFERENCES_THAT_STAY)
def test_anything_that_could_be_a_reference_survives_an_email(value):
    from app.llm import _tidy_writer_identity

    result = _mail(mentioned_references=[value])
    _tidy_writer_identity(result, {"fromEmail": "writer@example.com"})
    assert result.mentioned_references == [value]


def test_the_date_filter_leaves_the_real_reference_beside_it():
    """The shape that matters most: a caller who gives a reference *and* a date
    in one breath. Dropping the date must not cost the reference, and the order
    of what is left must be the order it was said in."""
    result = analysis(
        mentioned_references=["17th of November", "PW-2026-0075", "24th"],
    )
    _tidy_identity(result, {"phone": "", "transcript": ""})
    assert result.mentioned_references == ["PW-2026-0075"]


def test_names_are_not_filtered_by_shape():
    """`mentioned_names` goes through the same loop and must not be touched by
    this. A filter there could drop a real surname and buys nothing: a name is
    never submitted as an identifier the CRM looks up."""
    result = analysis(mentioned_names=["24th", "Fictional Child"])
    _tidy_identity(result, {"phone": "", "transcript": ""})
    assert result.mentioned_names == ["24th", "Fictional Child"]
