from __future__ import annotations

from design_kb.connectors.text import _split_long, split_markdown, split_paragraphs

MD = """# Top

intro

## Arm

first

### Detail

nested body

```python
# not a heading
x = 1
```

## Results
last
"""


def test_markdown_sections_keep_the_heading_path_and_line_numbers() -> None:
    sections = split_markdown(MD)
    assert [(path, start, end) for path, _body, start, end in sections] == [
        (["Top"], 1, 4),  # starts at the heading line
        (["Top", "Arm"], 5, 8),
        (["Top", "Arm", "Detail"], 9, 17),
        (["Top", "Results"], 18, 19),
    ]
    assert sections[1][1] == "first"
    assert "nested body" in sections[2][1]
    assert "# not a heading" in sections[2][1]  # the fenced block stays inside "Detail"


def test_paragraphs_are_never_cut_mid_sentence() -> None:
    sentence = "The quick brown fox jumps over the lazy dog. " * 5  # 225 chars
    pieces = split_paragraphs(" ".join([sentence] * 4), max_chars=300)
    assert all(len(piece) <= 300 for piece in pieces)
    assert all(piece.rstrip().endswith(".") for piece in pieces)
    assert "".join(p.replace(" ", "") for p in pieces) == "".join([sentence] * 4).replace(" ", "")

    one_line = "x" * 2500
    assert _split_long(one_line, 1000) == ["x" * 1000, "x" * 1000, "x" * 500]


def test_empty_paragraphs_are_dropped() -> None:
    assert split_paragraphs("a\n\n\n\n   \n\nb") == ["a\n\nb"]
