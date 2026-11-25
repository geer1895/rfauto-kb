"""Plain text and Markdown: the simplest document connector.

Markdown is cut on headings (a document asset plus one asset per section, with
the heading path kept). Plain text is cut on blank-line paragraphs. Nothing is
ever cut in the middle of a line by a character counter: an oversized paragraph
is split at sentence boundaries first.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from ..contracts import AssetDraft, ExtractContext, FileRecord, Level
from ..textutil import text_hash
from .catalog import catalog_fields

MAX_CHARS = 6000
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SENTENCE_END = re.compile(r"(?<=[。！？；.!?;])\s+")


def split_markdown(text: str) -> list[tuple[list[str], str, int, int]]:
    """Return (heading path, body, start line, end line) for every section."""
    sections: list[tuple[list[str], str, int, int]] = []
    stack: list[tuple[int, str]] = []
    current: tuple[list[str], list[str], int] | None = None
    in_fence = False
    number = 0
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
        heading = None if in_fence else _HEADING.match(line)
        if heading:
            if current is not None:
                sections.append((current[0], "\n".join(current[1]), current[2], number - 1))
            level, title = len(heading.group(1)), heading.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            current = ([item[1] for item in stack], [], number)
        elif current is not None:
            current[1].append(line)
        elif line.strip():
            current = ([], [line], number)
    if current is not None:
        sections.append((current[0], "\n".join(current[1]), current[2], number))
    return [
        (path, body.strip(), start, end)
        for path, body, start, end in sections
        if body.strip()
    ]


def split_paragraphs(text: str, max_chars: int = MAX_CHARS) -> list[str]:
    """Cut running text into pieces no longer than max_chars, on boundaries."""
    pieces: list[str] = []
    buffer = ""
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) > max_chars:
            if buffer:
                pieces.append(buffer.strip())
                buffer = ""
            pieces.extend(_split_long(paragraph, max_chars))
            continue
        if len(buffer) + len(paragraph) + 2 > max_chars:
            pieces.append(buffer.strip())
            buffer = paragraph
        else:
            buffer = f"{buffer}\n\n{paragraph}" if buffer else paragraph
    if buffer.strip():
        pieces.append(buffer.strip())
    return pieces


def _split_long(paragraph: str, max_chars: int) -> list[str]:
    parts: list[str] = []
    buffer = ""
    for sentence in _SENTENCE_END.split(paragraph):
        if len(sentence) > max_chars:
            if buffer:
                parts.append(buffer.strip())
                buffer = ""
            parts.extend(sentence[i : i + max_chars] for i in range(0, len(sentence), max_chars))
            continue
        if len(buffer) + len(sentence) + 1 > max_chars:
            parts.append(buffer.strip())
            buffer = sentence
        else:
            buffer = f"{buffer} {sentence}" if buffer else sentence
    if buffer.strip():
        parts.append(buffer.strip())
    return [part for part in parts if part]


class TextConnector:
    id = "text"
    version = "1"
    extensions = ("md", "markdown", "txt", "text", "rst", "log", "adoc", "org")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        text = ctx.read_text().strip()
        if not text:
            return  # an empty extraction is not a success; the pipeline records it as such
        is_markdown = rec.ext in ("md", "markdown")
        level = Level.DOCUMENT if is_markdown else Level.PARSED
        base = catalog_fields(rec)
        if is_markdown:
            sections = [
                (path, body, number)
                for number, (path, body, _s, _e) in enumerate(split_markdown(text), start=1)
            ]
        else:
            sections = [
                ([], body, number) for number, body in enumerate(split_paragraphs(text), start=1)
            ]
        outline = [path[-1] for path, _body, _n in sections if path]
        fields = {**base, "n_chars": len(text), "n_sections": len(sections)}
        if outline:
            fields["outline"] = outline[:200]
        yield AssetDraft(
            kind="document",
            title=_display_name(rec),
            locator="root",
            text="\n".join(outline) if outline else text[:1500],
            fields=fields,
            tags=["document", rec.ext],
            level=level,
            evidence={"text_sha256": text_hash(text)},
        )
        for path, body, number in sections:
            title = " > ".join(path) if path else f"{_display_name(rec)} (part {number})"
            for part, chunk in enumerate(split_paragraphs(body), start=1):
                if part > 1:
                    title = f"{title} [{part}]"
                yield AssetDraft(
                    kind="section",
                    title=title,
                    locator=f"s{number}" + (f".{part}" if part > 1 else ""),
                    text=chunk,
                    fields={**base, "heading_path": path, "ordinal": number},
                    tags=["section", rec.ext],
                    level=level,
                    evidence={"text_sha256": text_hash(chunk)},
                    parent="root",
                )


def _display_name(rec: FileRecord) -> str:
    return rec.name.rsplit(".", 1)[0] if "." in rec.name else rec.name
