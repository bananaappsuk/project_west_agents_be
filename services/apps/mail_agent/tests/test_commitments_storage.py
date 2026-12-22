"""Commitments crossing the boundary from the agent factory into this service.

The factory extracts and guards them (`llm._tidy_commitments`, which drops any
entry whose quote it cannot find in the transcript). What this file covers is
everything after that: the dicts that arrive over HTTP, normalised by
`commitments.commitments_of` on the way into the column, and read back out by
`schemas._commitments` on the way to a screen.

Both ends whitelist, deliberately, and these tests assert both. A column written
by one version of this service is read by the next, so "the writer already
checked" is not a property the reader can rely on.

    .venv/Scripts/python.exe -m pytest tests/test_commitments_storage.py -q
"""

from __future__ import annotations

from app.commitments import MAX_ITEMS, commitments_of, open_commitments


def c(**kw) -> dict:
    base = {
        "what": "confirm the Friday session",
        "owner": "US",
        "owner_name": "",
        "due": "2026-12-04",
        "quote": "I'll confirm the Friday session",
    }
    return {**base, **kw}


# ── into the column ─────────────────────────────────────────────────────────

def test_a_well_formed_commitment_survives_intact():
    [out] = commitments_of({"commitments": [c()]})
    assert out == {
        "what": "confirm the Friday session",
        "owner": "US",
        "owner_name": "",
        "due": "2026-12-04",
        "quote": "I'll confirm the Friday session",
    }


def test_the_key_order_is_fixed():
    [out] = commitments_of({"commitments": [c()]})
    assert list(out) == ["what", "owner", "owner_name", "due", "quote"]


def test_an_analysis_with_no_commitments_gives_an_empty_list():
    assert commitments_of({}) == []
    assert commitments_of({"commitments": None}) == []
    assert commitments_of({"commitments": "not a list"}) == []
    assert commitments_of({"commitments": []}) == []


def test_junk_entries_are_dropped_not_stored():
    out = commitments_of({"commitments": ["a string", None, 7, [], c()]})
    assert len(out) == 1


def test_an_entry_without_what_or_quote_is_dropped():
    assert commitments_of({"commitments": [c(what="")]}) == []
    assert commitments_of({"commitments": [c(quote="")]}) == []
    assert commitments_of({"commitments": [c(what="   ")]}) == []


def test_an_unknown_owner_reads_as_unclear_and_the_promise_is_kept():
    """A new owner value upstream must not silently become US. It also must not
    cost the commitment: the promise is still real and the quote still says
    who made it."""
    [out] = commitments_of({"commitments": [c(owner="PROJECT_WEST")]})
    assert out["owner"] == "UNCLEAR"
    assert out["what"] == "confirm the Friday session"


def test_an_owner_is_accepted_case_insensitively():
    [out] = commitments_of({"commitments": [c(owner="us")]})
    assert out["owner"] == "US"


def test_a_missing_owner_reads_as_unclear():
    entry = c()
    del entry["owner"]
    [out] = commitments_of({"commitments": [entry]})
    assert out["owner"] == "UNCLEAR"


def test_a_field_added_upstream_does_not_reach_the_column():
    """The whitelist. A key the factory starts sending must not land in a column
    nobody decided it should land in."""
    [out] = commitments_of({"commitments": [c(confidence=0.9, sentiment="Cross")]})
    assert "confidence" not in out
    assert "sentiment" not in out


def test_the_list_is_bounded():
    out = commitments_of({"commitments": [c(what=f"thing {i}") for i in range(80)]})
    assert len(out) == MAX_ITEMS


def test_runaway_prose_is_trimmed():
    [out] = commitments_of({"commitments": [c(what="W" * 900, quote="Q" * 900)]})
    assert len(out["what"]) == 200
    assert len(out["quote"]) == 400


# ── what we owe ─────────────────────────────────────────────────────────────

def test_open_commitments_are_ours_only():
    """What the other party undertook is context for a coordinator, not work
    for the centre."""
    out = open_commitments([
        c(what="ours", owner="US"),
        c(what="theirs", owner="THEM"),
        c(what="unknown", owner="UNCLEAR"),
    ])
    assert [x["what"] for x in out] == ["ours"]


def test_open_commitments_sort_soonest_first_with_undated_last():
    """An undated promise is the easiest kind to forget, so it stays on the
    list; it simply cannot be ranked against the dated ones."""
    out = open_commitments([
        c(what="later", due="2026-12-20"),
        c(what="undated", due=""),
        c(what="sooner", due="2026-12-04"),
    ])
    assert [x["what"] for x in out] == ["sooner", "later", "undated"]


def test_open_commitments_tolerates_rubbish():
    assert open_commitments(None) == []
    assert open_commitments("nonsense") == []
    assert open_commitments([None, "x", {}, {"owner": "US"}]) == []


# ── back out to a screen ────────────────────────────────────────────────────

def test_the_serializer_reads_the_column_back():
    from app.schemas import _commitments

    class Row:
        commitments = [c()]

    [out] = _commitments(Row())
    assert out["what"] == "confirm the Friday session"
    assert out["quote"] == "I'll confirm the Friday session"


def test_the_serializer_always_carries_the_quote():
    """Not optional in the payload: a promise shown without the words it rests
    on cannot be told from one the model inferred."""
    from app.schemas import _commitments

    class Row:
        commitments = [c()]

    [out] = _commitments(Row())
    assert "quote" in out


def test_the_serializer_survives_a_malformed_column():
    """A row written by a different version, or by hand. Costs the panel, not
    the page."""
    from app.schemas import _commitments

    for value in (None, "nonsense", 7, [None, "x", 3], [{}], [{"what": ""}]):
        class Row:
            commitments = value

        assert _commitments(Row()) == [], value


def test_a_row_predating_the_column_serialises_as_nothing():
    """A NULL column, which is what every row analysed before the migration
    holds. Spelled as None rather than a missing attribute: the attribute is
    declared on the model and so always exists, and the mail agent reads it
    directly because dynamic lookup is forbidden in its `app/`."""
    from app.schemas import _commitments

    class Row:
        commitments = None

    assert _commitments(Row()) == []


# ── the two copies must not drift ───────────────────────────────────────────
#
# `app/commitments.py` is duplicated into both services, as `case_review` and
# `crm_sync` are: they deploy separately and share no library. The prose
# differs between the copies on purpose -- each has to read correctly in the
# service it sits in, exactly as `case_review`'s docstrings do -- so this
# compares the code and ignores the module docstring.
#
# Without it the duplication is a promise nobody checks. A coordinator reading
# one queue and then the other must be shown the same judgement, and a fix
# applied to one copy and forgotten in the other is the quiet way that stops
# being true.


def test_the_voice_agent_carries_the_same_commitments_code():
    import ast
    from pathlib import Path

    import pytest

    here = Path(__file__).resolve().parent.parent / "app" / "commitments.py"
    there = here.parent.parent.parent / "voice_agent" / "app" / "commitments.py"
    if not there.exists():
        pytest.skip("the voice agent is not in this checkout")

    def code(path: Path) -> str:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        first = tree.body[0] if tree.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(getattr(first, "value", None), ast.Constant)
            and isinstance(first.value.value, str)
        ):
            tree.body = tree.body[1:]
        return ast.dump(tree)

    assert code(here) == code(there), (
        "app/commitments.py has drifted between the two services; apply the "
        "change to both copies"
    )
