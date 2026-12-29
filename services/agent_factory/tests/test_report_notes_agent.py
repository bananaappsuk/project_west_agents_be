"""The report notes agent: a supervisor's notes sorted into the report's boxes.

The answer is a suggestion the CRM shows in the form's empty boxes; nothing is
saved until the supervisor presses Save. What is pinned here is the shape of
that answer and the rules the prompt gives the model, because the record may be
put before the Family Court.

No test calls OpenAI. All data is synthetic.

    .venv/Scripts/python.exe -m pytest tests/ -q
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

from app import llm
from app.agents.report_agent import notes as notes_agent
from app.llm import REPORT_NOTE_FIELDS, ReportNotesFill, fill_report_from_notes
from app.registry import REGISTRY
from app.runtime import get_agent


def test_the_agent_is_registered_under_the_report_agents_app_key():
    """The report agent calls /agents/report-agent/notes/invoke."""
    assert "report-agent.notes" in REGISTRY


def test_the_answer_has_exactly_the_report_boxes():
    assert tuple(ReportNotesFill.model_fields) == REPORT_NOTE_FIELDS


def test_empty_notes_fill_nothing(monkeypatch):
    monkeypatch.setattr(llm.settings, "openai_api_key", "sk-real-looking")
    called = []
    monkeypatch.setattr(llm, "_fill_report_llm", lambda *a: called.append(a))
    assert fill_report_from_notes({"notes": "   "}) == ReportNotesFill()
    assert not called


@pytest.mark.parametrize("key", ["", "dummy", "not-an-openai-key"])
def test_without_a_real_key_nothing_is_guessed(monkeypatch, key):
    """No heuristic stub: notes under the wrong heading are worse than none."""
    monkeypatch.setattr(llm.settings, "openai_api_key", key)
    result = fill_report_from_notes({"notes": "Child arrived at 10:00 with carer."})
    assert result == ReportNotesFill()


def test_the_models_answer_is_trimmed_and_bounded(monkeypatch):
    monkeypatch.setattr(llm.settings, "openai_api_key", "sk-real-looking")
    monkeypatch.setattr(
        llm,
        "_fill_report_llm",
        lambda notes, report_type: ReportNotesFill(
            observations="  Played with blocks.  ", activities="x" * 20_000
        ),
    )
    result = fill_report_from_notes({"notes": "anything"})
    assert result.observations == "Played with blocks."
    assert len(result.activities) == llm._REPORT_FIELD_MAX_LEN
    assert result.consultation_notes == ""


def test_the_report_type_reaches_the_model(monkeypatch):
    monkeypatch.setattr(llm.settings, "openai_api_key", "sk-real-looking")
    seen = {}

    def fake(notes, report_type):
        seen["args"] = (notes, report_type)
        return ReportNotesFill()

    monkeypatch.setattr(llm, "_fill_report_llm", fake)
    fill_report_from_notes({"notes": "Mum did not attend.", "report_type": "NON_ATTENDANCE"})
    assert seen["args"] == ("Mum did not attend.", "NON_ATTENDANCE")


class TestThePromptsRules:
    """The rules a court record depends on are in the prompt, word for word."""

    source = inspect.getsource(llm._fill_report_llm)

    @pytest.mark.parametrize(
        "rule",
        [
            "Use only what the notes say",
            "never guess",
            "apart from what somebody told them",
            "Do not judge",
            "must be an empty string",
            "Do not decide whether something is a safeguarding concern",
            "British English",
            "Never repeat a",
            "Leave nothing out",
            "Never fill a heading with text",
            "put it under the specific heading only",
            "in the first person",
            "never guess a full name",
            "Keep every time in the notes",
            "if they give no year, give no",
            "[Unclear, please check:",
            "Never name a foster carer",
            "Never drop the quote",
            "Use quotation marks only for words the notes themselves put in",
        ],
    )
    def test_rule_is_stated(self, rule):
        assert rule in self.source

    def test_a_non_attendance_report_leaves_the_hidden_boxes_empty(self):
        assert "every one of the centre's specific" in self.source
        assert "activities, departure_summary" in self.source

    @pytest.mark.parametrize("field", llm.REPORT_TEMPLATE_FIELDS)
    def test_every_template_heading_has_a_meaning_for_the_model(self, field):
        assert ReportNotesFill.model_fields[field].description


class TestTheTemplateHeadings:
    def test_they_match_the_crms_report_columns(self):
        """pw-crm-be app/models/report.py, the template block, in its order."""
        assert llm.REPORT_TEMPLATE_FIELDS == (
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

    def test_the_main_boxes_are_unchanged(self):
        """The 8 the existing draft request also uses."""
        assert llm.REPORT_MAIN_FIELDS == (
            "consultation_notes",
            "arrival_summary",
            "observations",
            "activities",
            "departure_summary",
            "concerns_raised",
            "actions_required",
            "recommendations",
        )


class TestNoRepeats:
    def _fill(self, monkeypatch, answer: ReportNotesFill, report_type=""):
        monkeypatch.setattr(llm.settings, "openai_api_key", "sk-real-looking")
        monkeypatch.setattr(llm, "_fill_report_llm", lambda notes, rt: answer)
        return fill_report_from_notes({"notes": "anything", "report_type": report_type})

    def test_a_word_for_word_repeat_is_emptied_and_the_specific_heading_keeps_it(
        self, monkeypatch
    ):
        result = self._fill(
            monkeypatch,
            ReportNotesFill(
                arrival_summary="Dad arrived 5 minutes late.",
                timekeeping="dad arrived  5 minutes late",
            ),
        )
        assert result.timekeeping == "dad arrived  5 minutes late"
        assert result.arrival_summary == ""

    def test_two_main_boxes_repeating_keep_the_first(self, monkeypatch):
        result = self._fill(
            monkeypatch,
            ReportNotesFill(observations="Played with lego.", activities="Played with lego."),
        )
        assert result.observations == "Played with lego."
        assert result.activities == ""

    def test_a_repeated_sentence_is_removed_from_the_general_box_only(
        self, monkeypatch
    ):
        """The live answer this guards against: Observations repeating the
        sentences the model had also put under the specific headings."""
        result = self._fill(
            monkeypatch,
            ReportNotesFill(
                observations=(
                    'Sam ran to Dad and hugged him. Dad said "I\'ve missed you mate". '
                    "Dad praised Sam a lot. They played with lego."
                ),
                observation_of_initial_interaction=(
                    'Sam ran to Dad and hugged him. Dad said "I\'ve missed you mate".'
                ),
                stimulation="They played with lego.",
            ),
        )
        assert result.observations == "Dad praised Sam a lot."
        assert result.observation_of_initial_interaction == (
            'Sam ran to Dad and hugged him. Dad said "I\'ve missed you mate".'
        )
        assert result.stimulation == "They played with lego."

    def test_a_box_with_nothing_repeated_keeps_its_line_breaks(self, monkeypatch):
        text = "- Tell social worker.\n- Remind Dad about snacks."
        result = self._fill(monkeypatch, ReportNotesFill(actions_required=text))
        assert result.actions_required == text

    def test_sentences(self):
        assert llm._sentences('One. Two! Three? "Four." Five') == [
            "One.",
            "Two!",
            "Three?",
            '"Four."',
            "Five",
        ]
        assert llm._sentences("Dad said \"hi\". Then left.") == [
            'Dad said "hi".',
            "Then left.",
        ]

    def test_different_text_is_left_alone(self, monkeypatch):
        result = self._fill(
            monkeypatch,
            ReportNotesFill(observations="Played with lego.", activities="Drawing."),
        )
        assert (result.observations, result.activities) == ("Played with lego.", "Drawing.")

    def test_a_non_attendance_report_has_no_hidden_box_filled(self, monkeypatch):
        result = self._fill(
            monkeypatch,
            ReportNotesFill(
                observations="Staff waited 30 minutes.",
                activities="Painting.",
                departure_summary="Left.",
                timekeeping="Mum did not arrive.",
                food_provision="Snack.",
            ),
            report_type="NON_ATTENDANCE",
        )
        assert result.observations == "Staff waited 30 minutes."
        for field in ("activities", "departure_summary") + llm.REPORT_TEMPLATE_FIELDS:
            assert getattr(result, field) == "", field


def test_the_graph_returns_the_boxes_under_analysis(monkeypatch):
    """The factory's invoke route returns `analysis`; that is where this goes."""
    monkeypatch.setattr(
        notes_agent,
        "fill_report_from_notes",
        lambda payload: ReportNotesFill(observations=payload["notes"]),
    )
    graph = get_agent("report-agent.notes")
    result = asyncio.run(
        graph.ainvoke(
            {"email": {"notes": "Played well."}},
            config={"configurable": {"thread_id": "t"}},
        )
    )
    assert result["analysis"]["observations"] == "Played well."
    assert set(result["analysis"]) == set(REPORT_NOTE_FIELDS)


# ── nothing in the notes goes missing unsaid ─────────────────────────────────


@pytest.fixture
def model(monkeypatch):
    """Stands in for ChatOpenAI: gives the answers in turn, records each ask."""
    import langchain_openai

    class Model:
        asks: list[dict] = []
        answers: list = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def with_structured_output(self, schema, **kwargs):
            assert schema is ReportNotesFill
            self.kwargs["structured"] = kwargs
            return self

        def invoke(self, messages):
            Model.asks.append({**self.kwargs, "text": messages[-1].content})
            answer = Model.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", Model)
    monkeypatch.setattr(llm.settings, "openai_api_key", "sk-real-looking")
    monkeypatch.setattr(llm.settings, "openai_model", "shared-model")
    monkeypatch.setattr(llm.settings, "report_openai_model", "report-model")
    return Model


NOTES = '10.05 jigsaw. K said "I like this one". 10.30 snack'
FULL = ReportNotesFill(
    observations='At 10:05 K did a jigsaw. K said, "I like this one."',
    food_provision="At 10:30 K had a snack.",
)


def test_a_complete_answer_is_asked_for_once_from_the_report_model(model):
    model.answers = [FULL.model_copy()]
    assert fill_report_from_notes({"notes": NOTES}) == FULL
    assert len(model.asks) == 1
    assert model.asks[0]["model"] == "report-model"
    assert "temperature" not in model.asks[0]
    # gpt-6-luna refuses function calling while it reasons.
    assert model.asks[0]["structured"] == {"method": "json_schema"}


def test_an_empty_report_model_falls_back_to_the_shared_one(model, monkeypatch):
    monkeypatch.setattr(llm.settings, "report_openai_model", "")
    model.answers = [FULL.model_copy()]
    fill_report_from_notes({"notes": NOTES})
    assert model.asks[0]["model"] == "shared-model"


def test_only_what_went_missing_is_added_back(model):
    model.answers = [
        ReportNotesFill(observations="At 10:05 K did a jigsaw."),
        ReportNotesFill(
            observations='K did a jigsaw at 10.05. K said, "I like this one."',
            food_provision="At 10:30 K had a snack. K was happy.",
        ),
    ]
    result = fill_report_from_notes({"notes": NOTES})
    assert result == ReportNotesFill(
        observations='At 10:05 K did a jigsaw. K said, "I like this one."',
        food_provision="At 10:30 K had a snack.",
    )
    assert "10.30" in model.asks[1]["text"]
    assert "10.05" not in model.asks[1]["text"]
    # Bounded, so both answers fit in the report agent's 90 seconds.
    assert model.asks[1]["timeout"] == llm._REPAIR_TIMEOUT_SECONDS
    assert llm._REPAIR_IF_WITHIN_SECONDS + llm._REPAIR_TIMEOUT_SECONDS < 90


@pytest.mark.parametrize("second", [ReportNotesFill(), RuntimeError("model down")])
def test_what_is_still_missing_is_said_in_the_draft(model, second):
    model.answers = [ReportNotesFill(observations="At 10:05 K did a jigsaw."), second]
    result = fill_report_from_notes({"notes": NOTES})
    assert result.observations == (
        "At 10:05 K did a jigsaw. [Please check: the time 10.30 and something "
        "that was said in your notes may be missing here.]"
    )


def test_a_slow_first_answer_is_not_asked_again_but_still_says_so(model, monkeypatch):
    monkeypatch.setattr(llm, "_REPAIR_IF_WITHIN_SECONDS", -1.0)
    model.answers = [ReportNotesFill(observations="At 10:05 K did a jigsaw.")]
    assert "[Please check:" in fill_report_from_notes({"notes": NOTES}).observations
    assert len(model.asks) == 1


@pytest.mark.parametrize(
    ("notes", "text", "lost"),
    [
        ("came 1.55pm", "Arrived at 13:55.", []),
        ("came 9.40", "Arrived at 09:40.", []),
        ("came 9.40", "Arrived at 09:45.", ["9.40"]),
        ("paid £2.50, on 04.01.2027", "", []),
        ('"Jane made me pancakes"', '"[the foster carer] made me pancakes"', []),
        ("\u201cI don\u2019t want to go\u201d", '"I don\'t want to go."', []),
        ('"I had it first"', "K shouted.", ['"I had it first"']),
        ("", "anything 10:00", []),
    ],
)
def test_what_counts_as_lost(notes, text, lost):
    assert llm._lost_from_notes(notes, text) == lost


def test_a_missing_quote_is_not_repeated_in_case_it_names_a_carer(model):
    model.answers = [ReportNotesFill(), ReportNotesFill()]
    result = fill_report_from_notes({"notes": 'Leo: "I love you Jane"'})
    assert "Jane" not in result.observations
    assert "something that was said" in result.observations


@pytest.mark.parametrize(
    ("notes", "drafted", "expected"),
    [
        # Reported speech keeps its words and loses the marks.
        ("mum told him we dont push", 'Mum said, "we dont push".', "Mum said, we dont push."),
        # Really quoted in the notes, in any style of mark: left alone.
        ('A said "hi mum"', 'A said, "Hi Mum."', 'A said, "Hi Mum."'),
        ("A said 'I don't like peas'", 'A said "I don\'t like peas".', 'A said "I don\'t like peas".'),
        ("A said \u201chi mum\u201d", 'A said "hi mum".', 'A said "hi mum".'),
        # A carer's name taken out does not make it a different quote.
        ('"Jane made me pancakes"', '"[the foster carer] made me pancakes"', '"[the foster carer] made me pancakes"'),
        # The supervisor's prompt to check is not speech.
        ("A upset??", '[Unclear, please check: "A upset??"]', '[Unclear, please check: "A upset??"]'),
    ],
)
def test_only_what_the_notes_quoted_is_in_quotation_marks(model, notes, drafted, expected):
    model.answers = [ReportNotesFill(observations=drafted)]
    assert fill_report_from_notes({"notes": notes}).observations == expected
