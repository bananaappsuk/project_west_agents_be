"""The typed-notes agent: a suggested write-up of what is already in the boxes.

What is pinned is what keeps it safe: the supervisor's text is never lost,
changed in its facts, or half moved, whatever the model answers.

No test calls OpenAI. All data is synthetic.
"""

from __future__ import annotations

import asyncio

import pytest

from app import report_typed
from app.registry import REGISTRY
from app.report_typed import TypedAnswer, TypedPiece, _not_faithful, _settle, draft_from_typed
from app.runtime import get_agent


def _answer(*pieces):
    return TypedAnswer(pieces=[TypedPiece(from_box=f, to_box=t, text=x) for f, t, x in pieces])


def test_it_is_registered_beside_the_other_report_agents():
    for agent_id in ("report-agent.typed", "report-agent.notes", "report-agent.qa"):
        assert agent_id in REGISTRY


@pytest.mark.parametrize("key", ["", "dummy"])
def test_without_a_real_key_nothing_is_drafted(monkeypatch, key):
    monkeypatch.setattr(report_typed.settings, "openai_api_key", key)
    assert draft_from_typed({"boxes": {"observations": "played"}}).drafted is False


def test_empty_boxes_never_reach_the_model(monkeypatch):
    monkeypatch.setattr(report_typed.settings, "openai_api_key", "sk-real-looking")
    monkeypatch.setattr(report_typed, "_typed_llm", lambda *a: pytest.fail("called"))
    for payload in ({}, {"boxes": {"observations": "  ", "status": "x"}}, {"boxes": None}):
        assert draft_from_typed(payload).drafted is False


def test_a_write_up_is_a_suggestion_for_its_own_box():
    out = _settle(
        {"arrival_summary": "mum came 9.50"},
        _answer(("arrival_summary", "arrival_summary", "Mum arrived at 09:50.")),
    )
    assert out.suggestions == {"arrival_summary": "Mum arrived at 09:50."}
    assert out.groups == [["arrival_summary"]]


def test_unchanged_text_suggests_nothing():
    text = "Mum arrived at 09:50.\nShe sat down."
    out = _settle(
        {"observations": text},
        _answer(("observations", "observations", "Mum arrived at 09:50. She sat down.")),
    )
    assert out.drafted and not out.suggestions and not out.kept_as_written


def test_boxes_that_share_moved_text_are_one_group():
    out = _settle(
        {
            "observations": "mum came 9.50. played lego",
            "food_provision": "2 juice",
        },
        _answer(
            ("observations", "arrival_summary", "Mum arrived at 9:50."),
            ("observations", "observations", "They played with Lego."),
            ("food_provision", "food_provision", "There were two juices."),
        ),
    )
    assert out.groups == [["arrival_summary", "observations"], ["food_provision"]]


def test_a_box_whose_text_all_moves_is_suggested_empty():
    out = _settle(
        {"observations": "2 juice"},
        _answer(("observations", "food_provision", "There were two juices.")),
    )
    assert out.suggestions == {"observations": "", "food_provision": "There were two juices."}
    assert out.groups == [["observations", "food_provision"]]


def test_moved_text_is_added_after_what_the_box_already_says():
    out = _settle(
        {"arrival_summary": "Mum was early.", "observations": "kids came 9.56"},
        _answer(
            ("observations", "arrival_summary", "The children arrived at 9:56."),
            ("arrival_summary", "arrival_summary", "Mum was early."),
        ),
    )
    assert out.suggestions["arrival_summary"] == "Mum was early. The children arrived at 9:56."


def test_a_box_the_model_forgot_stays_as_typed():
    out = _settle(
        {"observations": "played lego", "activities": "jigsaw"},
        _answer(("observations", "observations", "They played with Lego.")),
    )
    assert "activities" not in out.suggestions
    assert out.kept_as_written == ["activities"]


def test_text_from_a_box_that_was_not_typed_in_is_ignored():
    out = _settle(
        {"observations": "They played."},
        _answer(
            ("observations", "observations", "They played."),
            ("handover", "handover", "The carer took them home."),
        ),
    )
    assert not out.suggestions


def test_an_unfaithful_move_moves_nothing():
    out = _settle(
        {"observations": "mum came 9.50, left 11.05"},
        _answer(("observations", "arrival_summary", "Mum arrived at 9:50.")),
    )
    assert not out.suggestions and out.kept_as_written == ["observations"]


@pytest.mark.parametrize(
    "source, target",
    [("concerns_raised", "observations"), ("observations", "concerns_raised")],
)
def test_nothing_moves_into_or_out_of_concerns(source, target):
    out = _settle({source: "sam was quiet"}, _answer((source, target, "Sam was very quiet.")))
    assert list(out.suggestions) == [source]


def test_a_non_attendance_report_never_uses_its_hidden_boxes(monkeypatch):
    monkeypatch.setattr(report_typed.settings, "openai_api_key", "sk-real-looking")
    seen = {}

    def fake(boxes, non_attendance):
        seen.update(boxes)
        return _answer(("observations", "timekeeping", "Dad did not come."))

    monkeypatch.setattr(report_typed, "_typed_llm", fake)
    out = draft_from_typed(
        {
            "boxes": {"observations": "dad didnt come", "activities": "left over"},
            "report_type": "NON_ATTENDANCE",
        }
    )
    assert seen == {"observations": "dad didnt come"}
    assert list(out.suggestions) == ["observations"]


def test_quotation_marks_are_not_invented():
    out = _settle(
        {"observations": "dad told her we share toys"},
        _answer(("observations", "observations", 'Dad told her, "we share toys".')),
    )
    assert '"' not in out.suggestions["observations"]


@pytest.mark.parametrize(
    "original, written, ok",
    [
        ("left 11ish", "They left at about 11:00.", True),
        ("came 1.55pm", "Mum arrived at 13:55.", True),
        ("2 juice", "There were two juices.", True),
        ("k took akuas pen", "K took Akua's pen.", True),
        ("came 9.50", "Mum arrived.", False),
        ("came 9.50", "Mum arrived at 9:55.", False),
        ("mum came", "Mum arrived at 10:00.", False),
        ("2 juice", "There was juice.", False),
        ("juice", "There were 3 juices.", False),
        ('she said "no thank you"', "She refused.", False),
        ("mum came", "The parent, Ms Mensah, arrived.", False),
        ("mum sat and read a book with k then they did a big jigsaw together", "They read.", False),
        ("they played", "They played. They played.", False),
    ],
)
def test_what_counts_as_saying_the_same(original, written, ok):
    assert (_not_faithful(original, written) == "") is ok


def test_the_graph_answers_under_analysis(monkeypatch):
    monkeypatch.setattr(report_typed.settings, "openai_api_key", "sk-real-looking")
    monkeypatch.setattr(
        report_typed,
        "_typed_llm",
        lambda *a: _answer(("observations", "observations", "They played.")),
    )
    out = asyncio.run(
        get_agent("report-agent.typed").ainvoke(
            {"email": {"boxes": {"observations": "played"}}},
            config={"configurable": {"thread_id": "t"}},
        )
    )
    assert out["analysis"]["suggestions"] == {"observations": "They played."}
