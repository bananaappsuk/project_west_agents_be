"""Model access for agents.

Structured email analysis via OpenAI. When the API key is a placeholder ("dummy",
empty, etc.), a deterministic heuristic stub is used instead so the whole pipeline
runs without a paid key — it switches to the live LLM automatically once a real
`sk-...` key is set.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from .config import settings
from . import reply_facts, taxonomy

log = logging.getLogger("agent_factory")

_PLACEHOLDER_KEYS = {"", "dummy", "sk-dummy", "changeme", "none", "null"}

# ─────────────────────────────────────────────────────────────────────────────
# CRM intake routing — shared by mail and call analysis
#
# Both the Mail Agent and Voice Agent forward certain messages on to an external CRM
# (referrals, case communications, session reschedule/cancel requests). Rather than a
# second LLM call per item, these fields ride along on the existing analysis call —
# see CRM_MAIL_VOICE_AGENT_BUILD_SPEC.md's "one shared AI-analysis component" principle.
# `case_ref`/`meeting_reference` are always re-derived by regex after the model runs
# (see _find_case_ref/_find_meeting_ref below) — a rigid formatted code is more reliable
# to extract with a pattern match than to trust a model to transcribe verbatim.
# ─────────────────────────────────────────────────────────────────────────────

_CASE_REF_RE = re.compile(r"\bPW-\d{4}-\d{3,}\b", re.IGNORECASE)
_MEETING_REF_RE = re.compile(r"\bPW-M-\d{4,}\b", re.IGNORECASE)

#: A referral the CRM has already created. The website posts a referral straight to
#: the CRM, which then emails referrals@ to tell staff it happened — so that notice
#: arrives in a monitored mailbox reading exactly like a referral request, because
#: it quotes the whole form back.
#:
#: Submitting one as a new referral would create a second record for a family that
#: already has one. That has not happened yet only because every referral was being
#: rejected for an unrelated reason (a 152-character idempotency key against a
#: 120-character limit); with that fixed, the next notice would have gone through.
#: 9 of the 23 referrals that failed were these.
_REFERRAL_REF_RE = re.compile(r"\bPW-R-\d{4}-\d{3,}\b", re.IGNORECASE)

# The CRM's actual enums (app/core/enums.py: ReferralSource, ServiceType) — the
# prompt must only offer values the CRM will accept, or a REFERRAL 422s outright.
_REFERRER_TYPES = "SELF, LOCAL_AUTHORITY, CAFCASS, SOLICITOR, FAMILY_MEDIATION, COURT, OTHER"

#: The CRM's controlled safeguarding vocabulary. Not decoration: on conversion the
#: first three set the case's risk level to HIGH, the rest to MEDIUM, and none at
#: all to LOW. Every referral we have sent so far converted at LOW, including the
#: fifteen our own classifier had marked as a safeguarding concern, because this
#: field was never populated.
#:
#: A value outside the list is a 422 rather than a silent downgrade — deliberate on
#: their side, since an unrecognised flag would never match their high-risk set and
#: a real abduction risk would quietly file as routine.
_SAFEGUARDING_FLAGS = (
    "domestic_abuse",
    "child_abuse_neglect",
    "substance_misuse",
    "mental_health",
    "abduction_risk",
    "violence_or_aggression",
    "relevant_convictions",
)
_SERVICE_TYPES = (
    "SUPERVISED_FAMILY_TIME, SUPPORTED_FAMILY_TIME, COMMUNITY_FAMILY_TIME, "
    "VIRTUAL_FAMILY_TIME, FAMILY_TIME_HANDOVER, INDIRECT_FAMILY_TIME, "
    "FAMILY_TIME_ASSESSMENT, PROGRESS_REVIEW, FAMILY_SUPPORT, MENTORING, "
    "PRE_VISIT_MEETING, or UNSPECIFIED if it's not clearly one of these"
)


def _find_case_ref(text: str) -> str:
    m = _CASE_REF_RE.search(text or "")
    return m.group(0).upper() if m else ""


def _find_meeting_ref(text: str) -> str:
    m = _MEETING_REF_RE.search(text or "")
    return m.group(0).upper() if m else ""


def _classify_intent_stub(text: str, case_ref: str) -> str:
    """Keyword heuristic used only in no-API-key stub mode. A real LLM key does this
    classification itself (see the system prompts below) — this is deliberately coarse,
    mirroring the rest of this file's stub-vs-LLM quality gradient."""
    t = (text or "").lower()
    session_words = ("session", "appointment", "contact", "visit", "meeting", "booking")
    if any(w in t for w in ("referral", "please refer", "refer us", "referring", "new referral")):
        return "REFERRAL"
    if any(w in t for w in ("reschedule", "move the session", "change the time", "different day", "different time")):
        return "RESCHEDULE"
    if any(w in t for w in ("cancel", "can't make", "won't be able", "will not be able")) and any(w in t for w in session_words):
        return "CANCEL"
    if case_ref:
        return "CASE_COMMUNICATION"
    return "NONE"


class ReferralChild(BaseModel):
    """A bare `dict` field breaks OpenAI's structured-output mode (it requires every
    nested object in the schema to declare additionalProperties: false, which only a
    named model — not a free-form dict — can do), so this is spelled out explicitly."""
    name: str = ""
    age: str = ""


class Commitment(BaseModel):
    """One thing somebody said they would do, and by when.

    A named model for the same reason as `ReferralChild`: OpenAI's
    structured-output mode requires every nested object in the schema to declare
    `additionalProperties: false`, which a free-form dict cannot.

    This is the raw material for the Case Management capabilities that act on
    what *should* happen rather than on what arrived -- a commitment given on a
    call or in an email is the thing a follow-up is later measured against. It is
    extracted here, beside the identifiers, because this is the only place that
    reads the words themselves.

    `quote` is what makes the rest of it checkable, and is not decoration. A
    commitment is an assertion about something a person said; without the words
    it came from, a coordinator cannot tell a real promise from a model's
    inference about one, and `_tidy_commitments` drops any entry whose quote
    cannot be found in the source. That is the same trade every guard in this
    file makes: a blank is harmless, an invention is acted on.
    """

    what: str = Field(
        default="",
        description=(
            "The action promised, in a few words and in the third person — "
            "'confirm the Friday session time', 'send the contact details'."
        ),
    )
    owner: Literal["US", "THEM", "UNCLEAR"] = Field(
        default="UNCLEAR",
        description=(
            "Who owes it. US when Project West or its staff member promised it, "
            "THEM when the caller or correspondent did, UNCLEAR when the words "
            "do not settle it. Do not guess from who is more likely to act."
        ),
    )
    owner_name: str = Field(
        default="",
        description=(
            "The name of the specific person who owes it, if one was said. "
            "Empty otherwise — never the organisation's name."
        ),
    )
    due: str = Field(
        default="",
        description=(
            "ISO 8601 date the commitment is due (YYYY-MM-DD), worked out from "
            "the date given above for this message. Empty when no time was "
            "given at all — do not invent one, and do not treat 'soon' or "
            "'shortly' as a date."
        ),
    )
    quote: str = Field(
        default="",
        description=(
            "The words the commitment came from, copied EXACTLY from the text "
            "above — the shortest span that still contains the promise. An "
            "entry whose quote is not found verbatim in the source is discarded."
        ),
    )


#: The commitments instruction, shared verbatim by both prompts.
#:
#: One constant rather than two passages, unlike the identity instructions above
#: it, and for a reason `case_review` makes in the services: a coordinator who
#: reads the call queue and then the email queue must be shown the same
#: judgement. What counts as a promise does not differ between a sentence
#: somebody typed and a sentence a transcriber heard; where the words come from
#: is already said by the prompt around it.
_COMMITMENT_PROMPT = (
    "\n\nSeparately again, and for EVERY message whatever its intent, fill in "
    "`commitments`: everything either side said they would do. One entry per "
    "promise:\n"
    "- what: the action, in a few words.\n"
    "- owner: US when Project West or its staff member promised it, THEM when "
    "the other party did, UNCLEAR when the words do not settle it. Do not work "
    "it out from who would usually do such a thing.\n"
    "- owner_name: the name of the person who owes it, if one was given. Blank "
    "otherwise, and never an organisation.\n"
    "- due: the date it is due, as YYYY-MM-DD, worked out from the date given "
    "above and from nothing else — you do not otherwise know what today is. "
    "Blank when no time was given at all: 'soon', 'shortly' and 'as soon as "
    "possible' are not dates.\n"
    "- quote: the words the promise came from, copied EXACTLY — the shortest "
    "span that still contains it.\n"
    "An entry whose quote is not found word-for-word in the text is thrown "
    "away, so copy it rather than tidy or paraphrase it. Only an undertaking "
    "counts: \"I'll confirm the time on Friday\" is a commitment, \"we usually "
    "confirm on Fridays\" is not, and neither is a question about whether "
    "something will happen. An empty list is the right answer for most "
    "messages. A promise nobody made is worse than none at all — it becomes a "
    "task somebody chases."
)


class CrmFields(BaseModel):
    """Extracted whenever the message is a referral, a case update, or a session
    reschedule/cancel request — otherwise left at these defaults (intent="NONE")."""
    intent: Literal["REFERRAL", "CASE_COMMUNICATION", "RESCHEDULE", "CANCEL", "NONE"] = "NONE"
    case_ref: str = Field(default="", description="The case reference (e.g. PW-2026-0001) if mentioned, else empty")
    meeting_reference: str = Field(default="", description="The session/meeting reference (e.g. PW-M-000045) if mentioned, else empty")
    preferred_start_at: str = Field(default="", description="ISO 8601 datetime of a newly-requested session time, only for RESCHEDULE, else empty")
    referrer_name: str = Field(default="", description="Name of the person making the referral, if this is a REFERRAL")
    referrer_type: str = Field(default="", description="SELF, LOCAL_AUTHORITY, CAFCASS, SOLICITOR, FAMILY_MEDIATION, COURT, or OTHER — only for REFERRAL")
    service_requested: str = Field(default="", description="One of the CRM's service codes if it's clearly one of them, else UNSPECIFIED — only for REFERRAL")
    help_needed: str = Field(default="", description="What the referrer is asking for, only for REFERRAL")
    children: list[ReferralChild] = Field(default_factory=list, description="Children mentioned, only for REFERRAL")
    child_lives_with: str = Field(default="", description="Who the child currently lives with, only for REFERRAL")
    requesting_adult_name: str = Field(default="", description="Name of the requesting adult, only for REFERRAL")
    relationship_to_child: str = Field(default="", description="The requesting adult's relationship to the child, only for REFERRAL")
    safeguarding_flags: list[str] = Field(
        default_factory=list,
        description=(
            "Specific safeguarding risks stated or implied, from the controlled list, "
            "only for REFERRAL. Empty list when none apply."
        ),
    )


class WriterIdentity(BaseModel):
    """Who wrote in, in their own words — the identifiers a case match is made from.

    The email counterpart of `CallerIdentity`, and deliberately a separate class
    rather than a reuse of it. The field *names* are identical because they have
    to be: the CRM matches on these exact keys (see `crm_sync._IDENTITY_FIELDS`
    on both agents), so a better-reading `writer_name_stated` would be carried
    all the way to the CRM and silently ignored there. The *descriptions*
    differ because they are what the model is actually told, and `CallerIdentity`
    says "as they say it", "spoken aloud", "callers spell these out" — all of
    which is wrong guidance for reading an email and would degrade the answer.

    Why this is needed at all, and it is the same reason `CallerIdentity` was:
    every identifying field on `CrmFields` is documented "only for REFERRAL", so
    a family emailing about a case they already have was analysed with nothing
    identifying extracted. An email that did not quote a case reference could
    therefore not be matched to anything -- and, until this, was not even sent:
    `crm_sync` skipped it as SKIPPED_NO_CASE. These six are asked for on *every*
    email, whatever the intent.

    Everything here is what the sender wrote, not what is true. People misspell
    their own children's names and transpose digits, so these are evidence for a
    coordinator to confirm, never a fact to file against a case unchecked.
    """

    caller_name_stated: str = Field(
        default="",
        description=(
            "The sender's own name as they give it in the message itself — a "
            "sign-off, or an introduction in the body. Not the display name on "
            "the From line. Empty if they never give it."
        ),
    )
    date_of_birth: str = Field(
        default="",
        description=(
            "A date of birth given for anyone in the message — a child or an "
            "adult — exactly as written. Empty if none is given."
        ),
    )
    contact_number_stated: str = Field(
        default="",
        description=(
            "A phone number the sender gives to be reached on. Often in a "
            "signature. Empty if none is given."
        ),
    )
    caller_email_stated: str = Field(
        default="",
        description=(
            "A DIFFERENT email address the sender asks to be contacted on "
            "instead of the one they wrote from. Empty unless they actually ask "
            "for that — never copy the From address here, and never an address "
            "belonging to Project West itself."
        ),
    )
    mentioned_names: list[str] = Field(
        default_factory=list,
        description=(
            "Every other person's name mentioned — children, family members, "
            "social workers, solicitors. Empty list if none."
        ),
    )
    mentioned_references: list[str] = Field(
        default_factory=list,
        description=(
            "Any reference, code or number quoted that could identify a case or "
            "a family, copied verbatim — including court and local-authority "
            "references that are not Project West's own format. Empty list if none."
        ),
    )


class MailAnalysis(CrmFields, WriterIdentity):
    summary: str = Field(description="One-line summary of what the email is asking for")
    category: taxonomy.Category = Field(
        default="unclassified",
        description="Exactly one controlled PW category code (see taxonomy.py / brief Reference 1)",
    )
    flags: list[str] = Field(
        default_factory=list,
        description="Cross-cutting flags that apply, from: " + ", ".join(taxonomy.FLAG_NAMES),
    )
    priority: Literal["High", "Medium", "Low"]
    needs_reply: bool = Field(description="Whether this email warrants a reply to the sender")
    suggested_reply: str = Field(default="", description="A drafted reply if one is needed, else empty")
    confidence: float = Field(ge=0.0, le=1.0, description="0-1 confidence in the classification")
    #: Declared here and on `CallAnalysis` rather than on the shared `CrmFields`,
    #: the same way the identity fields are. Putting it on `CrmFields` would mean
    #: one description, written for one channel, reaching both -- and what counts
    #: as a promise reads differently in a sentence somebody typed and a sentence
    #: a transcriber heard. Each agent asks in its own wording; the shape is one.
    commitments: list[Commitment] = Field(
        default_factory=list,
        description=(
            "Everything either side said they would do, with the words it came "
            "from. Empty list when the email promises nothing."
        ),
    )


def _is_real_key() -> bool:
    key = (settings.openai_api_key or "").strip()
    return bool(key) and key.lower() not in _PLACEHOLDER_KEYS and key.startswith("sk-")


def analyze_email(email: dict) -> MailAnalysis:
    result = _analyze_llm(email) if _is_real_key() else _analyze_stub(email)
    text = f"{email.get('subject', '')} {email.get('body', '')}"
    # The model's own answer is kept only when it is itself a well-formed PW
    # reference. Falling back to it unchecked let a court or local-authority
    # reference through as a case_ref — "ZE25P00344" reads like a case number to a
    # model, but the CRM hard-404s an unknown case_ref, so it would be sent and
    # rejected. Discarding it leaves the item skipped for a coordinator to link,
    # which is the safe outcome: a contact filed against the wrong family's case is
    # worse than one filed against none.
    result.case_ref = _find_case_ref(text) or _find_case_ref(result.case_ref)
    result.meeting_reference = (
        _find_meeting_ref(text) or _find_meeting_ref(result.meeting_reference)
    )
    # An email quoting a PW-R- reference is about a referral the CRM already holds,
    # whatever it looks like. The CRM's own "new referral received" notice quotes the
    # submitted form in full, so a classifier reading it sees a textbook referral
    # request -- and forwarding that back would create a duplicate record for a real
    # family. The reference is decisive: the CRM issued it, so the referral exists.
    if result.intent == "REFERRAL" and _REFERRAL_REF_RE.search(text):
        result.intent = "NONE"
    # Last, so it trims whatever the branches above left behind. Takes the email
    # so the contact-address guard has the From line to compare against; without
    # it a stated address cannot be told from the sender's own and is kept, which
    # is the harmless direction for a field a coordinator reads.
    _tidy_writer_identity(result, email)
    # Checked against the same `text` the reference guards above used, so a quote
    # is matched against subject and body together -- a promise made in a subject
    # line is still a promise.
    _tidy_commitments(result, text, _email_day(email))
    result.suggested_reply = reply_facts.tidy(result.suggested_reply)
    return result


def _analyze_llm(email: dict) -> MailAnalysis:
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_openai import ChatOpenAI

    # No temperature pinned — some reasoning models (gpt-5.x, o-series) reject non-default values.
    llm = ChatOpenAI(model=settings.openai_model, api_key=settings.openai_api_key)
    analyzer = llm.with_structured_output(MailAnalysis)
    system = (
        "You triage inbound email for Project West, a UK family-services organisation "
        "(supervised family time, referrals, safeguarding). Produce a one-line summary, "
        "a priority (High, Medium, Low), whether a reply to the sender is warranted, and "
        "— if so — a short, formal and professional suggested reply addressed to the sender by "
        "first name. Set confidence 0-1.\n\n"
        "Write every piece of free text you produce — the summary and any "
        "suggested reply — in British English spelling and usage (organise, "
        "recognise, behaviour, apologise, programme, enquiry; DD/MM/YYYY dates) and "
        "in a formal, professional tone. This applies to your own prose only: never "
        "re-spell or translate the controlled values below (category, flags, intent, "
        "referrer_type, service_requested, safeguarding_flags) — return those "
        "exactly as listed.\n\n"
        "Choose exactly one `category` from this controlled list, using the code:\n"
        f"{taxonomy.prompt_category_list()}\n"
        "Use `unclassified` when no category safely applies or two compete — that is a "
        "correct answer, not a failure, and routes the item to staff for review.\n\n"
        "Independently set `flags` to every cross-cutting flag that applies (an empty "
        "list is fine). These do not replace the category:\n"
        f"{taxonomy.prompt_flag_list()}\n"
        "Set `safeguarding_indicator` whenever the message suggests a possible risk to a "
        "child or vulnerable adult, even when another category is the primary one, and "
        "even if you are unsure — a false positive there is reviewed by a person, "
        "whereas a miss is not.\n\n"
        "Also classify `intent`, used to route this email to the CRM:\n"
        f"- REFERRAL: someone is asking to refer a family/child for a new service (not yet "
        f"an existing case). Fill referrer_name, referrer_type (one of: {_REFERRER_TYPES}), "
        f"service_requested (one of: {_SERVICE_TYPES}), help_needed, children, "
        "child_lives_with, requesting_adult_name, relationship_to_child from what is "
        "explicitly stated — leave any you can't find blank.\n"
        f"  Also set safeguarding_flags to every one of these that the message states or "
        f"clearly implies, as an empty list when none do: {', '.join(_SAFEGUARDING_FLAGS)}. "
        "These set the case's risk level, so err toward including one: a flag raised in "
        "error is reviewed by a person, a flag missed is not. Use only these exact "
        "values.\n"
        "- CASE_COMMUNICATION: an update, question, or general contact about an existing "
        "case. A case reference like PW-2026-0001 may be quoted, but most real ones "
        "quote none: a parent, carer, relative or professional writing about a named "
        "child, about contact or family-time arrangements, or about sessions at the "
        "centre is a case communication even when no reference is given and the "
        "message never states that a case is open. Choose this over NONE whenever the "
        "message concerns a specific named child or family: a communication the CRM "
        "cannot match is read and linked by a coordinator, whereas one classified NONE "
        "never reaches the CRM at all.\n"
        "- RESCHEDULE: asking to move a session/appointment to a different time. Also set "
        "preferred_start_at (ISO 8601) if a new time is proposed.\n"
        "- CANCEL: asking to cancel a session/appointment.\n"
        "- NONE: none of the above.\n"
        "Never invent a case reference, meeting reference, or name that isn't literally in "
        "the message — leave the field blank instead.\n\n"
        # Asked for on EVERY email regardless of intent. The CRM matches a
        # message to a case on these, and the commonest real email -- a family
        # writing about a case they already have, quoting no reference -- sets
        # none of the REFERRAL fields above. Without these there is nothing for
        # the CRM to match on and the contact reaches a coordinator unlinked.
        "Finally, and for EVERY email whatever its intent, extract who wrote in. "
        "These are used to match the message to an existing case, so give them "
        "even when the message is a referral or is about nothing in particular:\n"
        "- caller_name_stated: the sender's own name as written in the message "
        "(a sign-off or an introduction), not the display name on the From line.\n"
        "- date_of_birth: any date of birth given, for a child or an adult, as written.\n"
        "- contact_number_stated: a phone number they give to be reached on, "
        "often in a signature.\n"
        "- caller_email_stated: a DIFFERENT address they ask to be contacted on "
        "instead of the one they wrote from. Leave blank otherwise — do not copy "
        "the From address, and never an @projectwest address.\n"
        "- mentioned_names: every other person named — children, family, social "
        "workers, solicitors.\n"
        "- mentioned_references: any reference, code or number quoted that could "
        "identify a case or family, verbatim, including court and local-authority "
        "references in formats that are not Project West's own.\n"
        "Copy these only from the message. An invented name or date of birth is "
        "worse than a blank: it is evidence a coordinator may act on."
        + _COMMITMENT_PROMPT
        + reply_facts.prompt_block()
    )
    # The day the email arrived, written out in full, for the same reason the
    # call prompt carries the day of the call: a model asked to date "by Friday"
    # has nothing to count from otherwise. Left out when the record has no usable
    # date, rather than guessed -- `_tidy_commitments` then drops any due date
    # that comes back, because one that cannot be checked is not one to act on.
    day = _email_day(email)
    when = f"Received on: {_written_day(day)}\n" if day else ""
    human = (
        f"From: {email.get('from')} <{email.get('fromEmail')}>\n"
        f"{when}"
        f"Subject: {email.get('subject')}\n\n{email.get('body')}"
    )
    return analyzer.invoke([SystemMessage(content=system), HumanMessage(content=human)])


def _analyze_stub(email: dict) -> MailAnalysis:
    subject = (email.get("subject") or "").strip()
    body = (email.get("body") or "").strip()
    text = f"{subject} {body}"

    case_ref = _find_case_ref(text)
    category, flags = taxonomy.classify_stub(text, case_ref=case_ref)

    if "urgent" in flags or taxonomy.is_safeguarding(category, flags):
        priority = "High"
    elif "?" in body or "please" in text.lower():
        priority = "Medium"
    else:
        priority = "Low"

    first_line = body.split("\n", 1)[0] if body else subject
    summary = (first_line or "(no content)")[:160]

    first_name = (email.get("from") or "there").split()[0]
    # A draft is wanted for most categories (a referral acknowledgement is
    # explicitly required by §5.1); whether it may *send* is decided later by the
    # guardrail. Only the no-draft-at-all cases are suppressed here.
    needs_reply = not taxonomy.blocks_draft(category, flags)
    suggested = ""
    if needs_reply:
        suggested = (
            f"Hi {first_name},\n\nThank you for your message regarding \"{subject}\". "
            "We have received it and a member of the team will be in touch shortly.\n\n"
            "Kind regards,\nProject West"
        )
    intent = _classify_intent_stub(text, case_ref)
    referrer_fields: dict = {}
    if intent == "REFERRAL":
        referrer_fields = {
            "referrer_name": email.get("from", ""),
            "referrer_type": "SELF",
            "help_needed": (first_line or subject)[:300],
        }
    return MailAnalysis(
        summary=summary, category=category, flags=flags, priority=priority,
        needs_reply=needs_reply, suggested_reply=suggested, confidence=0.5,
        intent=intent, case_ref=case_ref, **referrer_fields,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Voice / call-recording analysis (voice-agent.call)
# ─────────────────────────────────────────────────────────────────────────────

class CallerIdentity(BaseModel):
    """Who rang, in their own words — the identifiers a case match is made from.

    Kept out of `CrmFields` and mixed into `CallAnalysis` alone, for one reason:
    `CrmFields` is shared with `MailAnalysis`, so a field added there changes
    what the Mail Agent asks the model for and what it sends. These are asked
    for on calls only, so email is left exactly as it was.

    Why they are needed at all: every identifying field on `CrmFields` is
    documented "only for REFERRAL", and the call prompt below asks for them
    under the REFERRAL bullet alone. A family ringing about a case they already
    have was therefore analysed with nothing identifying extracted — which is
    why a call that did not quote a case number could not be matched to
    anything. These five are asked for on *every* call, whatever the intent.

    Everything here is what the caller said, not what is true. A transcript
    mishears names and digits, so these are evidence for a coordinator to
    confirm, never a fact to file against a case unchecked.
    """

    caller_name_stated: str = Field(
        default="",
        description=(
            "The caller's own name as they say it in the conversation (not the "
            "caller-ID name). Empty if they never say it."
        ),
    )
    date_of_birth: str = Field(
        default="",
        description=(
            "A date of birth mentioned for anyone on the call — a child or an "
            "adult — exactly as spoken. Empty if none is given."
        ),
    )
    contact_number_stated: str = Field(
        default="",
        description=(
            "A phone number the caller gives to be reached on, if spoken aloud. "
            "Often not the number they are ringing from. Empty if none is given."
        ),
    )
    caller_email_stated: str = Field(
        default="",
        description=(
            "An email address given on the call, assembled into its normal "
            "written form. Callers spell these out rather than saying them as "
            "one word — 'T-A-Y-O, the number's 45, at hotmail dot com' is "
            "tayo45@hotmail.com — so join up what was spelled and drop the "
            "spelling aids ('H for Harry' contributes h). Only what was "
            "actually said: never complete a half-given address, and never use "
            "an address belonging to Project West itself. Empty if none."
        ),
    )
    mentioned_names: list[str] = Field(
        default_factory=list,
        description=(
            "Every other person's name mentioned — children, family members, "
            "social workers, solicitors. Empty list if none."
        ),
    )
    mentioned_references: list[str] = Field(
        default_factory=list,
        description=(
            "Any reference, code or number quoted that could identify a case or "
            "a family, copied verbatim — including court and local-authority "
            "references that are not Project West's own format. Empty list if none."
        ),
    )


class CallAnalysis(CrmFields, CallerIdentity):
    # The description reaches the model: it is part of the schema handed to
    # `with_structured_output`, so it has to agree with the system prompt or
    # the two pull against each other. Both used to say "one line", which is
    # why summaries dropped what was asked, what was agreed and who was to act.
    summary: str = Field(
        description=(
            "What happened on the call, in as many sentences as it genuinely "
            "takes (typically 2-5): who called whom, as the call's direction "
            "says, and about whom, what they asked, "
            "what they were told, anything agreed, and anything left "
            "outstanding. Do not pad a short call to reach a length."
        )
    )
    # Same controlled vocabulary as email (taxonomy.py) — PW classifies both channels
    # into Reference 1 of the capability brief, not into channel-specific categories.
    category: taxonomy.Category = Field(
        default="unclassified",
        description="Exactly one controlled PW category code (see taxonomy.py / brief Reference 1)",
    )
    flags: list[str] = Field(
        default_factory=list,
        description="Cross-cutting flags that apply, from: " + ", ".join(taxonomy.FLAG_NAMES),
    )
    priority: Literal["High", "Medium", "Low"]
    risk: Literal["High", "Medium", "Low"] = Field(description="Safeguarding / escalation risk")
    sentiment: Literal["Positive", "Neutral", "Negative"]
    needs_reply: bool = Field(description="Whether a follow-up reply to the customer is warranted")
    suggested_reply: str = Field(default="", description="A drafted reply if one is needed, else empty")
    confidence: float = Field(ge=0.0, le=1.0, description="0-1 confidence in the classification")
    #: See the note on `MailAnalysis.commitments`: declared on each agent rather
    #: than on the shared `CrmFields`, so each can be asked in its own wording.
    commitments: list[Commitment] = Field(
        default_factory=list,
        description=(
            "Everything either side said they would do, with the words it came "
            "from. Empty list when nothing was promised on the call."
        ),
    )


def analyze_call(call: dict) -> CallAnalysis:
    result = _analyze_call_llm(call) if _is_real_key() else _analyze_call_stub(call)
    text = call.get("transcript") or ""
    # Same guard as analyze_email: a reference the model produced is kept only if
    # it matches the CRM's own format. A transcript makes this likelier, not less —
    # a caller reading a court reference aloud is exactly how a non-PW code ends up
    # in the field.
    result.case_ref = _find_case_ref(text) or _find_case_ref(result.case_ref)
    result.meeting_reference = (
        _find_meeting_ref(text) or _find_meeting_ref(result.meeting_reference)
    )
    # An email quoting a PW-R- reference is about a referral the CRM already holds,
    # whatever it looks like. The CRM's own "new referral received" notice quotes the
    # submitted form in full, so a classifier reading it sees a textbook referral
    # request -- and forwarding that back would create a duplicate record for a real
    # family. The reference is decisive: the CRM issued it, so the referral exists.
    if result.intent == "REFERRAL" and _REFERRAL_REF_RE.search(text):
        result.intent = "NONE"
    _tidy_identity(result, call)
    _tidy_schedule(result, call)
    # Checked against the transcript alone. A commitment can only be evidenced by
    # words that were said, and the "Caller: name (number)" context line at the
    # top of the prompt is not that -- quoting it back is the failure this file's
    # first tests were written for.
    _tidy_commitments(result, text, _call_day(call))
    result.suggested_reply = reply_facts.tidy(result.suggested_reply)
    return result


#: Caps on the identity fields. Not validation -- a misheard name is still worth
#: showing a coordinator -- just a bound, so one confused transcript cannot put a
#: paragraph where a name goes, or a hundred entries in a list.
_IDENTITY_MAX_LEN = 150
_IDENTITY_MAX_ITEMS = 20

#: The fewest digits a callback number can have and still be one. Nine is the
#: UK subscriber line -- what is left of "+447736566681" once the country or
#: trunk prefix is taken off -- so it is both the shortest honest number and
#: the length the same-line comparison below already uses.
_PHONE_MIN_DIGITS = 9


def _digits(value: str) -> str:
    """Just the digits, so two renderings of one number compare equal.

    "+44 370 779 3917", "0370 779 3917" and "+443707793917" are the same line
    written three ways, and which one appears depends on the phone system
    rather than on anything a caller did.
    """
    return re.sub(r"\D", "", value or "")


#: Deliberately plain. This decides whether a string is *shaped* like an
#: address, not whether it is deliverable -- the domain check in the guard is
#: what ties it to the call, and a coordinator confirms it either way.
_EMAIL_RE = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)+")

#: Mailboxes that belong to an organisation rather than a person. The centre's
#: own address is read out on calls ("send it to info@..."), and an address
#: heard on a call is not necessarily the caller's. Matched on the local part
#: alone, so this holds for any organisation's domain and needs no setting
#: naming Project West's.
_ORG_MAILBOXES = frozenset({
    "info", "admin", "enquiries", "enquiry", "referrals", "referral",
    "contact", "contactus", "hello", "office", "support", "help",
    "reception", "accounts", "finance", "bookings", "noreply", "no-reply",
    "donotreply", "mail", "team",
})


#: Month names as a caller says them, long and short, for `_is_only_a_date`.
#: "sept" as well as "sep" because both are said and written.
_MONTH_WORDS = (
    "january|february|march|april|may|june|july|august|september|october"
    "|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
)

#: A `mentioned_references` value that is a date and nothing else.
#:
#: Three shapes, and only these three: a bare day ("15", "24th"), a day with a
#: month ("17th of November", "17 Nov 2026"), and a month with a day
#: ("November 17th"). A trailing year is allowed on the two that name a month,
#: and a trailing full stop on an abbreviation ("17 Nov.").
#:
#: Deliberately narrow. The field is submitted to the CRM inside
#: `identity_of`'s payload, and whether case matching *reads* it is an open
#: question with the CRM team -- so this removes only values that cannot be a
#: case reference under any answer to that question. A date is one of those: no
#: reference format in use here, Project West's `PW-YYYY-NNNN` or a court's
#: `FD20P00123` or a local authority's own, can be spelled as a bare day or a
#: day and a month.
#:
#: What it deliberately does NOT remove, pending that answer: three-or-more
#: digit numbers ("345"), hyphenated numbers ("19-9" -- a date to a human, a
#: reference in shape), place names ("Hammersmith and Fulham") and misheard
#: organisations ("CAFCAS"). All four are junk in the sample read on 16
#: December, and all four could be a reference read back imperfectly, which is
#: the one thing this must not throw away. Widen it when the CRM team says what
#: matching reads; do not widen it on the strength of the sample alone.
_DATE_ONLY_RE = re.compile(
    r"""^(?:
          \d{1,2}(?:st|nd|rd|th)?
        | \d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:""" + _MONTH_WORDS + r""")\.?
          (?:,?\s+\d{4})?
        | (?:""" + _MONTH_WORDS + r""")\.?\s+\d{1,2}(?:st|nd|rd|th)?
          (?:,?\s+\d{4})?
    )$""",
    re.IGNORECASE | re.VERBOSE,
)


def _is_only_a_date(text: str) -> bool:
    """Whether this `mentioned_references` value is a date and nothing more.

    Separated from the loops that call it so both agents ask one question, and
    so the shapes it accepts can be read without reading a loop. Only
    `mentioned_references` is passed through it: a name is never a date, and a
    filter over `mentioned_names` could drop a real surname for no gain.

    Why this exists (Verified, read-only query over live data, 16 December):
    11 recordings carried `mentioned_references`, 18 values between them, and
    not one was a case reference. Nine were dates -- "17th of November",
    "15th", "24th". The prompt asks for "any reference, code or number quoted
    that might identify a case", and "number" plus "might" is what collects
    them.

    The prompt is the other half of this fix and is intentionally left alone:
    a model told to be stricter is a model that may also drop the genuine
    reference said in the same breath, whereas a filter here is exact about
    what it removes and can be read by the next person who wonders why a date
    went missing.
    """
    return bool(_DATE_ONLY_RE.fullmatch((text or "").strip()))


def _spoken_form(text: str) -> str:
    """A transcript with a spoken "dot" written as one, lower-cased.

    Only that. An earlier version also closed up every "x. y" into "x.y", to
    catch a transcript that split a domain -- but a sentence ending in a
    domain is far commoner than a split one, and gluing turned "at
    hotmail.com. So" into "hotmail.com.so", which made the real domain look
    like the prefix of a longer one and failed every genuine address in the
    sample. Transcripts in hand render domains closed up already.

    The cost is a transcript that does split a domain across a space: its
    address is not confirmed and is dropped. That is the safe direction.
    """
    return re.sub(r"\s+dot\s+", ".", (text or "").lower())


def _tidy_identity(result: CallAnalysis, call: dict | None = None) -> None:
    """Trim, cap and de-duplicate the extracted identifiers, in place.

    De-duplication ignores case but keeps the first spelling seen: a caller who
    says a child's name three times should produce one entry, and which of the
    three the transcript capitalised is not a distinction worth keeping.

    `case_ref` is deliberately NOT touched here. It stays governed by
    `_find_case_ref` above, because it is the one field the CRM looks up
    literally -- an unrecognised value there fails at the CRM's door -- whereas
    `mentioned_references` is read by a person and can hold anything.

    `call` is the record the analysis was run over, needed by the callback-number
    guard below. It is optional so that the trimming and de-duplication can be
    exercised on their own; without it a callback number cannot be checked
    against anything and is therefore dropped, which is the same answer the
    guard gives to any number it cannot confirm was spoken.
    """
    for field in ("caller_name_stated", "date_of_birth", "contact_number_stated"):
        value = (getattr(result, field, "") or "").strip()
        setattr(result, field, value[:_IDENTITY_MAX_LEN])

    # ── the callback-number guard ────────────────────────────────────────────
    #
    # The prompt opens with "Caller: {caller} ({phone})" as context, and a model
    # reading it fills `contact_number_stated` from that line instead of from
    # anything said in the call.
    #
    # Measured against 64 real calls, NOT ONE produced a genuine spoken number.
    # 56 came back character-for-character identical to the number dialled from.
    # Every one of the remaining 8 was that same number re-rendered -- national
    # format for international ("+44 7736..." as "07736...") -- and three of
    # those had digits corrupted in the re-rendering: a duplicated digit, and in
    # one case 992 written back as 192.
    #
    # That last group is why this is a guard and not a tidy-up. A field labelled
    # "callback number", sitting beside the number the phone system reported,
    # holding a near-copy of it with one digit wrong, is a number a coordinator
    # might ring. An empty field costs nothing; a plausible wrong one is a call
    # to a stranger about a family's case.
    #
    # Three tests. The last two are on digits, because the two values reach us
    # formatted differently; all three are decided here rather than asked of the
    # prompt -- the prompt already says "only a number spoken aloud" and these
    # came back anyway:
    #
    #   0. it is not shaped like a phone number at all; or
    #   1. it is the line they rang on, in any format; or
    #   2. its digits appear nowhere in the transcript.
    #
    # (0) was added after a real call put "TAYO,45@hotmail.com" in this field.
    # The model had the caller's email address and, before `caller_email_stated`
    # existed, no honest place to put it, so it used the nearest-looking box.
    # Tests (1) and (2) both passed it: its digits are "45", and "45" was indeed
    # said aloud. Worse, a value with NO digits -- a bare name -- left `stated`
    # empty and skipped the guard entirely.
    #
    # So the shape is decided before anything else, on two plain facts: an "@"
    # means somebody has put an address here, and a phone number has at least
    # as many digits as a subscriber line. The same nine the same-line test
    # below compares on, named once so the two cannot drift apart.
    #
    # (2) is the decisive one of the remaining pair, and it is deliberately
    # strict: a number genuinely spoken is in the words. The cost is a caller
    # who says it digit by digit in a transcript that spells them out ("oh
    # seven seven double oh") -- that is dropped too. A false blank is
    # recoverable, because the recording and the transcript are both still
    # there for a coordinator to read.
    raw = getattr(result, "contact_number_stated", "") or ""
    stated = _digits(raw)
    if "@" in raw or len(stated) < _PHONE_MIN_DIGITS:
        result.contact_number_stated = ""
    else:
        dialled = _digits((call or {}).get("phone", ""))
        same_line = bool(dialled) and (
            stated == dialled
            # A UK number written "+447736566681" and "07736566681" differs in
            # its prefix only; the last nine digits are the subscriber's line.
            # `stated` is already known to be long enough by the shape test.
            or (
                len(dialled) >= _PHONE_MIN_DIGITS
                and stated[-_PHONE_MIN_DIGITS:] == dialled[-_PHONE_MIN_DIGITS:]
            )
        )
        spoken = stated in _digits(call.get("transcript", "") if call else "")
        if same_line or not spoken:
            result.contact_number_stated = ""

    # ── the email guard ─────────────────────────────────────────────────────
    #
    # Same reasoning as the number above, and the same answer: keep it only if
    # the call bears it out, because a plausible wrong address is worse than
    # none. An address is not copied from context the way the dialled number
    # was, but it has a harder problem -- nobody says an address as one word.
    # They spell it ("T-A-Y-O, the number's 45, at hotmail dot com"), so the
    # model has to assemble it, and assembling is where it can invent.
    #
    # Three tests, all of which must pass:
    #
    #   1. it is shaped like an address;
    #   2. the DOMAIN appears in what was said. A domain is the part a caller
    #      says as a word rather than spells, so it is the part a transcript
    #      actually contains -- and an invented "@gmail.co.uk" for a call that
    #      said gmail.com is caught here. The local part cannot be checked the
    #      same way: it is spelled letter by letter and so is not in the text
    #      in assembled form, which is the known limit of this guard and the
    #      reason the field is advisory and shown for a person to confirm;
    #   3. it is not a generic organisational mailbox. Staff read the centre's
    #      own address out ("email us at info@...") and a model hearing one
    #      address on the call may offer it as the caller's.
    #
    # Checked against a normalised transcript so "hotmail dot com" and
    # "hotmail. com" both count as containing "hotmail.com".
    email = (getattr(result, "caller_email_stated", "") or "").strip().lower()
    result.caller_email_stated = ""
    if email and len(email) <= _IDENTITY_MAX_LEN and _EMAIL_RE.fullmatch(email):
        local, _, domain = email.partition("@")
        said = _spoken_form(call.get("transcript", "") if call else "")
        # Two tests, not a plain substring one. "hotmail.co" sits inside
        # "hotmail.co.uk", so a domain the model truncated would otherwise be
        # confirmed by the very text that contradicts it.
        #
        #   present:   it appears, and does not run straight on into more
        #              domain characters ("gmail.community");
        #   not short: the transcript does not continue it with another label
        #              (".uk"), which would mean the real domain is longer.
        #
        # A sentence ending at the domain -- "at hotmail.com. So" -- passes
        # both, because the full stop is followed by a space.
        quoted = re.escape(domain)
        confirmed = bool(
            domain
            and re.search(quoted + r"(?![a-z0-9\-])", said)
            and not re.search(quoted + r"\.[a-z]{2,}", said)
        )
        if confirmed and local not in _ORG_MAILBOXES:
            result.caller_email_stated = email

    for field in ("mentioned_names", "mentioned_references"):
        seen: set[str] = set()
        out: list[str] = []
        for item in getattr(result, field, None) or []:
            text = str(item).strip()[:_IDENTITY_MAX_LEN]
            key = text.casefold()
            if not text or key in seen:
                continue
            if field == "mentioned_references" and _is_only_a_date(text):
                continue
            seen.add(key)
            out.append(text)
            if len(out) >= _IDENTITY_MAX_ITEMS:
                break
        setattr(result, field, out)


def _tidy_writer_identity(result: "MailAnalysis", email: dict | None = None) -> None:
    """Trim, cap and de-duplicate an email's extracted identifiers, in place.

    The email counterpart of `_tidy_identity`, and much shorter than it for a
    reason worth stating: almost everything that function guards against is an
    artefact of *transcription*. A misheard digit, a number echoed back from the
    prompt's "Caller:" header, an address spelled out letter by letter -- none of
    those exist here. An email body is written text that the sender chose, so the
    value in the field is the value they typed, and there is nothing to confirm
    it against.

    What does carry over is the mailbox check. `caller_email_stated` means "write
    to me here instead", so two values are wrong in it whatever the model
    thought: the address the message already came FROM (which is sent
    authoritatively as `participant_address` and is not a second contact
    method), and an organisation's shared mailbox -- including Project West's
    own, which appears in quoted footers on most replies.

    `case_ref` is deliberately NOT touched here, exactly as in `_tidy_identity`:
    it stays governed by `_find_case_ref`, because it is the one field the CRM
    looks up literally, whereas `mentioned_references` is read by a person and
    can hold anything.
    """
    for field in ("caller_name_stated", "date_of_birth", "contact_number_stated"):
        value = (getattr(result, field, "") or "").strip()
        setattr(result, field, value[:_IDENTITY_MAX_LEN])

    # ── the contact-address guard ────────────────────────────────────────────
    stated = (getattr(result, "caller_email_stated", "") or "").strip().lower()
    if stated:
        from_email = str((email or {}).get("fromEmail") or "").strip().lower()
        match = _EMAIL_RE.fullmatch(stated)
        if not match or stated == from_email:
            # Not an address at all, or the one we already have. Either way it
            # is not a second way to reach anybody.
            result.caller_email_stated = ""
        else:
            local = stated.split("@", 1)[0]
            # A shared mailbox is a destination, not a person. Matched on the
            # local part alone so it holds for any organisation's domain,
            # Project West's included -- a quoted footer puts `info@` in front
            # of the model on most replies.
            result.caller_email_stated = "" if local in _ORG_MAILBOXES else stated

    for field in ("mentioned_names", "mentioned_references"):
        seen: set[str] = set()
        out: list[str] = []
        for item in getattr(result, field, None) or []:
            text = str(item).strip()[:_IDENTITY_MAX_LEN]
            key = text.casefold()
            if not text or key in seen:
                continue
            if field == "mentioned_references" and _is_only_a_date(text):
                continue
            seen.add(key)
            out.append(text)
            if len(out) >= _IDENTITY_MAX_ITEMS:
                break
        setattr(result, field, out)


# ── the reschedule date ─────────────────────────────────────────
#
# Kept apart from `_tidy_identity`, which answers who was ringing. When they
# want to come in is a different question and this is its own guard.


def _call_day(call: dict | None) -> date | None:
    """The day the call happened, from the record and never from the words.

    `call_date` is the phone system's own date for the call, carried through
    the pipeline as "YYYY-MM-DD" text. Anything that is not that shape gives
    None, and a None here means the guard below has nothing to check against.
    """
    raw = str((call or {}).get("call_date") or "")[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _email_day(email: dict | None) -> date | None:
    """The day the email arrived, from the record and never from the words.

    The mail agent sends `receivedAt` as a full ISO instant (`graph_client`,
    `mail_client`), so this goes through `_as_day` rather than parsing a bare
    date like `_call_day` does. None when the key is absent or unparseable,
    which means a commitment's due date has nothing to be checked against and
    is dropped -- the same answer the reschedule guard gives.
    """
    return _as_day(str((email or {}).get("receivedAt") or ""))


def _written_day(day: date) -> str:
    """"Wednesday 2 December 2026" -- for the prompt, not for storage.

    Built from the parts rather than one strftime because the directive for a
    day without a leading zero differs between platforms (%-d, %#d), and a
    prompt that reads "Wednesday 02 December" on one machine and "Wednesday 2
    December" on another is a difference nobody chose.
    """
    return f"{day.strftime('%A')} {day.day} {day.strftime('%B %Y')}"


def _as_day(value: str) -> date | None:
    """The date part of an ISO 8601 instant, or None if it is not one.

    Accepts the shapes the model actually returns: a bare date, a date and
    time, and a trailing "Z" for UTC, which `fromisoformat` rejects before
    3.11 and which costs nothing to normalise here.
    """
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _tidy_schedule(result: CallAnalysis, call: dict | None = None) -> None:
    """Drop a requested session time the call does not support, in place.

    The same shape of guard as the callback number and the email address above,
    and for the same reason: what the model returns here is acted on, so a
    plausible wrong value costs more than a blank.

    Measured over every reschedule the CRM holds, this field has never once
    been right. All six landed in 2023 -- one of them on a Tuesday, for a
    caller who had asked for "this Sunday" -- because the prompt never told the
    model what day the call was, so "this Sunday" was counted from whenever its
    training data takes now to be. The prompt now carries the date; this is the
    half that does not depend on the model having used it.

    Two tests, and both have to pass:

      1. it parses as a date at all. The CRM wants ISO 8601 and validates it on
         approval, so prose here fails at the CRM's door anyway -- better to
         drop it while a coordinator can still see the field is empty and go to
         the recording.
      2. it is not before the day of the call. A reschedule moves a session
         forward; a date behind the call is not a near miss but an impossibility,
         and the one shape of error that can be caught without knowing what was
         said. Same day is allowed, because "can we make it this afternoon" is
         an ordinary thing to ask.

    What this cannot catch is a wrong date in the right direction -- "next
    Tuesday" read as the Tuesday after. That is left to the coordinator, with
    the whole recording in front of them, which is what the review queue is for.

    A call with no usable date of its own fails (2) for want of anything to
    compare against, so the value is dropped. That is the same answer the other
    two guards give to anything they cannot check.
    """
    stated = (getattr(result, "preferred_start_at", "") or "").strip()
    if not stated:
        return
    asked = _as_day(stated)
    day = _call_day(call)
    if asked is None or day is None or asked < day:
        result.preferred_start_at = ""


# ── commitments ─────────────────────────────────────────────────
#
# What either side said they would do. Its own guard for the same reason the
# reschedule date has one: the value is meant to be acted on later, by something
# that will not have the transcript in front of it.


#: At most this many commitments from one message. A call that genuinely
#: contains more than ten promises is a call a coordinator needs to read, not a
#: list to tick through, and a model looping on a long transcript is the likelier
#: cause of a list this long.
_COMMITMENT_MAX_ITEMS = 10

#: Length caps. `what` and `quote` are prose and need room -- a quote has to be
#: long enough to contain the promise -- but neither is a paragraph.
_COMMITMENT_MAX_WHAT = 200
_COMMITMENT_MAX_QUOTE = 400


#: Weekday names, in `date.weekday()`'s numbering.
_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}

#: A weekday used as a deadline, in the quote the promise was taken from.
#:
#: Only `by` and `before`, and deliberately not `on`. The difference is not
#: pedantry: this centre runs weekly Family Time sessions on fixed weekdays, so
#: "the Friday session" and "the contact on Friday" name *the session* and not
#: a deadline, and they are among the commonest phrases in this material. "By
#: Friday" is a deadline in almost every sentence it appears in; "on Friday" is
#: a deadline in some and a session in others, and only a reader of the whole
#: context can tell which. So the ambiguous preposition is left to the model,
#: which has that context, and the unambiguous one is settled here, which does
#: not need it.
#:
#: `next` and `following` are absent for the same reason, and it is the one the
#: guard below already recorded: "next Friday" is ambiguous in English before it
#: is ambiguous to a model -- on a Wednesday it means this coming Friday to some
#: speakers and the Friday after to others. A pattern cannot settle what the
#: language does not, so those phrasings fall through to the model's answer and
#: the date check that follows it.
_DEADLINE_WEEKDAY_RE = re.compile(
    r"\b(?:by|before)\s+(?:the\s+)?(?:end\s+of\s+)?(?:this\s+)?"
    r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)


def _deadline_weekday(quote: str, day: date) -> date | None:
    """The date a weekday deadline in `quote` names, counting from `day`.

    The same move `_find_case_ref` makes, and for the same reason the comment at
    the top of this file gives for re-deriving `case_ref` by regex: where a
    pattern can settle something exactly, trusting a model to settle it is a
    choice to be wrong occasionally for no gain. "By Friday" said on a Wednesday
    is arithmetic, not judgement.

    It is arithmetic the model was measurably getting wrong. Asked six times for
    "I will confirm by Friday" on Wednesday 2 December 2026, it answered
    2026-12-04 five times and 2026-12-02 -- the day of the message itself --
    once; asked for "by Thursday" it returned nothing at all. Neither error is
    catchable downstream, because a deadline of "today" and a missing deadline
    are both things a real promise can have.

    None, meaning "leave it to the model", in three cases, each because the
    words do not settle it rather than because this is unfinished:

      * **No `by`/`before` weekday in the quote.** Including the case where a
        weekday is there under some other preposition; see the pattern above.

      * **More than one weekday named.** "Confirm by Thursday and send the
        notes by Monday" is one quote behind two promises with two deadlines,
        and nothing here can tell which of them this entry is. The model has the
        `what` to go on and this does not.

      * **The deadline falls on the day the message was sent.** "By Friday"
        said on a Friday is either today or the Friday a week away, and English
        does not say which. Resolving it would be this function inventing a rule
        nobody agreed to, on the one day of the week where it is most likely to
        be wrong.

    What comes back is always strictly after `day`, so it satisfies rule 3 of
    `_tidy_commitments` by construction rather than by being checked.
    """
    names = {m.group(1).lower() for m in _DEADLINE_WEEKDAY_RE.finditer(quote or "")}
    if len(names) != 1:
        return None
    ahead = (_WEEKDAYS[names.pop()] - day.weekday()) % 7
    return day + timedelta(days=ahead) if ahead else None


def _normalised(text: str) -> str:
    """Whitespace collapsed and case folded, for comparing a quote to its source.

    Not a general text cleaner: it exists so that a quote broken across a line
    in an email body, or re-spaced by a transcriber, still matches the words it
    was taken from. Punctuation is deliberately left alone -- a model that
    changed the punctuation changed the words, and that is a difference worth
    failing on.
    """
    return " ".join((text or "").split()).casefold()


def _tidy_commitments(
    result: "CallAnalysis | MailAnalysis",
    source_text: str,
    day: date | None = None,
) -> None:
    """Drop commitments the message does not support, in place.

    Four rules, in this order, and the first is the one that matters:

      1. **The quote has to be in the source.** A commitment is an assertion
         that a person said something. The model is asked for the words
         verbatim, and anything whose words are not there is discarded rather
         than kept with a note -- an unevidenced commitment is exactly the thing
         a coordinator would have to go back to the recording to check, which is
         the work this is supposed to save. Whitespace and case are forgiven
         (see `_normalised`); punctuation is not.

      2. **Something has to be promised.** An entry with no `what` describes
         nothing, whatever else it carries.

      3. **A due date must parse, and must not precede the message.** Same test
         as `_tidy_schedule`, and the same reasoning: a date behind the day the
         thing was said is not a near miss, it is an impossibility, and it is
         the one error catchable without knowing what was meant.

         The difference from `_tidy_schedule` is deliberate: a bad date here
         blanks *the date*, not the commitment. A reschedule with no time is
         useless, but "they will send the notes" with no date is still a
         commitment worth tracking -- it simply has no deadline to monitor
         against, which a coordinator can see and supply.

      4. **The list is capped and the text trimmed.** As with the identifiers
         above.

    `day` is the day the message happened, from the record and never from the
    words. None means rule 3 has nothing to compare against, so a stated date is
    dropped -- the same answer every other guard in this file gives to something
    it cannot check.

    Duplicates are not collapsed. Two commitments can legitimately share a quote
    -- "I'll send the notes and confirm the time" is one sentence and two
    promises with two owners -- so de-duplicating on the quote would lose one of
    them. The pair that matters, `what` plus `quote`, is compared instead.

    Before rule 3, `_deadline_weekday` settles a "by Friday" in the quote by
    arithmetic and overrides whatever date the model gave. That closes a hole
    rule 3 could not: a deadline resolved to the wrong day *in the right
    direction* passes the only test rule 3 performs. Asked six times for "I will
    confirm by Friday" on Wednesday 2 December 2026, the model answered
    2026-12-04 five times and 2026-12-02 -- the day of the message itself --
    once, and a due date of "today" is indistinguishable from a real "I'll do it
    today", so no guard here could have rejected it.

    **What remains, measured rather than supposed.** The resolver covers `by`
    and `before` and leaves `on` to the model, because in this material a
    weekday under `on` is as often a session as a deadline; it leaves "next
    Friday" alone because English does not settle it; and it cannot touch "the
    end of the week", "tomorrow" or "in a fortnight", which are the model's to
    read. For all of those, rule 3's one test is still the only one there is.

    This is the same residue `_tidy_schedule` records above and leaves to the
    coordinator, and the same answer applies: the quote is carried beside the
    date for exactly this reason. A reader who doubts "due 2 December" can see
    "by Friday" next to it and correct it without opening the recording.
    """
    haystack = _normalised(source_text)
    kept: list[Commitment] = []
    seen: set[tuple[str, str]] = set()

    for item in getattr(result, "commitments", None) or []:
        what = str(getattr(item, "what", "") or "").strip()[:_COMMITMENT_MAX_WHAT]
        quote = str(getattr(item, "quote", "") or "").strip()[:_COMMITMENT_MAX_QUOTE]
        if not what or not quote:
            continue
        if not haystack or _normalised(quote) not in haystack:
            continue

        key = (what.casefold(), _normalised(quote))
        if key in seen:
            continue
        seen.add(key)

        due = str(getattr(item, "due", "") or "").strip()
        # A weekday the quote names as a deadline outranks the model's date,
        # rather than being used only to fill a blank one. The measured error
        # was a date that was present and wrong, so a resolver that deferred to
        # whatever arrived would not have caught the case it exists for.
        resolved = _deadline_weekday(quote, day) if day else None
        if resolved is not None:
            due = resolved.isoformat()
        elif due:
            asked = _as_day(due)
            due = asked.isoformat() if (asked and day and asked >= day) else ""

        kept.append(
            Commitment(
                what=what,
                owner=getattr(item, "owner", "UNCLEAR") or "UNCLEAR",
                owner_name=str(getattr(item, "owner_name", "") or "").strip()[
                    :_IDENTITY_MAX_LEN
                ],
                due=due,
                quote=quote,
            )
        )
        if len(kept) >= _COMMITMENT_MAX_ITEMS:
            break

    result.commitments = kept


def _direction_line(call: dict | None) -> str:
    """Which way the call went, as a line for the call prompt.

    The voice agent sends `direction` as the phone system recorded it:
    "inbound", "outbound", or empty when not known (an upload where nobody
    chose, an S3 call, a call stored before direction was kept). Spelled out
    in words rather than passed as a bare code, because who rang whom is the
    thing the summary got wrong: every call used to be described as the other
    party ringing Project West, outgoing ones included.

    Unknown is said as unknown rather than left out, so the model is not left
    to fall back on assuming the call was incoming.
    """
    value = str((call or {}).get("direction") or "").strip().lower()
    if value == "outbound":
        return "Direction: Outgoing — Project West rang the other party; they did not ring Project West.\n"
    if value == "inbound":
        return "Direction: Incoming — the other party rang Project West.\n"
    return "Direction: not known — tell from the transcript who rang whom.\n"


def _analyze_call_llm(call: dict) -> CallAnalysis:
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(model=settings.openai_model, api_key=settings.openai_api_key)
    analyzer = llm.with_structured_output(CallAnalysis)
    system = (
        "You triage recorded phone calls, incoming and outgoing, for Project West, a UK family-services "
        "organisation (supervised family time, referrals, safeguarding). Give a "
        "summary, a priority (High/Medium/Low), a safeguarding/escalation risk "
        "(High/Medium/Low), the caller sentiment (Positive/Neutral/Negative), whether a "
        "follow-up is needed, and — if so — a short suggested reply that is formal, professional and empathetic, addressed "
        "to the caller by first name. Set confidence 0-1.\n\n"
        "The `summary` is read by a coordinator who will not listen to the "
        "recording, so it has to carry the call rather than label it. Cover, "
        "in whatever order reads naturally:\n"
        "- who called whom, and who the call is about;\n"
        "- what they asked for or raised;\n"
        "- what they were told, including anything they were asked to do;\n"
        "- anything agreed, and who is to act on it;\n"
        "- anything left unresolved or awaiting someone else.\n"
        "Which way the call went is given above the transcript, from the phone "
        "system, and is a fact, not something to work out. On an outgoing call "
        "Project West rang the other party, so say so — for example \"Project "
        "West called Jane about...\" — and never write that the other party "
        "contacted, rang or called Project West. On an incoming call the other "
        "party rang Project West. Where the direction is not known, tell who "
        "rang whom from what was said, and do not assume the call was "
        "incoming.\n"
        "Usually 2-5 sentences. Let a genuinely simple call be short — padding "
        "a one-minute call to five sentences buries the point as surely as "
        "compressing a ten-minute one. Write continuous prose, not headings or "
        "bullet points. Include only what was actually said: do not infer an "
        "outcome that was never reached, and do not repeat the transcript "
        "verbatim.\n\n"
        "Write every piece of free text you produce — the summary and any "
        "suggested reply — in British English spelling and usage (organise, "
        "recognise, behaviour, apologise, programme, enquiry; DD/MM/YYYY dates) and "
        "in a formal, professional tone. This applies to your own prose only: never "
        "re-spell or translate the controlled values below (category, flags, intent, "
        "referrer_type, service_requested, safeguarding_flags) — return those "
        "exactly as listed.\n\n"
        "Choose exactly one `category` from this controlled list, using the code. It is "
        "the same controlled vocabulary PW uses for email, so a call about a referral or "
        "a safeguarding concern classifies identically to an email about one:\n"
        f"{taxonomy.prompt_category_list()}\n"
        "Use `unclassified` when no category safely applies or two compete — that is a "
        "correct answer, not a failure, and routes the call to staff for review.\n\n"
        "Independently set `flags` to every cross-cutting flag that applies (an empty "
        "list is fine). These do not replace the category:\n"
        f"{taxonomy.prompt_flag_list()}\n"
        "Set `safeguarding_indicator` whenever the call suggests a possible risk to a "
        "child or vulnerable adult, even when another category is the primary one, and "
        "even if you are unsure — a false positive there is reviewed by a person, "
        "whereas a miss is not.\n\n"
        "Also classify `intent`, used to route this call to the CRM:\n"
        f"- REFERRAL: caller is asking to refer a family/child for a new service (not an "
        f"existing case). Fill referrer_name, referrer_type (one of: {_REFERRER_TYPES}), "
        f"service_requested (one of: {_SERVICE_TYPES}), help_needed, children, "
        "child_lives_with, requesting_adult_name, relationship_to_child from what is "
        "explicitly said — leave any you can't find blank.\n"
        "- CASE_COMMUNICATION: an update, question, or general contact about an existing "
        "case (a case reference like PW-2026-0001 may be mentioned).\n"
        "- RESCHEDULE: asking to move a session/appointment to a different time. Also set "
        "preferred_start_at (ISO 8601) if a new time is proposed. Work out any relative "
        "day — \"this Sunday\", \"next Tuesday\", \"tomorrow\" — from the call date "
        "given above and from nothing else; you do not otherwise know what today is. A "
        "reschedule moves a session forward, so the answer is on or after that date. "
        "Leave it blank rather than guess.\n"
        "- CANCEL: asking to cancel a session/appointment.\n"
        "- NONE: none of the above.\n"
        "Never invent a case reference, meeting reference, or name that isn't literally "
        "said — leave the field blank instead.\n\n"
        "Separately, and for EVERY call whatever its intent — including NONE — pull out "
        "whatever identifies who is ringing, so an existing case can be found for them. "
        "A family ringing about a case they already have rarely quotes its number, so "
        "these are often the only way to recognise them:\n"
        "- caller_name_stated: the caller's own name as they say it.\n"
        "- date_of_birth: any date of birth given, for a child or an adult, as spoken.\n"
        "- contact_number_stated: a number they SAY ALOUD to be called back on. "
        "Only a number spoken in the transcript counts. The caller's line is "
        "already known and is shown above for context only — never copy it into "
        "this field. If no number is spoken, leave it blank.\n"
        "- caller_email_stated: an email address given on the call, written out "
        "normally. Callers spell these rather than say them, so join up what was "
        "spelled and drop the aids: 'T-A-Y-O, the number's 45, at hotmail dot "
        "com' is tayo45@hotmail.com, and 'H for Harry' contributes h. Use only "
        "the domain actually said. Never complete a half-given address, never "
        "guess the spelling of a part that was not spelled, and never use an "
        "address belonging to Project West itself — the staff member reading "
        "theirs out is not the caller's address. Blank if none is given.\n"
        "- mentioned_names: every other person named — children, family, social "
        "workers, solicitors.\n"
        "- mentioned_references: any reference, code or number quoted that might "
        "identify a case or family, copied exactly as said. Include court and local "
        "authority references, not just Project West ones.\n"
        "Copy these verbatim from the transcript. Do not guess, correct, reformat or "
        "complete them, and never carry a name over from the caller-ID line above — "
        "leave the field blank or the list empty if it was not said. A coordinator "
        "checks these against the case record, so a blank is harmless and an invention "
        "sends a call to the wrong family."
        + _COMMITMENT_PROMPT
        + reply_facts.prompt_block()
    )
    # The day of the call, written out in full. Without it a model asked for a
    # date has no anchor to count from, and "this Sunday" comes back as a day in
    # whenever its training data takes now to be: measured over every reschedule
    # in the CRM, all six landed in 2023, one of them on a Tuesday.
    #
    # The weekday is spelled out as well as the date, because the relative days
    # callers actually use are weekdays. Working out that 2026-12-02 is a
    # Wednesday is a second thing to get wrong and it costs nothing to say.
    #
    # Left out entirely when the record carries no usable date, rather than
    # guessed at. `_tidy_schedule` then drops whatever comes back, because a
    # date that cannot be checked against the call is not one to act on.
    day = _call_day(call)
    when = f"Call made on: {_written_day(day)}\n" if day else ""
    human = (
        f"Caller: {call.get('caller')} ({call.get('phone')})\n"
        f"{_direction_line(call)}"
        f"{when}"
        f"Handled by: {call.get('agent')}\nDuration: {call.get('duration')}\n\n"
        f"Transcript excerpt:\n{call.get('transcript')}"
    )
    return analyzer.invoke([SystemMessage(content=system), HumanMessage(content=human)])


def _analyze_call_stub(call: dict) -> CallAnalysis:
    transcript = call.get("transcript") or ""
    text = transcript.lower()
    caller = (call.get("caller") or "there").strip()
    first = caller.split()[0] if caller and caller != "Unknown Caller" else "there"

    case_ref = _find_case_ref(transcript)
    category, flags = taxonomy.classify_stub(transcript, case_ref=case_ref)

    resolved = any(w in text for w in ("thank", "brilliant", "perfect", "got it", "sorted", "worked", "understand", "helpful"))
    negative = category in ("complaint", "safeguarding_concern") or any(
        w in text for w in ("angry", "upset", "wasted", "unacceptable", "distressed")
    )
    sentiment = "Negative" if negative and not resolved else ("Positive" if resolved and not negative else "Neutral")

    # Risk here is safeguarding/escalation risk, not the template's churn risk —
    # PW is a family-services charity, not a subscription business.
    if taxonomy.is_safeguarding(category, flags):
        risk = "High"
    elif category in ("complaint", "court_or_legal"):
        risk = "High" if not resolved else "Medium"
    elif category in ("scheduling_change", "payment_or_finance") and not resolved:
        risk = "Medium"
    else:
        risk = "Low"

    priority = "High" if (risk == "High" or "urgent" in flags) else (
        "Medium" if (not resolved and category != "general_enquiry") else "Low"
    )
    needs_reply = (
        (not resolved)
        and category != "general_enquiry"
        and not taxonomy.blocks_draft(category, flags)
    )

    summary = f"Call classified as {taxonomy.CATEGORY_LABELS[category].lower()}."
    first_line = next((ln.strip() for ln in transcript.split("\n") if ln.strip()), "")
    if first_line:
        summary = f"{summary} Opened: {first_line[:120]}"

    suggested = ""
    if needs_reply:
        suggested = (
            f"Hi {first}, thank you for your call. I have noted everything we discussed and "
            "will make sure it is followed up promptly. If there is anything else you need "
            "in the meantime, please let us know."
        )
    intent = _classify_intent_stub(transcript, case_ref)
    referrer_fields: dict = {}
    if intent == "REFERRAL":
        referrer_fields = {
            "referrer_name": caller if caller and caller != "Unknown Caller" else "",
            "referrer_type": "SELF",
            "help_needed": (first_line or summary)[:300],
        }
    return CallAnalysis(
        summary=summary, category=category, flags=flags, priority=priority, risk=risk,
        sentiment=sentiment, needs_reply=needs_reply, suggested_reply=suggested, confidence=0.5,
        intent=intent, case_ref=case_ref, **referrer_fields,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Report notes — sorting a supervisor's own notes into the report's boxes
#
# The supervisor uploads or pastes their notes from a Family Time session; this
# sorts what they wrote under the session record's headings. The answer is a
# *suggestion*: the CRM shows it in the form's empty boxes and nothing is saved
# until the supervisor has read it and pressed Save. The CRM, not this service,
# owns the record (architecture row 13).
#
# The record may be put before the Family Court, so the prompt's rules are the
# point: nothing added that the notes do not say, observed kept apart from
# reported, no judgements, and a heading the notes do not cover left empty.
# ─────────────────────────────────────────────────────────────────────────────

#: The report's main boxes, in the order the form shows them. Must stay in
#: step with `OBSERVATION_FIELDS` in pw-crm-be's `report_agent_client.py` and
#: the report agent's `NotesFill` schema.
REPORT_MAIN_FIELDS = (
    "consultation_notes",
    "arrival_summary",
    "observations",
    "activities",
    "departure_summary",
    "concerns_raised",
    "actions_required",
    "recommendations",
)

#: The centre's "Record of Family Time session" template headings, in its
#: order. Named after the CRM's own report columns. Must stay in step with
#: `NOTES_TEMPLATE_FIELDS` in pw-crm-be's `report_agent_client.py` and the
#: report agent's `NotesFill` schema.
REPORT_TEMPLATE_FIELDS = (
    "timekeeping",
    "handover",
    "visual_check",
    "observation_of_initial_interaction",
    "stimulation",
    "emotional_warmth",
    "ensuring_safety",
    "guidance_and_boundaries",
    "basic_care",
    "food_provision",
    "parents_presentation_and_attitude",
    "challenges_resolution",
    "summary_any_changes_needed_or_recommended_observation",
)

#: Every box this fills.
REPORT_NOTE_FIELDS = REPORT_MAIN_FIELDS + REPORT_TEMPLATE_FIELDS

#: Not on a non-attendance report: the CRM hides these boxes there, because
#: the sitting they describe never happened.
_NOT_ON_NON_ATTENDANCE = ("activities", "departure_summary") + REPORT_TEMPLATE_FIELDS

#: A bound on each box, not validation: one confused answer cannot put a book
#: where a paragraph goes.
_REPORT_FIELD_MAX_LEN = 10_000


class ReportNotesFill(BaseModel):
    consultation_notes: str = Field(
        default="",
        description="Conversations before the session with the foster carer, social "
        "worker or family. Empty if the notes do not mention any.",
    )
    arrival_summary: str = Field(
        default="",
        description="Who arrived, when, and how the child and adults presented on "
        "arrival. Empty if not mentioned.",
    )
    observations: str = Field(
        default="",
        description="The main factual account of the session: what was seen and "
        "heard between the child and the adults.",
    )
    activities: str = Field(
        default="",
        description="What the child and adults did during the session. Empty if not "
        "mentioned.",
    )
    departure_summary: str = Field(
        default="",
        description="How the session ended and the goodbyes. Empty if not mentioned.",
    )
    concerns_raised: str = Field(
        default="",
        description="Any concern the notes record as raised during the session, "
        "stated as the notes state it. Empty if none is recorded.",
    )
    actions_required: str = Field(
        default="",
        description="Follow-up actions the notes record. Empty if none.",
    )
    recommendations: str = Field(
        default="",
        description="Recommendations the notes themselves make that are not about "
        "changing future sessions. Empty if none.",
    )
    # ── The centre's template headings. Each only for what fits it closely. ──
    timekeeping: str = Field(
        default="",
        description="Punctuality only: who was late or early, by how much, and any "
        "reason given. Empty if not mentioned.",
    )
    handover: str = Field(
        default="",
        description="How the child was handed over between the carer, staff and "
        "parent at the start and end. Empty if not mentioned.",
    )
    visual_check: str = Field(
        default="",
        description="A visual check of the child the notes record (marks, injuries, "
        "clothing, appearance). Empty if not mentioned.",
    )
    observation_of_initial_interaction: str = Field(
        default="",
        description="How the child and parent first greeted and responded to each "
        "other. Empty if not mentioned.",
    )
    stimulation: str = Field(
        default="",
        description="How the parent engaged the child in play, talk and learning. "
        "Empty if not mentioned.",
    )
    emotional_warmth: str = Field(
        default="",
        description="Affection, praise and comfort between parent and child. Empty "
        "if not mentioned.",
    )
    ensuring_safety: str = Field(
        default="",
        description="What the parent did to keep the child safe. Empty if not "
        "mentioned.",
    )
    guidance_and_boundaries: str = Field(
        default="",
        description="Rules, limits and reminders given during the session, by the "
        "parent to the child or by staff to the parent. Empty if not mentioned.",
    )
    basic_care: str = Field(
        default="",
        description="Toileting, nappies, washing, dressing and similar care. Empty if "
        "not mentioned.",
    )
    food_provision: str = Field(
        default="",
        description="Food and drink brought or given during the session. Empty if "
        "not mentioned.",
    )
    parents_presentation_and_attitude: str = Field(
        default="",
        description="How the parent presented and their attitude to the session and "
        "to staff, as the notes describe it. Empty if not mentioned.",
    )
    challenges_resolution: str = Field(
        default="",
        description="Practical difficulties during the session and how they were "
        "settled. Empty if none.",
    )
    summary_any_changes_needed_or_recommended_observation: str = Field(
        default="",
        description="Changes the notes say are needed or recommended for future "
        "sessions. Empty if none.",
    )


def _same_text(value: str) -> str:
    """A box's text reduced for comparison: case, spacing and end punctuation."""
    return re.sub(r"\s+", " ", value).strip().strip(".").strip().lower()


#: Where one sentence ends and the next begins: after . ! or ?, optionally
#: followed by a closing quote, then whitespace. Two fixed-width lookbehinds
#: because Python's `re` does not allow a variable-width one.
_SENTENCE_BREAK = re.compile(r'(?<=[.!?])\s+|(?<=[.!?]["\u201d\'])\s+')


def _sentences(value: str) -> list[str]:
    return [s for s in _SENTENCE_BREAK.split(value.strip()) if s.strip()]


def _drop_repeats(result: ReportNotesFill) -> None:
    """Remove any sentence that repeats one already used in another box.

    The prompt asks for each fact under one heading; this is the guard for the
    answer that ignores it. The template headings are checked first, so where a
    template heading and a main box carry the same sentence, the more specific
    template heading keeps it and the main box loses it. Nothing is lost: the
    sentence is still in the box that kept it.

    Only a sentence repeated word for word (ignoring case, spacing and the end
    full stop) is caught. A box with no repeated sentence keeps its text
    exactly as it was, line breaks and all; a box whose every sentence is a
    repeat is emptied.
    """
    seen: set[str] = set()
    for field in REPORT_TEMPLATE_FIELDS + REPORT_MAIN_FIELDS:
        value = getattr(result, field)
        sentences = _sentences(value)
        kept: list[str] = []
        for sentence in sentences:
            key = _same_text(sentence)
            if key and key in seen:
                continue
            kept.append(sentence)
            if key:
                seen.add(key)
        if len(kept) != len(sentences):
            setattr(result, field, " ".join(kept))


def fill_report_from_notes(payload: dict) -> ReportNotesFill:
    """Sort a supervisor's notes into the report's boxes.

    `payload` is `{"notes": str, "report_type": str | None}`. Returns every box,
    an empty string where the notes say nothing for it.

    Without a real key this returns every box empty rather than guessing with a
    heuristic: putting the notes under the wrong heading in a court record is
    worse than leaving the supervisor to place them.
    """
    notes = str((payload or {}).get("notes") or "").strip()
    if not notes or not _is_real_key():
        return ReportNotesFill()
    report_type = str((payload or {}).get("report_type") or "")
    result = _fill_report_llm(notes, report_type)
    for field in REPORT_NOTE_FIELDS:
        value = (getattr(result, field) or "").strip()
        setattr(result, field, value[:_REPORT_FIELD_MAX_LEN])
    if report_type.upper() == "NON_ATTENDANCE":
        # Enforced here as well as asked for in the prompt: these boxes are
        # hidden on a non-attendance report, so text in them would be saved
        # without anybody seeing it.
        for field in _NOT_ON_NON_ATTENDANCE:
            setattr(result, field, "")
    _drop_repeats(result)
    return result


#: A clock time as notes write it: 9.40, 10:05, 1.55pm.
_NOTE_TIME = re.compile(r"(?<![\d.:£$])([01]?\d|2[0-3])[.:]([0-5]\d)(?![\d]|[.:]\d)")
_NOTE_QUOTE = re.compile(r'["\u201c]([^"\u201c\u201d\n]{3,})["\u201d]')

#: Speech marked with single quotes; an apostrophe inside a word is not one.
_NOTE_SINGLE_QUOTE = re.compile(
    r"(?<!\w)['\u2018]((?:[^'\u2018\u2019\n]|(?<=\w)['\u2019](?=\w)){3,})['\u2019](?!\w)"
)


#: The report agent waits 90 seconds in all, so what went missing is asked for
#: only when there is time left, and that second, short answer is itself bounded.
_REPAIR_IF_WITHIN_SECONDS = 55.0
_REPAIR_TIMEOUT_SECONDS = 25.0


def _clock_times(text: str) -> dict[tuple[int, str], str]:
    """Each time in `text`, keyed so that 1.55pm and 13:55 are the same."""
    return {(int(m[1]) % 12, m[2]): m[0] for m in _NOTE_TIME.finditer(text)}


def _plain_words(text: str) -> str:
    return re.sub(r"\W+", " ", text).strip().lower()


def _quote_tail(quote: str) -> str:
    """A quote's last few words, which is what it is recognised by: a carer's
    name taken out of a quote must not make it look like a different one."""
    return " ".join(_plain_words(quote).split()[-3:])


def _unquote_reported_speech(notes: str, result: ReportNotesFill) -> None:
    """Take the quotation marks off anything the notes did not quote.

    The words stay. Presenting reported speech as somebody's exact words is
    inventing a quotation (the client's prompt 10), and the model sometimes
    does so however it is told.
    """
    quoted = " | ".join(
        _plain_words(quote)
        for pattern in (_NOTE_QUOTE, _NOTE_SINGLE_QUOTE)
        for quote in pattern.findall(notes)
    )

    def keep_or_unquote(match: re.Match[str]) -> str:
        if match[0].startswith("["):  # "[Unclear, please check: ...]"
            return match[0]
        return match[0] if _quote_tail(match[1]) in quoted else match[1]

    marks = re.compile(r"\[Unclear[^\]]*\]|" + _NOTE_QUOTE.pattern)
    for field in REPORT_NOTE_FIELDS:
        setattr(result, field, marks.sub(keep_or_unquote, getattr(result, field)))


def _lost_from_notes(notes: str, text: str) -> list[str]:
    """The times and quotes in the notes that are nowhere in `text`.

    Not proof that the rest is right: only what code can compare exactly.
    """
    kept = _clock_times(text)
    lost = [said for key, said in _clock_times(notes).items() if key not in kept]
    words = _plain_words(text)
    for quote in _NOTE_QUOTE.findall(notes):
        tail = _quote_tail(quote)
        if tail and tail not in words:
            lost.append(f'"{quote}"')
    return lost


def _add_what_was_lost(
    notes: str, answer: ReportNotesFill, extra: ReportNotesFill, lost: list[str]
) -> list[str]:
    """Add to `answer` the sentences of `extra` that bring back something lost.

    Only those: a model asked for the missing parts tends to repeat others.
    Returns what is still lost.
    """
    wanted = set(lost)
    for field in REPORT_NOTE_FIELDS:
        for sentence in _sentences(getattr(extra, field)):
            found = wanted - set(_lost_from_notes(notes, sentence))
            if found:
                wanted -= found
                before = getattr(answer, field).strip()
                setattr(answer, field, f"{before} {sentence}".strip())
    return [item for item in lost if item in wanted]


def _say_what_is_lost(answer: ReportNotesFill, lost: list[str]) -> None:
    """Tell the supervisor, in the draft itself, what could not be placed.

    Nothing is saved until they have read the boxes, so this is seen and
    removed by them. A quote is not repeated here: it may name a carer.
    """
    times = [item for item in lost if not item.startswith('"')]
    missing = ["the time " + item for item in times]
    if len(times) < len(lost):
        missing.append("something that was said")
    note = f"[Please check: {' and '.join(missing)} in your notes may be missing here.]"
    answer.observations = f"{answer.observations.strip()} {note}".strip()


def _fill_report_llm(notes: str, report_type: str) -> ReportNotesFill:
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_openai import ChatOpenAI

    # No temperature pinned — some reasoning models (gpt-5.x, o-series) reject non-default values.
    def filler(**limits):
        # Reports have their own model setting; mail and voice keep `openai_model`.
        llm = ChatOpenAI(
            model=settings.report_openai_model or settings.openai_model,
            api_key=settings.openai_api_key,
            **limits,
        )
        # Named rather than left to the library's default: gpt-6-luna does not
        # accept function calling here while it is reasoning.
        return llm.with_structured_output(ReportNotesFill, method="json_schema")

    non_attendance = report_type.upper() == "NON_ATTENDANCE"
    system = (
        "You help a supervisor at Project West, a UK child contact centre, write up "
        "their own record of a supervised Family Time session. You are given the "
        "supervisor's own notes. Sort what the notes say under the record's headings "
        "and write it as clear, factual, professional prose in British English "
        "(DD/MM/YYYY dates).\n\n"
        "How to write it:\n"
        "- The supervisor is the author. Write their own actions and observations "
        "in the first person ('I asked Mum to put the phone away'), never as 'the "
        "supervisor' or 'staff', and do not start every sentence with 'I "
        "observed'. Never mention 'the notes'.\n"
        "- Turn shorthand into full sentences without adding to the facts: 'FC' "
        "is the foster carer, 'w' is with. Keep initials and names of the "
        "children and family as the notes give them; never guess a full name.\n"
        "- Where the notes are already full sentences, keep the supervisor's own "
        "wording.\n\n"
        "This record may be put before the Family Court, so these rules are strict:\n"
        "- Use only what the notes say. Never add a fact, name, time, place, quote or "
        "detail that is not in the notes, and never guess at one.\n"
        "- Keep what the supervisor saw or heard apart from what somebody told them, "
        "and say who told them (for example: 'The foster carer reported that...').\n"
        "- Do not judge, diagnose, assess risk or give an opinion the notes do not "
        "give. Leave out words such as 'clearly', 'obviously' or 'manipulative' "
        "unless they are quoted as someone's words.\n"
        "- Keep any direct quotes exactly as written.\n"
        "- Use quotation marks only for words the notes themselves put in "
        "quotation marks. Speech the notes report without them stays reported: "
        "'dad told her we share toys' becomes 'Dad told her that they share "
        "toys', never a quote.\n"
        "- Keep every time in the notes, with what happened at it. Keep "
        "approximate times approximate ('11ish' is 'at about 11:00'). Write a "
        "date only as fully as the notes do: if they give no year, give no "
        "year.\n"
        "- Where the notes are unsure or cannot be understood (a question mark, "
        "'not sure', unreadable shorthand), do not state it as fact and do not "
        "leave it out. Put the exact words in square brackets under the heading "
        "they belong to, like this: [Unclear, please check: \"K tired??\"]\n"
        "- Never name a foster carer, special guardian or adoptive parent, or "
        "give their initials, address or contact details, even if the notes do "
        "and even inside a quote. Write 'the foster carer', 'the special "
        "guardian' or 'the adoptive parent' instead. Inside a quote, change only "
        "the name and keep the rest of the quote: \"Sue took me swimming\" "
        "becomes \"[the foster carer] took me swimming\". Never drop the quote.\n"
        "- A heading the notes say nothing about must be an empty string. An empty "
        "heading is a correct answer, not a failure. Never fill a heading with text "
        "that does not really belong under it just so that it is not empty.\n"
        "- Put each piece of information under one heading only. Never repeat a "
        "fact, sentence or quote in a second heading, even in other words.\n"
        "- Leave nothing out. Every fact, time and quote in the notes must appear "
        "exactly once, under one heading. A fact that fits no other heading goes "
        "under observations.\n"
        "- Go through the notes from start to finish and check that every "
        "separate fact, time and quote is under a heading before you answer. What "
        "was said on a telephone call, a reason somebody gave and a remark a "
        "child made are all facts to keep.\n"
        "- Do not decide whether something is a safeguarding concern. If the notes "
        "record a concern, put it under concerns_raised as the notes state it.\n\n"
        "Where a fact fits both a general heading and one of the centre's specific "
        "headings, put it under the specific heading only:\n"
        "- lateness or early arrival, and the reason given -> timekeeping "
        "(arrival_summary keeps who arrived, with whom, and when)\n"
        "- how the child and parent first greeted each other -> "
        "observation_of_initial_interaction\n"
        "- passing the child between carer, staff and parent -> handover\n"
        "- food and drink -> food_provision\n"
        "- reminders of rules given during the session -> guidance_and_boundaries\n"
        "- praise, affection and comfort -> emotional_warmth\n"
        "- how the parent played with or taught the child -> stimulation "
        "(activities keeps a plain list of what they did)\n"
        "- changes needed for future sessions -> "
        "summary_any_changes_needed_or_recommended_observation\n"
        "- follow-up tasks for staff -> actions_required\n"
        "- the goodbyes -> departure_summary\n"
        "- anything else seen during the session -> observations\n"
    )
    if non_attendance:
        system += (
            "\nThis session did not go ahead because the parent did not attend. Leave "
            "activities, departure_summary and every one of the centre's specific "
            "headings empty. Use arrival_summary for who arrived and when, and "
            "observations for everything else: each call and what was said, the "
            "reason given, who was told, what the children did while they waited "
            "and when they left.\n"
        )
    messages = [
        SystemMessage(content=system),
        HumanMessage(content=f"The supervisor's notes:\n\n{notes}"),
    ]
    started = time.monotonic()
    answer = filler().invoke(messages)
    took = time.monotonic() - started
    lost = _lost_from_notes(
        notes, "\n".join(getattr(answer, field) for field in REPORT_NOTE_FIELDS)
    )
    if lost and took <= _REPAIR_IF_WITHIN_SECONDS:
        # Asked once more for only what went missing, and that is added to the
        # boxes. What was already right is not written again.
        messages.append(
            HumanMessage(
                content="These are in the notes but under none of your headings: "
                + "; ".join(lost)
                + ". Answer with only the sentences for these, each under the "
                "heading it belongs to and saying what happened, and every other "
                "heading empty. All the rules still apply, including never naming "
                "a carer."
            )
        )
        try:
            extra = filler(timeout=_REPAIR_TIMEOUT_SECONDS, max_retries=0).invoke(messages)
        except Exception as exc:  # noqa: BLE001 - the first answer still stands
            log.warning("notes repair failed: %s", type(exc).__name__)
        else:
            lost = _add_what_was_lost(notes, answer, extra, lost)
    _unquote_reported_speech(notes, answer)
    if lost:
        _say_what_is_lost(answer, lost)
    return answer
