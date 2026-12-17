"""Which way a call went, as the call prompt tells the model.

These exist because of a defect found in production data. An outgoing call --
Project West ringing a family -- was summarised as "Gussie contacted Project
West". The model was never told the direction, and the prompt described every
call as inbound, so it could only ever write the call one way round.

The voice agent now sends the direction the phone system recorded, and the
call prompt states it in words. The email prompt is not touched.

All data is synthetic.

    .venv/Scripts/python.exe -m pytest tests/ -q
"""

from __future__ import annotations

import inspect

import pytest

from app import llm
from app.llm import CallAnalysis, _direction_line


@pytest.mark.parametrize(
    "direction,expected",
    [
        ("outbound", "Direction: Outgoing"),
        ("inbound", "Direction: Incoming"),
        (" Outbound ", "Direction: Outgoing"),
        ("", "Direction: not known"),
        (None, "Direction: not known"),
        ("sideways", "Direction: not known"),
    ],
)
def test_the_direction_line(direction, expected):
    assert _direction_line({"direction": direction}).startswith(expected)


def test_a_call_with_no_direction_key_is_not_known():
    """Anything that sends no direction at all reads as not known, rather
    than failing or being taken as incoming."""
    assert _direction_line({}).startswith("Direction: not known")
    assert _direction_line(None).startswith("Direction: not known")


def test_an_outgoing_call_says_project_west_rang():
    line = _direction_line({"direction": "outbound"})
    assert "Project West rang the other party" in line
    assert "did not ring Project West" in line


class _FakeModel:
    """Stands in for ChatOpenAI and records the messages it is given."""

    seen: list = []

    def __init__(self, *args, **kwargs):
        pass

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        _FakeModel.seen = messages
        return CallAnalysis(
            summary="s", priority="Low", risk="Low", sentiment="Neutral",
            needs_reply=False, confidence=0.5,
        )


@pytest.mark.parametrize(
    "direction,expected",
    [("outbound", "Direction: Outgoing"), ("inbound", "Direction: Incoming"), ("", "Direction: not known")],
)
def test_the_call_prompt_carries_the_direction(monkeypatch, direction, expected):
    import langchain_openai

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", _FakeModel)
    llm._analyze_call_llm({
        "caller": "Fictional Person", "phone": "01000 000000", "agent": "Reception",
        "duration": "1:00", "call_date": "2026-12-02", "transcript": "SYNTHETIC.",
        "direction": direction,
    })
    system, human = (m.content for m in _FakeModel.seen)
    assert expected in human
    # The prompt no longer describes every call as inbound.
    assert "recorded inbound phone calls" not in system
    assert "incoming and outgoing" in system


# ── the mail agent is not touched ───────────────────────────────────────────
def test_the_email_prompt_is_not_given_a_direction():
    """The direction is a fact about a phone call. Wired into the email
    analysis, somebody has to come here and say so."""
    assert "_direction_line" in inspect.getsource(llm._analyze_call_llm)
    assert "_direction_line" not in inspect.getsource(llm.analyze_email)
    assert "_direction_line" not in inspect.getsource(llm._analyze_llm)
