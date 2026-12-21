from __future__ import annotations

import pytest

from design_kb.textutil import fts_query, make_snippet, match_terms, token_string, tokenize


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2.4GHz", ["2.4", "ghz"]),
        ("S11_db_max", ["s", "11", "s11", "db", "max"]),
        ("Wilkinson", ["wilkinson"]),
        ("1e-3", ["1e-3"]),
        ("滤波器", ["滤", "波", "器", "滤波", "波器"]),
        ("arm_len_mm = 18.1", ["arm", "len", "mm", "18.1"]),
        ("", []),
    ],
)
def test_tokenize(text: str, expected: list[str]) -> None:
    assert tokenize(text) == expected


def test_query_terms_are_never_unquoted_syntax_and_stop_words_are_left_out() -> None:
    # Operators in the user's text must not be able to change the MATCH grammar:
    # they are tokenized like any other word and quoted.
    assert fts_query("NEAR(a b) OR NOT x ") == '"near" OR "b" OR "x"'
    assert fts_query('"unbalanced ') == '"unbalanced"'

    # A question in plain words asks for what its words mean, not for "the" and "of".
    assert match_terms("What is the width of the arm?") == ['"width"', '"arm"']
    assert match_terms("the width of the arm ") == ['"width"', '"arm"']  # closed with a space: no prefix
    assert match_terms("功分器的隔离度") == ['"功"', '"分"', '"器"', '"隔"', '"离"', '"度"', '"功分"', '"分器"', '"隔离"', '"离度"']
    assert match_terms("what is it") == ['"what"', '"is"', '"it"*']  # nothing else to look for: the words stay
    assert fts_query("2.4 GHz") == '"2.4" OR "ghz"*'  # the last word still matches by prefix
    assert fts_query("   ") == ""
    assert fts_query("滤波") == '"滤" OR "波" OR "滤波"'
    # A prefix only when the user may have stopped mid-word, not after punctuation.
    assert fts_query("wilkinson)") == '"wilkinson"'


def test_snippet_centres_on_the_match_and_marks_cuts() -> None:
    text = "x " * 300 + "impedance matching" + " y" * 300
    snippet = make_snippet(text, "impedance")
    assert snippet.startswith("…") and snippet.endswith("…")
    assert "impedance matching" in snippet
    assert make_snippet("short text", "short") == "short text"


def test_token_string_round_trips_through_whitespace_split() -> None:
    assert token_string("S11 滤波").split() == ["s", "11", "s11", "滤", "波", "滤波"]
