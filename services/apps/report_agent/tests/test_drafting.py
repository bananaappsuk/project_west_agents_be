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

import json
from types import SimpleNamespace
import inspect
import io

import pytest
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

        async def _down(observations, facts):
            raise RuntimeError("unreachable")

        monkeypatch.setattr(drafting, "_model_prose", _down)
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
        source = inspect.getsource(drafting._model_prose)
        assert "add no fact that is not in the observations" in source
        assert "safeguarding" in source.lower()

    async def test_only_notes_are_sent_and_never_a_concern(self, monkeypatch) -> None:
        sent = _fake_model(monkeypatch, {"observations": "He arrived."})
        prose = await drafting._model_prose(
            _observations(concerns_raised="The child said Dad hurt him."), _facts()
        )
        assert prose == {"observations": "He arrived."}
        body = sent["messages"][0]["content"]
        assert "hurt him" not in body and "concerns_raised" not in body
        assert sent["fallbacks"] == "default"

    async def test_an_incomplete_answer_is_refused(self, monkeypatch) -> None:
        _fake_model(monkeypatch, {"observations": "Half"}, stop_reason="max_tokens")
        with pytest.raises(RuntimeError):
            await drafting._model_prose(_observations(), _facts())

    async def test_an_invented_figure_is_dropped_and_said(self, monkeypatch) -> None:
        from app.config import settings

        monkeypatch.setattr(settings, "drafting_model_api_key", "test-key")
        _fake_model(monkeypatch, {"observations": "He arrived at 14:05."})
        result = await drafting.draft(
            _observations(), _facts(), session_reference="S-0001"
        )
        assert "14:05" not in _docx_text(result.data)
        assert any("added a figure" in gap.detail for gap in result.gaps)


def _fake_model(monkeypatch, answer: dict, stop_reason: str = "end_turn") -> dict:
    """Stand in for the SDK client, and record what would have been sent."""
    sent: dict = {}

    class _Messages:
        async def create(self, **request):
            sent.update(request)
            block = SimpleNamespace(type="text", text=json.dumps(answer))
            return SimpleNamespace(stop_reason=stop_reason, content=[block])

    class _Client:
        beta = SimpleNamespace(messages=_Messages())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(drafting, "_client", _Client)
    return sent


# ---------------------------------------------------------------------------
class TestItChecksTheTextAgainstTheAuthorisedRecord:
    """The other half of the ninth problem, and the half that was missing.

    "Check Case ID, requester and service user facts against sources." The
    facts were being supplied and tested for *presence* -- "we had nothing to
    check against" -- but never compared with what the supervisor wrote. A
    report naming the wrong case passed silently, which is the failure the
    check exists to catch.

    Rules, not a model. Flags, never edits: a supervisor may have had a good
    reason to name another case, and the agent is not the one to decide that.
    """

    AUTHORISED = dict(
        case_reference="PW-2026-0003",
        session_reference="PW-M-000082",
        requester="Harrow Family Court",
        service_user="Okafor",
    )

    def _gaps(self, text: str):
        return drafting.find_gaps(
            _observations(observations=text), _facts(**self.AUTHORISED)
        )

    def _mismatches(self, text: str):
        """Only the gaps this class is about, so an unrelated wording flag in
        the sample text cannot make a test pass or fail by accident."""
        return [
            g
            for g in self._gaps(text)
            if "authorised record" in g.detail
            or "prepared for" in g.detail
            or "recorded against" in g.detail
        ]

    # ── the identifiers that agree ─────────────────────────────────────────
    def test_the_right_case_reference_raises_nothing(self):
        """The regression that matters most.

        A first version of the pattern matched `PW-2026-0003` as `PW-2026`,
        so the *correct* reference was reported as a contradiction. A check
        that cries wolf on the right answer is worse than no check: it teaches
        a coordinator to dismiss the flag.
        """
        assert self._mismatches(
            "The session took place as directed under PW-2026-0003."
        ) == []

    def test_the_right_session_reference_raises_nothing(self):
        assert self._mismatches("This account covers PW-M-000082.") == []

    def test_the_authority_named_in_full_raises_nothing(self):
        assert self._mismatches("Prepared for Harrow Family Court.") == []

    def test_the_authority_named_shorter_raises_nothing(self):
        """"Family Court" inside "Harrow Family Court" is the same court said
        shorter. Flagging it would be noise."""
        assert self._mismatches("The report goes to the Family Court.") == []

    def test_the_right_family_raises_nothing(self):
        assert self._mismatches("The Okafor family arrived together.") == []

    def test_wording_that_names_nobody_raises_nothing(self):
        """"the court" and "the whole family" name no one, so they cannot
        contradict anyone."""
        assert self._mismatches(
            "The court was told, and the whole family attended."
        ) == []

    # ── the identifiers that do not ────────────────────────────────────────
    def test_a_different_case_reference_is_flagged(self):
        gaps = self._mismatches("Reviewed under PW-2026-0009 as directed.")
        assert len(gaps) == 1
        assert "PW-2026-0009" in gaps[0].detail
        assert "PW-2026-0003" in gaps[0].detail

    def test_a_different_session_reference_is_flagged(self):
        gaps = self._mismatches("This account covers PW-M-000999.")
        assert len(gaps) == 1
        assert "PW-M-000999" in gaps[0].detail

    def test_a_different_authority_is_flagged(self):
        gaps = self._mismatches("The report was sent to Camden Family Court.")
        assert len(gaps) == 1
        assert "Camden Family Court" in gaps[0].detail
        assert "Harrow Family Court" in gaps[0].detail

    def test_a_different_family_is_flagged(self):
        """The account written for another family: the mistake that makes a
        report evidence about the wrong people."""
        gaps = self._mismatches("The Silva family settled quickly.")
        assert len(gaps) == 1
        assert "Silva" in gaps[0].detail
        assert "Okafor" in gaps[0].detail

    # ── how it reports ─────────────────────────────────────────────────────
    def test_a_mismatch_quotes_the_sentence_it_found(self):
        """A coordinator has to see the passage, not go looking for it."""
        sentence = "Reviewed under PW-2026-0009 as directed."
        gaps = self._mismatches(sentence)
        assert gaps[0].excerpt == sentence

    def test_one_gap_per_value_not_one_per_occurrence(self):
        """A reference written four times is one conversation to have."""
        gaps = self._mismatches(
            "Under PW-2026-0009. Again PW-2026-0009. And PW-2026-0009."
        )
        assert len(gaps) == 1

    def test_two_different_wrong_values_are_two_gaps(self):
        gaps = self._mismatches("Under PW-2026-0009, later PW-2026-0011.")
        assert len(gaps) == 2

    def test_a_mismatch_is_a_question_and_never_an_edit(self):
        gaps = self._mismatches("Reviewed under PW-2026-0009.")
        assert gaps[0].kind == "UNCERTAIN_FACT"
        for forbidden in ("corrected", "changed to", "replaced", "rewritten"):
            assert forbidden not in gaps[0].detail.lower()

    # ── when there is nothing to check against ─────────────────────────────
    def test_with_no_authorised_reference_it_says_so_once(self):
        """The absence gap already says "nothing to check against". Adding a
        mismatch gap on top would say it twice, differently."""
        gaps = drafting.find_gaps(
            _observations(observations="Reviewed under PW-2026-0009."),
            _facts(case_reference=None, session_reference=None),
        )
        assert any("could not be checked against" in g.detail for g in gaps)
        assert not any("authorised record for this session" in g.detail for g in gaps)

    def test_the_comparison_needs_no_model_and_no_network(self):
        source = inspect.getsource(drafting._identifier_mismatches)
        for forbidden in ("anthropic", "httpx", "requests", "await ", "api_key"):
            assert forbidden not in source.lower(), forbidden
