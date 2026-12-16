"""Matching an email to a case: what is extracted, what is sent, what is kept.

The requirement behind this file is Ticket 0.1's Case Matching section, whose
acceptance criterion is that "no communication is silently lost". Two rules in
this agent used to lose them, and both are gone:

  * an email whose analysis found no `case_ref` was never submitted at all
    (`crm_status = "skipped"`, outcome SKIPPED_NO_CASE); and
  * a reschedule or cancellation was submitted only when BOTH a case and a
    session reference had been found.

Neither was a CRM requirement -- `case_ref` is optional on its intake schema and
/intake/communication deliberately does not resolve it. The voice agent removed
the same two rules for the same reason, and its own notes record that together
they "accounted for most of the calls that vanished".

What replaces them is a judgement a coordinator makes: every analysed email is
submitted, carrying whatever identifying evidence was read off it, and the CRM
answers with candidate cases for a person to confirm.
"""

from __future__ import annotations

import pytest

from app.crm_sync import _suggestions_of, identity_of, suggested_case


class TestIdentityOf:
    """The evidence sent to the CRM so it can match the sender to a case."""

    def test_it_sends_every_identifier_the_analysis_found(self):
        out = identity_of(
            {
                "caller_name_stated": "Invented Parent",
                "date_of_birth": "3 March 2016",
                "contact_number_stated": "07700 900123",
                "caller_email_stated": "someone@example.com",
                "mentioned_names": ["Madeup Child"],
                "mentioned_references": ["ZE25P00344"],
            }
        )
        assert out == {
            "caller_name_stated": "Invented Parent",
            "date_of_birth": "3 March 2016",
            "contact_number_stated": "07700 900123",
            "caller_email_stated": "someone@example.com",
            "mentioned_names": ["Madeup Child"],
            "mentioned_references": ["ZE25P00344"],
        }

    def test_an_empty_field_is_omitted_rather_than_sent_blank(self):
        """A reviewer should see the two fields that have something in them, not
        six rows of blanks among which the one real value is lost."""
        out = identity_of(
            {
                "caller_name_stated": "Invented Parent",
                "date_of_birth": "",
                "contact_number_stated": "   ",
                "mentioned_names": [],
            }
        )
        assert out == {"caller_name_stated": "Invented Parent"}

    def test_nothing_identified_sends_nothing(self):
        assert identity_of({}) == {}
        assert identity_of({"summary": "A general enquiry."}) == {}

    def test_a_none_inside_a_list_never_reaches_a_coordinator(self):
        """str(None) is "None", which is truthy, and would put the word None in
        front of a coordinator as though a sender had written it."""
        out = identity_of({"mentioned_names": ["Real Name", None, "", "  "]})
        assert out == {"mentioned_names": ["Real Name"]}

    def test_a_non_string_cannot_break_the_submission(self):
        """This builds an HTTP body, and the submission is worth more than the
        field."""
        out = identity_of({"mentioned_references": [12345, "PW-2026-0001"]})
        assert out == {"mentioned_references": ["12345", "PW-2026-0001"]}

    def test_the_field_names_are_the_ones_the_crm_matches_on(self):
        """Not cosmetic. The CRM matches on these exact keys, so a name chosen
        to read better for email would be carried all the way there and silently
        ignored -- the agent would look correct and match nothing.

        Pinned against the voice agent's own tuple, which is what the CRM was
        built against.
        """
        from app.crm_sync import _IDENTITY_FIELDS

        assert _IDENTITY_FIELDS == (
            "caller_name_stated",
            "date_of_birth",
            "contact_number_stated",
            "caller_email_stated",
            "mentioned_names",
            "mentioned_references",
        )


class TestReadingTheCrmsSuggestion:
    def test_a_suggestion_is_kept_field_by_field(self):
        kept = _suggestions_of(
            {
                "match_suggestions": [
                    {
                        "case_ref": "PW-2026-0041",
                        "family_name": "Invented",
                        "confidence": 87,
                        "band": "likely",
                        "reasons": ["The sender's address is held on this case."],
                        "case_id": "e0e0e0e0-0000-0000-0000-000000000000",
                        "something_new": "added by a later CRM",
                    }
                ]
            }
        )
        assert kept[0]["case_ref"] == "PW-2026-0041"
        assert kept[0]["confidence"] == 87
        # A whitelist, so a field the CRM adds later cannot start being stored
        # here without somebody deciding that it should. `case_id` is its
        # internal row id and means nothing on a mere suggestion.
        assert "case_id" not in kept[0]
        assert "something_new" not in kept[0]

    @pytest.mark.parametrize(
        "ack",
        [
            {},
            {"match_suggestions": None},
            {"match_suggestions": "not a list"},
            {"match_suggestions": ["not a dict"]},
            {"match_suggestions": [{"family_name": "No reference"}]},
        ],
    )
    def test_anything_malformed_reads_as_no_opinion(self, ack):
        """A different system's HTTP response. The agent must not fail an email
        over the shape of an advisory field."""
        assert _suggestions_of(ack) == []

    def test_the_list_is_bounded(self):
        """A second bound, so a CRM that changed its mind cannot make this agent
        store an unbounded list on every email."""
        many = {"match_suggestions": [{"case_ref": f"PW-2026-{i:04d}"} for i in range(50)]}
        assert len(_suggestions_of(many)) == 5


class TestTheStoredCase:
    def test_it_is_always_a_suggestion_never_a_confirmation(self):
        """`status` is set here and nowhere else on this path. A confirmation is
        written only by `api.crm_callback`, from a coordinator's decision, and
        nothing in crm_sync can produce one."""
        out = suggested_case([{"case_ref": "PW-2026-0041", "confidence": 87}])
        assert out["status"] == "suggested"

    def test_no_suggestion_is_a_different_thing_from_a_weak_one(self):
        """NULL means the CRM said nothing, not that it looked and shrugged."""
        assert suggested_case([]) is None

    def test_the_runners_up_are_kept(self):
        """A coordinator reading "87% -- Okafor" with no idea that
        "Okafor-Smith" scored 81 is being shown a decision where there was a
        close call."""
        out = suggested_case(
            [
                {"case_ref": "PW-2026-0041", "family_name": "Invented", "confidence": 87},
                {"case_ref": "PW-2026-0042", "family_name": "Invented-Smith", "confidence": 81},
            ]
        )
        assert out["case_ref"] == "PW-2026-0041"
        assert out["alternatives"] == [
            {"case_ref": "PW-2026-0042", "family_name": "Invented-Smith", "confidence": 81}
        ]

    def test_a_lone_candidate_has_no_alternatives_key(self):
        out = suggested_case([{"case_ref": "PW-2026-0041"}])
        assert "alternatives" not in out


def test_no_email_is_dropped_for_want_of_a_case_reference():
    """The acceptance criterion itself, asserted against the source.

    `after_email_analysis` must no longer contain a branch that skips submission
    because `case_ref` is absent. Read from the source rather than exercised
    through a fake CRM because the rule is about which branches EXIST -- a test
    driving one path cannot show that the losing path is gone, and that path is
    the whole defect.

    The same shape as test_crm_idempotency_key.py, which reads this function's
    source for the same reason.
    """
    import inspect
    import io as _io
    import tokenize

    from app import crm_sync

    source = inspect.getsource(crm_sync.after_email_analysis)

    # Comments stripped before the check, with `tokenize` rather than by hand:
    # the comment explaining *why* this branch was removed says SKIPPED_NO_CASE,
    # and a test that cannot tell that from a live branch would force the
    # explanation to be deleted to stay green. A line-based strip would also
    # mangle a `#` inside a string; the tokenizer will not.
    #
    # Dedented first -- this is a nested function's source, so it arrives
    # indented and the tokenizer rejects that as an IndentationError.
    import textwrap

    readable = textwrap.dedent(source)
    code = "".join(
        tok.string if tok.type != tokenize.COMMENT else ""
        for tok in tokenize.generate_tokens(_io.StringIO(readable).readline)
    )

    assert "SKIPPED_NO_CASE" not in code, (
        "an email with no case reference is being dropped again; `case_ref` is "
        "optional on the CRM's intake schema and a coordinator is the only one "
        "who can decide which case an unmatched email belongs to"
    )
    # Every branch that submits must carry the identifying evidence, or the CRM
    # has nothing to match on and the suggestion comes back empty every time.
    assert code.count("**identity_of(analysis)") == 3, (
        "each of the three submission branches (referral, change request, "
        "communication) must send the identifiers the CRM matches on"
    )
