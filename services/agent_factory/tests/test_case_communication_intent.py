"""When an email about a case is classified `NONE`, the CRM never sees it.

This exists because of a defect found in production. A family email was sent to
the monitored `coordinator@` mailbox:

    Subject: Contact arrangements for Shail
    This is Alexander Shaw. I spoke to someone last week about contact
    arrangements for my children Shail Shaw and Aidy Ranjan. I wanted to
    check where things stand with the schedule [...]

It was stored as `intent=NONE`, `category=general_enquiry`, `crm_status=none`:
never submitted, so `crm_case` stayed NULL and no case was ever matched.

The cause was in the prompt, not the model. `CASE_COMMUNICATION` was defined as
"an update, question, or general contact about an existing case (a case
reference like PW-2026-0001 may be quoted)" -- and nothing in that email states
that a case is open. Run on `gpt-4o-mini` the same body classified
`CASE_COMMUNICATION` 5/5; on `gpt-5.4`, which is what production runs
(`OPENAI_MODEL` on the `agent_factory` Railway service), it classified `NONE`
3/3. A stricter reader, a definition that did not tell it what to do when the
sender never says so.

Why this matters more than one email: `crm_sync` forwards only REFERRAL,
CASE_COMMUNICATION, RESCHEDULE and CANCEL. `NONE` returns `NO_ACTION` before
any submission, so the `WriterIdentity` fields -- the caller name, other names,
number and DOB the CRM matches a case on -- are extracted and then discarded.
`caller_name_stated` was correctly read as "Alexander Shaw" on every one of the
`NONE` runs above. The extraction worked; the gate in front of it did not.

These test the half that does not depend on the model: that the prompt says
what to do when no reference is quoted, and that it says it for email only.

    .venv/Scripts/python.exe -m pytest tests/ -q
"""

from __future__ import annotations

import inspect

from app import llm


def _email_prompt() -> str:
    return inspect.getsource(llm._analyze_llm)


def _call_prompt() -> str:
    return inspect.getsource(llm._analyze_call_llm)


class TestTheEmailPromptCoversAnUnquotedCase:
    """The defect was silence, not a wrong rule: the definition did not say
    which way to go when the sender quotes no reference and never states that a
    case is open. These assert it now does."""

    def test_it_says_most_real_messages_quote_no_reference(self):
        assert "quote none" in _email_prompt()

    def test_it_names_who_writes_in_without_a_reference(self):
        prompt = _email_prompt()
        for who in ("parent", "carer", "relative", "professional"):
            assert who in prompt, who

    def test_it_resolves_the_tie_towards_the_crm(self):
        """The rule that fixes the bug: when a specific named child or family is
        concerned, CASE_COMMUNICATION beats NONE."""
        prompt = _email_prompt()
        assert "Choose this over NONE" in prompt
        assert "specific named child or family" in prompt

    def test_it_gives_the_reason_the_costs_are_not_symmetric(self):
        """An unmatched communication is read by a coordinator; a `NONE` is read
        by nobody. The prompt carries that asymmetry, as the referral
        safeguarding-flag guidance above it already does."""
        assert "never reaches the CRM at all" in _email_prompt()


class TestTheChangeIsEmailOnly:
    """The call prompt has its own `CASE_COMMUNICATION` bullet and its own
    `- NONE: none of the above.` line. Voice already matches cases in
    production, so it was deliberately left alone.

    This test is the record of that boundary: if the same wording is ever
    wanted for calls, somebody has to come here and say so.
    """

    def test_the_new_wording_is_not_in_the_call_prompt(self):
        assert "Choose this over NONE" not in _call_prompt()
        assert "never reaches the CRM at all" not in _call_prompt()

    def test_the_call_prompt_still_defines_the_intent(self):
        assert "CASE_COMMUNICATION" in _call_prompt()


class TestTheIntentStillGatesTheCrm:
    """A guard on the thing the prompt change is for. If `NONE` ever stops
    meaning "not submitted", this prompt work is no longer the fix and the
    docstring above is misleading."""

    def test_none_is_still_a_declared_intent(self):
        assert "NONE" in llm.CrmFields.model_fields["intent"].annotation.__args__

    def test_identity_is_asked_for_whatever_the_intent(self):
        """The fields the CRM matches on are requested for every email -- which
        is exactly why a `NONE` that drops them is a loss, not a no-op."""
        prompt = _email_prompt()
        assert "for EVERY email whatever its intent" in prompt
        assert "caller_name_stated" in prompt
