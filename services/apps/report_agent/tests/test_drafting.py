"""Drafting a report, and saying what could not be confirmed.

The gaps matter more than the prose, and these tests are weighted accordingly.

A model asked to draft a report from thin material will write smoothly around
whatever is missing. That is the failure this agent exists to prevent, not one
it is allowed to commit: the Report Management pack's ninth problem is that
reports "may mix observation with opinion or include details that differ from
the referral or contract", and deck 3 gives the drafting capability a Flag step
for exactly this reason.

So the checks are **rules over the text**, run before any model and
independently of it. `TestTheGapsDoNotDependOnAModel` is the test that keeps
them that way.

    python -m pytest tests/test_drafting.py -q
"""

from __future__ import annotations

import inspect
import io

from app import drafting
from app.models import METHOD_MODEL, METHOD_STRUCTURAL

# No module-level asyncio mark: this file mixes sync tests with async ones --
# the gap rules are synchronous on purpose -- and `pytest.ini` sets
# `asyncio_mode = auto`, so the async ones are collected without it. Marking
# the whole module warns once per sync test.

FULL = (
    "The child arrived with the foster carer and settled quickly. "
    "She showed her mother a drawing she had brought and they talked about "
    "school for most of the hour. The handover at the end was calm and the "
    "child left holding the drawing. No concerns arose during the session "
    "and both parties were courteous throughout the contact period."
)
OPINION = "She clearly did not want to go home and was obviously upset."
HEDGE = "I think the father arrived late but I cannot remember exactly."


def _observations(**over) -> dict[str, str | None]:
    base = {name: None for _heading, name in drafting.SECTIONS}
    base["observations"] = FULL
    base.update(over)
    return base


def _facts(**over) -> drafting.SourceFacts:
    return drafting.SourceFacts(
        **{
            "case_reference": "PW-2026-0001",
            "session_reference": "S-0001",
            "requester": "A named solicitor",
            "service_user": "A child",
            **over,
        }
    )


def _docx_text(data: bytes) -> str:
    from docx import Document

    document = Document(io.BytesIO(data))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# the document
# ---------------------------------------------------------------------------
class TestTheDraftIsAWordDocument:
    async def test_it_is_a_real_docx(self) -> None:
        """The centre works in Word. Checked at the bytes, because a renderer
        that wrote text and called it Word would pass every other test."""
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        assert result.data[:4] == b"PK\x03\x04"
        assert result.file_name.endswith(".docx")
        assert result.content_type == drafting.Draft.CONTENT_TYPE

    async def test_it_carries_every_report_section(self) -> None:
        """A heading the CRM does not know is one a supervisor cannot find
        again, so the list is the report's own."""
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        text = _docx_text(result.data)
        for heading, _field in drafting.SECTIONS:
            assert heading in text

    async def test_it_says_on_its_face_that_it_is_not_a_report(self) -> None:
        """A machine draft that did not say so is one somebody will submit as
        though a person had written it."""
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        text = _docx_text(result.data)
        assert "NOT A SUBMITTED REPORT" in text
        assert "supervisor" in text.lower()

    async def test_the_supervisors_own_words_are_in_it(self) -> None:
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        assert FULL.split(".")[0] in _docx_text(result.data)

    async def test_an_empty_section_says_so_rather_than_vanishing(self) -> None:
        """A missing section and a blank one read very differently to somebody
        checking whether a question was answered."""
        text = _docx_text(
            (
                await drafting.draft(
                    _observations(), _facts(), session_reference="S-0001"
                )
            ).data
        )
        assert "Nothing recorded" in text

    async def test_the_file_name_is_safe_whatever_the_reference(self) -> None:
        """A reference arrives from the CRM and ends up in a file name."""
        result = await drafting.draft(
            _observations(),
            _facts(),
            session_reference="../../etc/passwd S 1",
        )
        assert "/" not in result.file_name
        assert ".." not in result.file_name
        assert result.file_name.endswith(".docx")


# ---------------------------------------------------------------------------
# the gaps
# ---------------------------------------------------------------------------
class TestItSaysWhatItCouldNotConfirm:
    def test_nothing_to_draft_from_is_a_gap(self) -> None:
        gaps = drafting.find_gaps(
            _observations(observations=None), _facts()
        )
        assert any("nothing recorded under observations" in g.detail.lower() for g in gaps)

    def test_thin_material_is_a_gap_rather_than_an_invitation(self) -> None:
        """The failure this prevents: a model handed one sentence and asked
        for a session report will produce several paragraphs."""
        gaps = drafting.find_gaps(
            _observations(observations="She came in."), _facts()
        )
        assert any("words were recorded" in g.detail for g in gaps)

    def test_a_missing_case_reference_is_a_gap(self) -> None:
        """The pack asks the draft to be checked against the referral or
        contract. Nothing to check against is the fact a coordinator needs."""
        gaps = drafting.find_gaps(
            _observations(), _facts(case_reference=None)
        )
        assert any("could not be checked against" in g.detail for g in gaps)

    def test_missing_party_details_are_a_gap(self) -> None:
        gaps = drafting.find_gaps(
            _observations(), _facts(requester=None, service_user=None)
        )
        assert any("authorised records" in g.detail for g in gaps)

    def test_opinion_wording_is_flagged_and_quoted(self) -> None:
        """Flagged, never rewritten. "The child seemed tired" may be exactly
        right, and the agent is not the one to decide that."""
        gaps = drafting.find_gaps(
            _observations(observations=f"{FULL} {OPINION}"), _facts()
        )
        opinion = [g for g in gaps if "opinion rather than observation" in g.detail]
        assert opinion, "opinion wording was not flagged"
        assert opinion[0].excerpt and "clearly" in opinion[0].excerpt.lower()

    def test_a_hedge_is_flagged_and_quoted(self) -> None:
        gaps = drafting.find_gaps(
            _observations(observations=f"{FULL} {HEDGE}"), _facts()
        )
        hedges = [g for g in gaps if "records uncertainty" in g.detail]
        assert hedges
        assert hedges[0].excerpt and "i think" in hedges[0].excerpt.lower()

    def test_a_clean_full_account_raises_nothing(self) -> None:
        """The test that stops this becoming noise. A queue of flags on every
        report is a queue nobody reads."""
        assert drafting.find_gaps(_observations(), _facts()) == []

    def test_one_flag_per_section_not_one_per_phrase(self) -> None:
        """A paragraph with four such phrases is one conversation to have,
        not four queue items."""
        gaps = drafting.find_gaps(
            _observations(
                observations=(
                    "She clearly did not want to go. He obviously lied. "
                    "She deliberately refused to speak."
                )
            ),
            _facts(),
        )
        opinion = [g for g in gaps if "opinion rather than observation" in g.detail]
        assert len(opinion) == 1

    def test_every_gap_is_a_question_and_never_an_edit(self) -> None:
        """The whole design: the agent points, the coordinator decides. A gap
        that said it had changed something would mean the agent had edited a
        report, which row 13 forbids and which nobody asked for."""
        gaps = drafting.find_gaps(
            _observations(observations=f"{FULL} {OPINION} {HEDGE}"),
            _facts(case_reference=None),
        )
        assert gaps
        for gap in gaps:
            lowered = gap.detail.lower()
            for claim in ("i have changed", "corrected", "rewritten", "removed"):
                assert claim not in lowered

    def test_a_gap_is_a_kind_the_crm_accepts(self) -> None:
        """`UNCERTAIN_FACT` only. An agent is not in a position to judge that
        wording is sensitive -- that is `WORDING`'s purpose -- and `INCIDENT`
        is something a supervisor witnessed rather than something inferred
        from text."""
        gaps = drafting.find_gaps(
            _observations(observations=f"{FULL} {OPINION}"),
            _facts(case_reference=None),
        )
        assert {gap.kind for gap in gaps} == {"UNCERTAIN_FACT"}


# ---------------------------------------------------------------------------
# the gaps are not model output
# ---------------------------------------------------------------------------
class TestTheGapsDoNotDependOnAModel:
    def test_finding_gaps_needs_no_model_and_no_network(self) -> None:
        """`find_gaps` is synchronous and takes no client. If it ever became
        a model call, a fluent draft could hide an absent fact -- which is the
        failure the flags exist to prevent."""
        assert not inspect.iscoroutinefunction(drafting.find_gaps)
        source = inspect.getsource(drafting.find_gaps)
        assert "httpx" not in source
        assert "api_key" not in source

    async def test_the_gaps_are_found_before_any_model_runs(self) -> None:
        source = inspect.getsource(drafting.draft)
        assert source.index("find_gaps") < source.index("_model_prose")

    async def test_no_key_means_structural_and_says_so(self) -> None:
        """Not a degraded mode. Every word in the document came from the
        supervisor, which is the strongest thing a draft can say about
        itself."""
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        assert result.method == METHOD_STRUCTURAL

    async def test_a_model_failure_still_produces_a_draft_and_admits_it(
        self, monkeypatch
    ) -> None:
        """A drafting pass must still produce a document -- and somebody
        reading it should know no prose was added."""
        from app.config import settings

        monkeypatch.setattr(settings, "drafting_model_api_key", "test-key")

        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        assert result.data[:4] == b"PK\x03\x04"
        assert result.method == METHOD_STRUCTURAL
        assert any(
            "could not be reached" in gap.detail for gap in result.gaps
        ), "a structural fallback must be visible, not silent"

    async def test_a_model_draft_is_recorded_as_one(self, monkeypatch) -> None:
        """So "did a model write this?" stays answerable for a draft written
        months ago, rather than being inferred from today's configuration."""
        from app.config import settings

        monkeypatch.setattr(settings, "drafting_model_api_key", "test-key")

        async def _prose(observations, facts):
            return {"observations": "A model's version of the account."}

        monkeypatch.setattr(drafting, "_model_prose", _prose)
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        assert result.method == METHOD_MODEL
        assert "A model's version" in _docx_text(result.data)

    async def test_a_partial_model_response_keeps_the_rest(
        self, monkeypatch
    ) -> None:
        """A field the model did not cover falls back to the supervisor's own
        words rather than being lost."""
        from app.config import settings

        monkeypatch.setattr(settings, "drafting_model_api_key", "test-key")

        async def _prose(observations, facts):
            return {"activities": "Drawing and a snack, written up."}

        monkeypatch.setattr(drafting, "_model_prose", _prose)
        result = await drafting.draft(
            _observations(activities="drawing, snack"),
            _facts(),
            session_reference="S-0001",
        )
        text = _docx_text(result.data)
        assert "Drawing and a snack, written up." in text
        # The observations the model did not touch are still the supervisor's.
        assert FULL.split(".")[0] in text

    async def test_the_model_path_is_off_for_thin_material(
        self, monkeypatch
    ) -> None:
        """Below the floor the agent reproduces rather than expands. This is
        the guard against invented detail reaching a court-facing record."""
        from app.config import settings

        monkeypatch.setattr(settings, "drafting_model_api_key", "test-key")
        called = False

        async def _prose(observations, facts):
            nonlocal called
            called = True
            return {}

        monkeypatch.setattr(drafting, "_model_prose", _prose)
        result = await drafting.draft(
            _observations(observations="She came in."),
            _facts(),
            session_reference="S-0001",
        )
        assert called is False
        assert result.method == METHOD_STRUCTURAL


# ---------------------------------------------------------------------------
# what the model path must never be allowed to do
# ---------------------------------------------------------------------------
class TestTheModelPathIsConstrainedInWriting:
    def test_its_constraints_are_recorded_rather_than_assumed(self) -> None:
        """Not implemented yet, and raising is correct: `draft()` catches it,
        drafts structurally and flags that it did. What it must do when wired
        up is written down, because those are constraints and not
        implementation detail."""
        source = inspect.getsource(drafting._model_prose)
        assert "NotImplementedError" in source
        assert "add no fact that is not in the observations" in source
        assert "safeguarding" in source.lower()
