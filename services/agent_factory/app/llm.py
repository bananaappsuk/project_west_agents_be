"""Model access for agents.

Structured email analysis via OpenAI. When the API key is a placeholder ("dummy",
empty, etc.), a deterministic heuristic stub is used instead so the whole pipeline
runs without a paid key — it switches to the live LLM automatically once a real
`sk-...` key is set.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from .config import settings
from . import taxonomy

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


class MailAnalysis(CrmFields):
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
        "case (a case reference like PW-2026-0001 may be quoted).\n"
        "- RESCHEDULE: asking to move a session/appointment to a different time. Also set "
        "preferred_start_at (ISO 8601) if a new time is proposed.\n"
        "- CANCEL: asking to cancel a session/appointment.\n"
        "- NONE: none of the above.\n"
        "Never invent a case reference, meeting reference, or name that isn't literally in "
        "the message — leave the field blank instead."
    )
    human = (
        f"From: {email.get('from')} <{email.get('fromEmail')}>\n"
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
    summary: str = Field(description="One-line summary of what the call was about")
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
    return result


#: Caps on the identity fields. Not validation -- a misheard name is still worth
#: showing a coordinator -- just a bound, so one confused transcript cannot put a
#: paragraph where a name goes, or a hundred entries in a list.
_IDENTITY_MAX_LEN = 150
_IDENTITY_MAX_ITEMS = 20


def _digits(value: str) -> str:
    """Just the digits, so two renderings of one number compare equal.

    "+44 370 779 3917", "0370 779 3917" and "+443707793917" are the same line
    written three ways, and which one appears depends on the phone system
    rather than on anything a caller did.
    """
    return re.sub(r"\D", "", value or "")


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
    # Two tests, both on digits because the two values reach us formatted
    # differently, and both decided here rather than asked of the prompt -- the
    # prompt already says "only a number spoken aloud" and this came back anyway:
    #
    #   1. it is the line they rang on, in any format; or
    #   2. its digits appear nowhere in the transcript.
    #
    # (2) is the decisive one, and it is deliberately strict: a number genuinely
    # spoken is in the words. The cost is a caller who says it digit by digit in
    # a transcript that spells them out ("oh seven seven double oh") -- that is
    # dropped too. A false blank is recoverable, because the recording and the
    # transcript are both still there for a coordinator to read.
    stated = _digits(getattr(result, "contact_number_stated", ""))
    if stated:
        dialled = _digits((call or {}).get("phone", ""))
        same_line = bool(dialled) and (
            stated == dialled
            # A UK number written "+447736566681" and "07736566681" differs in
            # its prefix only; the last nine digits are the subscriber's line.
            or (len(stated) >= 9 and len(dialled) >= 9 and stated[-9:] == dialled[-9:])
        )
        spoken = stated in _digits(call.get("transcript", "") if call else "")
        if same_line or not spoken:
            result.contact_number_stated = ""

    for field in ("mentioned_names", "mentioned_references"):
        seen: set[str] = set()
        out: list[str] = []
        for item in getattr(result, field, None) or []:
            text = str(item).strip()[:_IDENTITY_MAX_LEN]
            key = text.casefold()
            if not text or key in seen:
                continue
            seen.add(key)
            out.append(text)
            if len(out) >= _IDENTITY_MAX_ITEMS:
                break
        setattr(result, field, out)


def _analyze_call_llm(call: dict) -> CallAnalysis:
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(model=settings.openai_model, api_key=settings.openai_api_key)
    analyzer = llm.with_structured_output(CallAnalysis)
    system = (
        "You triage recorded inbound phone calls for Project West, a UK family-services "
        "organisation (supervised family time, referrals, safeguarding). Give a one-line "
        "summary, a priority (High/Medium/Low), a safeguarding/escalation risk "
        "(High/Medium/Low), the caller sentiment (Positive/Neutral/Negative), whether a "
        "follow-up is needed, and — if so — a short suggested reply that is formal, professional and empathetic, addressed "
        "to the caller by first name. Set confidence 0-1.\n\n"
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
        "preferred_start_at (ISO 8601) if a new time is proposed.\n"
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
    )
    human = (
        f"Caller: {call.get('caller')} ({call.get('phone')})\n"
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
