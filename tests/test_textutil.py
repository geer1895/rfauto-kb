from __future__ import annotations

import pytest

from design_kb.textutil import fts_query, make_snippet, token_string, tokenize


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2.4GHz", ["2.4", "ghz"]),
        ("S11_db_max", ["s", "11", "db", "max"]),
        ("Wilkinson", ["wilkinson"]),
        ("1e-3", ["1e-3"]),
        ("滤波器", ["滤", "波", "器", "滤波", "波器"]),
        ("arm_len_mm = 18.1", ["arm", "len", "mm", "18.1"]),
        ("", []),
    ],
)
def test_tokenize(text: str, expected: list[str]) -> None:
    assert tokenize(text) == expected


def test_query_is_a_conjunction_of_tokens() -> None:
    assert fts_query("2.4 GHz") == '"2.4" AND "ghz"*'
    assert fts_query("wilkinson ") == '"wilkinson"'
    assert fts_query("   ") == ""


def test_query_tokens_are_never_unquoted_syntax() -> None:
    # Operators in the user's text must not be able to change the MATCH grammar:
    # they are tokenized like any other word and quoted.
    assert fts_query("NEAR(a b) OR NOT x ") == '"near" AND "a" AND "b" AND "or" AND "not" AND "x"'
    assert fts_query('"unbalanced ') == '"unbalanced"'
    # A prefix only when the user may have stopped mid-word, not after punctuation.
    assert fts_query("wilkinson)") == '"wilkinson"'
    assert fts_query("滤波") == '"滤" AND "波" AND "滤波"'


def test_snippet_centres_on_the_match_and_marks_cuts() -> None:
    text = "x " * 300 + "impedance matching" + " y" * 300
    snippet = make_snippet(text, "impedance")
    assert snippet.startswith("…") and snippet.endswith("…")
    assert "impedance matching" in snippet
    assert make_snippet("short text", "short") == "short text"


def test_token_string_round_trips_through_whitespace_split() -> None:
    assert token_string("S11 滤波").split() == ["s", "11", "滤", "波", "滤波"]
