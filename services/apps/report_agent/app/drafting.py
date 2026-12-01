"""Turning a supervisor's observations into a Word draft, and saying what is missing.

Two things happen here, and the second matters more than the first.

**The draft.** A Word document laid out under the report's own headings, which
is what the Report Management pack asks for: the centre works in Word, the
supervisor opens the draft, revises it and submits it. The agent never submits
and never approves.

**The gaps.** Deck 3 gives the drafting capability a Flag step for "gaps /
uncertain facts", and the problem list is explicit about why: reports may "mix
observation with opinion or include details that differ from the referral or
contract", and a supervisor's concern can otherwise "sit only in the narrative".
So the agent's job is not only to produce prose -- it is to be the thing that
says, in writing, what it could not confirm. Those become `report_flags` in the
CRM, and an outstanding flag refuses an approval.

Two drafting methods, and the structural one is not a degraded mode
------------------------------------------------------------------
`STRUCTURAL` lays the supervisor's own words out under the headings and writes
no prose of its own. Every word in the document came from the supervisor, which
is the strongest thing a draft of a court-facing report can say about itself.
It needs no model, no key and no network, and it is what runs in CI.

`MODEL` asks a model to turn observations into report prose. It is off unless a
key is configured, and what it produces is still only a draft a supervisor
revises and owns.

The checks below run in **both** modes. They are not model output: they are
rules over the text and the source material, which is why they can be trusted
to flag an absent fact that a model would have been happy to write around.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field

from .config import settings
from .models import METHOD_MODEL, METHOD_STRUCTURAL

log = logging.getLogger("report_agent.drafting")

#: The report's own sections, in the order the CRM renders them. Kept in step
#: with `report_render_service.SECTIONS` in the CRM by name: a heading here
#: that the CRM does not know is a heading a supervisor will not find again.
SECTIONS: tuple[tuple[str, str], ...] = (
    ("Consultation notes", "consultation_notes"),
    ("Arrival", "arrival_summary"),
    ("Observations", "observations"),
    ("Activities", "activities"),
    ("Departure", "departure_summary"),
    ("Concerns raised", "concerns_raised"),
    ("Actions required", "actions_required"),
    ("Recommendations", "recommendations"),
)

#: Sections a session record is not much use without. Absent, each raises a
#: gap -- "the supervisor has not said" is a fact worth putting in front of a
#: coordinator, and it is the one a drafting pass can establish with certainty.
REQUIRED_SECTIONS = ("observations",)

#: Wording that reads as opinion rather than observation.
#:
#: The problem list asks for reports that record "observed facts neutrally"
#: and warns they "may mix observation with opinion". This cannot be decided
#: mechanically -- "the child seemed tired" may be exactly the right thing to
#: write -- so a match raises a **flag for a person to judge**, never an edit.
#: That distinction is the whole design: the agent points, the coordinator
#: decides.
OPINION_MARKERS = (
    "clearly",
    "obviously",
    "deliberately",
    "refused to",
    "pretended",
    "manipulative",
    "attention seeking",
    "good mother",
    "bad mother",
    "good father",
    "bad father",
    "unfit",
    "lying",
    "lied",
)

#: Phrases that say the writer is not sure. Worth surfacing because a hedge in
#: a court-facing report is a question somebody will ask at the worst moment.
UNCERTAINTY_MARKERS = (
    "i think",
    "not sure",
    "unsure",
    "can't remember",
    "cannot remember",
    "possibly",
    "might have been",
    "i assume",
    "presumably",
)


@dataclass(frozen=True)
class Gap:
    """Something a person has to look at. Never an edit the agent made."""

    kind: str
    detail: str
    excerpt: str | None = None

    def as_payload(self) -> dict:
        return {"kind": self.kind, "detail": self.detail, "excerpt": self.excerpt}


@dataclass
class SourceFacts:
    """What the referral or contract says, for the agent to check against.

    Supplied by the caller rather than fetched: the CRM decides what this
    agent is entitled to see, and an agent that could query case records for
    itself would be an agent whose entitlements had to be maintained in two
    places. Absent facts are not an error -- they raise a gap, which is the
    honest outcome of "nothing to check against".
    """

    case_reference: str | None = None
    session_reference: str | None = None
    requester: str | None = None
    service_user: str | None = None


@dataclass
class Draft:
    """The result of one pass."""

    data: bytes
    file_name: str
    content_type: str
    method: str
    gaps: list[Gap] = field(default_factory=list)
    observation_words: int = 0

    CONTENT_TYPE = (
        "application/vnd.openxmlformats-officedocument"
        ".wordprocessingml.document"
    )


def _words(text: str | None) -> int:
    return len((text or "").split())


def _sentences(text: str) -> list[str]:
    """Rough sentence split, good enough to quote a passage back.

    Deliberately simple. The point of an excerpt is that a coordinator can
    find the words in the report; a linguistics-grade splitter would buy
    nothing for that.
    """
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [part.strip() for part in parts if part.strip()]


def find_gaps(
    observations: dict[str, str | None], facts: SourceFacts
) -> list[Gap]:
    """Everything the agent could not confirm, as flags for a person.

    Rules over the text, not model output. That is what makes them worth
    sending: a model asked to draft a report will write smoothly around an
    absent date, and these checks are what notice that it did.
    """
    gaps: list[Gap] = []

    # 1. Nothing to draft from. The most common and most useful gap.
    for field_name in REQUIRED_SECTIONS:
        if _words(observations.get(field_name)) == 0:
            heading = dict((f, h) for h, f in SECTIONS).get(field_name, field_name)
            gaps.append(
                Gap(
                    kind="UNCERTAIN_FACT",
                    detail=(
                        f"There is nothing recorded under {heading.lower()}, so "
                        "the draft has no account of the session to work from."
                    ),
                )
            )

    total_words = sum(_words(value) for value in observations.values())
    if 0 < total_words < settings.drafting_minimum_words:
        gaps.append(
            Gap(
                kind="UNCERTAIN_FACT",
                detail=(
                    f"Only {total_words} words were recorded for this session. "
                    "The draft reproduces them rather than expanding on them: "
                    "there is not enough to write an account from."
                ),
            )
        )

    # 2. Identifiers the pack asks to be checked against authorised records.
    #    Absent source material raises a gap rather than passing silently --
    #    "we had nothing to check against" is the fact a coordinator needs.
    if not facts.case_reference:
        gaps.append(
            Gap(
                kind="UNCERTAIN_FACT",
                detail=(
                    "No case reference was supplied with this session, so the "
                    "draft could not be checked against the referral or the "
                    "contract."
                ),
            )
        )
    if not facts.requester and not facts.service_user:
        gaps.append(
            Gap(
                kind="UNCERTAIN_FACT",
                detail=(
                    "Neither the requester nor the service user was supplied, "
                    "so the names and details in this draft have not been "
                    "checked against authorised records."
                ),
            )
        )

    # 3. Wording a person should judge. Flagged, never rewritten: "the child
    #    seemed tired" may be exactly right, and the agent is not the one to
    #    decide that.
    for field_name, value in observations.items():
        if not value:
            continue
        for sentence in _sentences(value):
            lowered = sentence.lower()
            hit = next(
                (marker for marker in OPINION_MARKERS if marker in lowered), None
            )
            if hit:
                gaps.append(
                    Gap(
                        kind="UNCERTAIN_FACT",
                        detail=(
                            f'This reads as opinion rather than observation ("{hit}"). '
                            "Worth checking it is what the supervisor meant to record."
                        ),
                        excerpt=sentence[:1000],
                    )
                )
                # One per field. A paragraph with four such phrases is one
                # conversation to have, not four queue items.
                break

    for field_name, value in observations.items():
        if not value:
            continue
        for sentence in _sentences(value):
            lowered = sentence.lower()
            hit = next(
                (marker for marker in UNCERTAINTY_MARKERS if marker in lowered),
                None,
            )
            if hit:
                gaps.append(
                    Gap(
                        kind="UNCERTAIN_FACT",
                        detail=(
                            f'The supervisor records uncertainty here ("{hit}"). '
                            "A hedge in a report is a question somebody will ask."
                        ),
                        excerpt=sentence[:1000],
                    )
                )
                break

    return gaps


def build_document(
    observations: dict[str, str | None],
    facts: SourceFacts,
    *,
    prose: dict[str, str] | None = None,
) -> bytes:
    """The Word draft.

    `prose` is the model's output where there is any, keyed by field name. A
    field with no prose falls back to the supervisor's own words, so a partial
    model response degrades to structural for the fields it did not cover
    rather than losing them.
    """
    from docx import Document
    from docx.shared import Pt

    document = Document()
    for section in document.sections:
        section.left_margin = section.right_margin = Pt(72)

    document.add_heading("Draft session report", level=0)

    notice = document.add_paragraph().add_run(
        "DRAFT PRODUCED BY THE REPORT AGENT -- NOT A SUBMITTED REPORT\n"
        "Every passage below is for the supervisor to check, correct and own. "
        "Nothing here has been submitted, reviewed or approved, and the agent "
        "has flagged separately whatever it could not confirm."
    )
    notice.bold = True
    notice.italic = True

    table = document.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    for label, value in (
        ("Session", facts.session_reference or "not supplied"),
        ("Case", facts.case_reference or "not supplied"),
        ("Requester", facts.requester or "not supplied"),
        ("Service user", facts.service_user or "not supplied"),
    ):
        cells = table.add_row().cells
        cells[0].paragraphs[0].add_run(label).bold = True
        cells[1].text = value
    document.add_paragraph()

    for heading, field_name in SECTIONS:
        document.add_heading(heading, level=2)
        text = (prose or {}).get(field_name) or observations.get(field_name) or ""
        text = text.strip()
        if not text:
            # Said, not skipped. A missing section and a blank one read very
            # differently to somebody checking whether a question was answered.
            run = document.add_paragraph().add_run(
                "Nothing recorded. The supervisor needs to complete this."
            )
            run.italic = True
            continue
        for part in [p.strip() for p in text.split("\n\n") if p.strip()]:
            document.add_paragraph(part)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


async def draft(
    observations: dict[str, str | None],
    facts: SourceFacts,
    *,
    session_reference: str,
) -> Draft:
    """One drafting pass: the document, and what could not be confirmed.

    The gaps are found **before** any model runs and are independent of it, so
    a fluent draft cannot hide an absent fact. That ordering is the point: a
    model asked to write a report from thin material will write smoothly
    around what is missing, and these checks are what notice.
    """
    gaps = find_gaps(observations, facts)
    total_words = sum(_words(value) for value in observations.values())

    prose: dict[str, str] | None = None
    method = METHOD_STRUCTURAL
    if settings.drafting_model_api_key and total_words >= settings.drafting_minimum_words:
        try:
            prose = await _model_prose(observations, facts)
            method = METHOD_MODEL
        except Exception as exc:  # noqa: BLE001
            # A drafting pass must still produce a document. The supervisor's
            # own words laid out under the headings is a usable draft, and a
            # failed model call is recorded as a gap rather than swallowed:
            # somebody reading the draft should know it is structural.
            log.warning("the drafting model failed; drafting structurally", exc_info=True)
            gaps.append(
                Gap(
                    kind="UNCERTAIN_FACT",
                    detail=(
                        "The drafting model could not be reached, so this "
                        "draft is the supervisor's own words laid out under "
                        "the report headings, with no prose added."
                    ),
                )
            )
            prose = None

    data = build_document(observations, facts, prose=prose)
    return Draft(
        data=data,
        # The reference arrives from the CRM and ends up in a file name, so
        # it is reduced to characters that cannot mean anything to a path.
        # Dots are excluded as well as separators: ".." carries meaning even
        # with the slashes already replaced, and the extension is appended
        # here rather than taken from the input.
        file_name="draft-report-%s.docx"
        % (re.sub(r"[^A-Za-z0-9_-]+", "-", session_reference).strip("-") or "session"),
        content_type=Draft.CONTENT_TYPE,
        method=method,
        gaps=gaps,
        observation_words=total_words,
    )


async def _model_prose(
    observations: dict[str, str | None], facts: SourceFacts
) -> dict[str, str]:
    """Ask a model to turn observations into report prose.

    Not implemented against a provider yet, and raising is the correct
    behaviour rather than a stub returning nothing: `draft()` catches it,
    drafts structurally, and **flags that it did** -- so the absence is
    visible in the document and in the CRM rather than silently producing a
    draft that looks the same either way.

    What it must do when it is wired up, recorded here because these are the
    constraints and not implementation detail:

      * add no fact that is not in the observations. The report says what a
        named supervisor observed, and a model's plausible detail in that
        record is the worst failure available to this service;
      * preserve the supervisor's distinctions -- what they saw against what
        they were told, and what they are unsure of;
      * return prose per section, so a partial response degrades to
        structural for the sections it did not cover;
      * never be given, or asked to produce, a safeguarding judgement. That
        has its own immediate route outside this system.
    """
    raise NotImplementedError(
        "no drafting model provider is wired up; drafting structurally"
    )
