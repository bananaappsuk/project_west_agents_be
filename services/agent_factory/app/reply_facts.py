"""What a drafted reply may state about the centre, and a check that it did.

A drafting model asked about opening hours, and told nothing about them, will
supply some. The reply then reads as the centre's own word to a parent. So the
model is given the facts and told to state no others, and the draft is checked
afterwards: a prompt is a request, and this is the part that holds.
"""

from __future__ import annotations

import re

from .config import settings

_PLACEHOLDER = re.compile(r"\[[^\]\n]{2,60}\]")
_CLOCK = re.compile(
    r"\b(\d{1,2})[:.](\d{2})(?![./]?\d)\s?(am|pm)?|\b(\d{1,2})\s?(am|pm)\b",
    re.IGNORECASE,
)
_MONEY = re.compile(r"£\s?\d[\d,]*(?:\.\d{2})?")


def prompt_block() -> str:
    """Appended to the system prompt wherever a reply is drafted."""
    return (
        "\n\nRules for any suggested reply. It is sent in the centre's name.\n"
        "The only facts about the centre that you know are these:\n"
        f"{settings.centre_facts}\n"
        "State nothing else about the centre: no other hours, prices, parking, "
        "availability, waiting times, dates or arrangements. When asked about "
        "something not listed, say that a member of the team will confirm it. "
        "Never agree to, promise or confirm a booking, a change or a cancellation. "
        "Never write a placeholder such as [Your Name]; sign off as "
        "'Project West'."
    )


def _minutes(text: str) -> set[int]:
    found = set()
    for hour, minute, half, bare_hour, bare_half in _CLOCK.findall(text or ""):
        h, m = int(hour or bare_hour), int(minute or 0)
        suffix = (half or bare_half).lower()
        if suffix:
            h = h % 12 + (12 if suffix == "pm" else 0)
        if h < 24 and m < 60:
            found.add(h * 60 + m)
    return found


def _money(text: str) -> set[str]:
    return {m.replace(" ", "").replace(",", "") for m in _MONEY.findall(text or "")}


def problems(reply: str, message: str = "") -> list[str]:
    """Why this draft must be read by a person before it goes anywhere.

    A time or a price is fine when it is one of the centre's own or when the
    person writing in used it first.
    """
    known = f"{settings.centre_facts}\n{message}"
    found = []
    if _PLACEHOLDER.search(reply or ""):
        found.append("placeholder")
    if _minutes(reply) - _minutes(known):
        found.append("unsupplied_time")
    if _money(reply) - _money(known):
        found.append("unsupplied_price")
    return found


def tidy(reply: str) -> str:
    """Replace a signature placeholder with the centre's name."""
    lines = []
    for line in (reply or "").split("\n"):
        if _PLACEHOLDER.fullmatch(line.strip()):
            if not any("project west" in kept.lower() for kept in lines[-3:]):
                lines.append("Project West")
            continue
        lines.append(line)
    return "\n".join(lines).strip()
