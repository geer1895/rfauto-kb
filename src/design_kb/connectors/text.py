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

MAX_CHARS = 6000  # one section block, cut on sentence boundaries
MAX_INDEXED_CHARS = 400_000  # per file: beyond this only the head and tail are indexed
HEAD_TAIL = 200_000
MAX_SECTIONS = 120  # per file; the rest is counted and reported, not indexed
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SENTENCE_END = re.compile(r"(?<=[。！？；])(?!$)\s*|(?<=[.!?;])\s+")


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
    version = "3"
    extensions = ("md", "markdown", "txt", "text", "rst", "log", "adoc", "org")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        is_markdown = rec.ext in ("md", "markdown")
        level = Level.DOCUMENT if is_markdown else Level.PARSED
        base = catalog_fields(rec)

        # For very large files (e.g. multi-hundred-MB logs), seek head and tail
        # bytes directly instead of loading the entire file into memory.
        byte_limit = 2 * HEAD_TAIL
        if rec.size > byte_limit and rec.path is not None and rec.path.is_file():
            with open(rec.path, "rb") as handle:
                head_raw = handle.read(HEAD_TAIL)
                handle.seek(max(HEAD_TAIL, rec.size - HEAD_TAIL))
                tail_raw = handle.read(HEAD_TAIL)
            from ..textutil import decode_text_bytes

            head_text = decode_text_bytes(head_raw, errors="replace").removeprefix("\ufeff")
            tail_text = tail_raw.decode("utf-8", errors="replace")
            if not head_text.strip() and not tail_text.strip():
                return
            oversized = True
            total_chars = rec.size
            text_sample = head_text + "\n" + tail_text
            blocks: list[tuple[str, list[str], str]] = []
            for marker, piece in (("head", head_text[:HEAD_TAIL]), ("tail", tail_text[-HEAD_TAIL:])):
                blocks.extend((marker, path, body) for path, body in _sections(piece, is_markdown))
        else:
            text = ctx.read_text().lstrip("\ufeff").strip()
            if not text:
                return  # an empty extraction is not a success; the pipeline records it as such
            oversized = len(text) > MAX_INDEXED_CHARS
            total_chars = len(text)
            text_sample = text
            blocks = []
            if oversized:
                for marker, piece in (("head", text[:HEAD_TAIL]), ("tail", text[-HEAD_TAIL:])):
                    blocks.extend((marker, path, body) for path, body in _sections(piece, is_markdown))
            else:
                blocks.extend(("", path, body) for path, body in _sections(text, is_markdown))

        dropped = max(0, len(blocks) - MAX_SECTIONS)
        blocks = blocks[:MAX_SECTIONS]

        outline = [path[-1] for _marker, path, _body in blocks if path]
        fields: dict = {
            **base,
            "n_chars": total_chars,
            "n_sections": len(blocks),
            "truncated": oversized,
            "indexed_chars": min(total_chars, 2 * HEAD_TAIL) if oversized else total_chars,
        }
        if dropped:
            fields["sections_dropped"] = dropped
        if outline:
            fields["outline"] = outline[:200]
        yield AssetDraft(
            kind="document",
            title=_display_name(rec),
            locator="root",
            text="\n".join(outline) if outline else text_sample[:1500],
            fields=fields,
            tags=["document", rec.ext],
            level=level,
            evidence={"text_sha256": text_hash(text_sample)},
        )
        for number, (marker, path, body) in enumerate(blocks, start=1):
            base_title = " > ".join(path) if path else f"{_display_name(rec)} (part {number})"
            if marker:
                base_title = f"[{marker}] {base_title}"
            for part, chunk in enumerate(split_paragraphs(body), start=1):
                chunk_title = f"{base_title} [{part}]" if part > 1 else base_title
                yield AssetDraft(
                    kind="section",
                    title=chunk_title,
                    locator=f"s{number}" + (f".{part}" if part > 1 else ""),
                    text=chunk,
                    fields={**base, "heading_path": path, "ordinal": number, "part_of": marker or None},
                    tags=["section", rec.ext, *([marker] if marker else [])],
                    level=level,
                    evidence={"text_sha256": text_hash(chunk)},
                    parent="root",
                )


def _sections(text: str, is_markdown: bool) -> list[tuple[list[str], str]]:
    if is_markdown:
        return [(path, body) for path, body, _start, _end in split_markdown(text)]
    return [([], body) for body in split_paragraphs(text)]


def _display_name(rec: FileRecord) -> str:
    return rec.name.rsplit(".", 1)[0] if "." in rec.name else rec.name
