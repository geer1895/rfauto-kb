"""Assemble the parts of a document into asset drafts, the same way for every format.

A document connector reads its file and reports a structure: a title, blocks of
running text each under some heading path, tables, figures. This module turns
that structure into assets with the same kinds, fields and limits whatever the
format was, so that a search does not care whether a passage came from a PDF
page, a Word heading or an EPUB chapter:

- ``document``: the whole file, with its outline and counts;
- ``section``: running text under one heading path; long text is split on
  paragraph and sentence boundaries, never by a character counter;
- ``table`` and ``figure``: with the caption that was found next to them.

A page number is recorded when the format has pages (``page`` field, and the
locator starts with it); otherwise an anchor is recorded when the format has
one. What a format cannot say is left out, never guessed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..contracts import AssetDraft, ExtractContext, FileRecord, Level
from ..textutil import text_hash
from .catalog import catalog_fields
from .text import MAX_CHARS, split_paragraphs

MAX_SECTIONS = 6000  # per file; the rest is counted and reported, not indexed
MAX_TABLES = 1500
MAX_FIGURES = 1500
MAX_TABLE_ROWS = 300
MAX_TABLE_COLS = 60
MAX_CELL_CHARS = 500
MAX_OUTLINE = 400
_SHORT_CONTEXT_CHARS = 400
_PREAMBLE_MAX_CHARS = 240
_RF_CONTEXT_TOKEN = re.compile(
    r"(?:"
    r"\b\d+(?:\.\d+)?\s*(?:ghz|mhz|khz|hz)\b"
    r"|\b(?:branch[- ]?line|two[- ]?section|wilkinson|patch|coupler|divider|power\s+divider"
    r"|filter|antenna|balun|hybrid|quadrature|microstrip|cpw|coplanar|waveguide|resonator"
    r"|stub|lna|mixer|oscillator|amplifier|attenuator|phase\s+shifter|switch|substrate"
    r"|ro\d+[a-z]?|fr-?4|rt/?duroid)\b"
    r")",
    re.IGNORECASE,
)


def _context_preamble(doc_title: str, outline: list[str], heading_path: list[str], text: str) -> str:
    """Compact deterministic context prefix for short sections and tables (zero LLM)."""
    low_text = (text or "").lower()
    pieces: list[str] = []
    title_clean = clean_space(doc_title)
    if title_clean and title_clean.lower() not in low_text:
        pieces.append(title_clean)
    heading_clean = " > ".join(clean_space(h) for h in heading_path if clean_space(h))
    if heading_clean and heading_clean.lower() not in low_text:
        if not pieces or heading_clean.lower() != pieces[0].lower():
            pieces.append(heading_clean)
    seen_tok: set[str] = set()
    extra_tokens: list[str] = []
    source = " ".join([title_clean, *outline[:16]])
    for match in _RF_CONTEXT_TOKEN.finditer(source):
        tok = clean_space(match.group(0))
        low_tok = tok.lower()
        if low_tok in seen_tok or low_tok in low_text:
            continue
        if any(low_tok in p.lower() for p in pieces):
            continue
        seen_tok.add(low_tok)
        extra_tokens.append(tok)
        if len(extra_tokens) >= 6:
            break
    if extra_tokens:
        pieces.append(" ".join(extra_tokens))
    return clip(" · ".join(pieces), _PREAMBLE_MAX_CHARS) if pieces else ""


@dataclass
class Part:
    locator: str
    heading_path: list[str]
    text: str
    page: int | None = None
    anchor: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    method: str | None = None  # when this part was read another way than the document as a whole
    caption: str | None = None  # for tables and figures: the caption found next to it


def clean_space(text: str) -> str:
    return " ".join(text.split())


def clip(text: Any, limit: int = MAX_CELL_CHARS) -> str:
    """A cell or caption as plain text of a sane length."""
    shown = clean_space(str(text))
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


def table_rows(rows: Iterable[Iterable[Any]], *, max_rows: int = MAX_TABLE_ROWS) -> list[list[str]]:
    """Table cells as text, whole numbers kept as they were written."""
    out: list[list[str]] = []
    for row in rows:
        cells = [clip(cell) if cell is not None else "" for cell in row][:MAX_TABLE_COLS]
        if any(cells):
            out.append(cells)
        if len(out) >= max_rows:
            break
    return out


class DocumentBuilder:
    def __init__(self, rec: FileRecord, *, fmt: str) -> None:
        self.rec = rec
        self.fmt = fmt
        self.base = catalog_fields(rec)
        self.parts: list[Part] = []
        self.tables: list[Part] = []
        self.figures: list[Part] = []
        self.notes: list[str] = []
        self.info: dict[str, Any] = {}
        self.dropped_sections = 0
        self.dropped_tables = 0
        self.dropped_figures = 0

    @property
    def dropped(self) -> int:
        return self.dropped_sections + self.dropped_tables + self.dropped_figures

    @dropped.setter
    def dropped(self, value: int) -> None:
        self.dropped_sections = value
        self.dropped_tables = 0
        self.dropped_figures = 0

    @property
    def title(self) -> str:
        name = self.rec.name
        return self.info.get("title") or (name.rsplit(".", 1)[0] if "." in name else name)

    def note(self, message: str) -> None:
        if message not in self.notes:
            self.notes.append(message)

    # ------------------------------------------------------------------ parts
    def add_section(self, locator: str, heading_path: list[str], text: str, **where: Any) -> None:
        text = text.strip()
        if not text:
            return
        if len(self.parts) >= MAX_SECTIONS:
            self.dropped_sections += 1
            return
        self.parts.append(Part(locator, [clean_space(item) for item in heading_path if clean_space(item)], text,
                               **where))

    def add_table(self, locator: str, rows: Iterable[Iterable[Any]], *, caption: str | None = None,
                  page: int | None = None, anchor: str | None = None,
                  fields: dict[str, Any] | None = None,
                  heading_path: list[str] | None = None) -> None:
        """A table. ``fields`` holds what is specific to the format (its box on the page, say)."""
        if len(self.tables) >= MAX_TABLES:
            self.dropped_tables += 1
            return
        clean_hp = [clean_space(item) for item in (heading_path or []) if clean_space(item)]
        self.tables.append(Part(locator, clean_hp, clip(caption) if caption else "", page, anchor,
                                {"rows": table_rows(rows), **(fields or {})}, caption=caption))

    def add_figure(self, locator: str, *, caption: str | None = None, alt: str | None = None,
                   page: int | None = None, anchor: str | None = None,
                   fields: dict[str, Any] | None = None,
                   heading_path: list[str] | None = None) -> None:
        """A picture, with the caption next to it when there is one and its alt text when there is one."""
        if len(self.figures) >= MAX_FIGURES:
            self.dropped_figures += 1
            return
        clean_hp = [clean_space(item) for item in (heading_path or []) if clean_space(item)]
        self.figures.append(Part(locator, clean_hp, clip(caption or alt) if (caption or alt) else "", page, anchor,
                                 {"alt": alt, **(fields or {})}, caption=caption))

    # ---------------------------------------------------------------- drafts
    def drafts(self, ctx: ExtractContext, *, level: Level, method: str, tags: list[str]) -> Iterable[AssetDraft]:
        outline = _outline(self.parts)
        n_pages = self.info.get("n_pages")
        fields: dict[str, Any] = {
            **self.base,
            **{key: value for key, value in self.info.items() if value not in (None, "", [], {})},
            "n_pages": n_pages,
            "n_sections": len(self.parts) + self.dropped_sections,
            "n_tables": len(self.tables) + self.dropped_tables,
            "n_figures": len(self.figures) + self.dropped_figures,
        }
        if outline:
            fields["outline"] = outline[:MAX_OUTLINE]
        if self.dropped:
            fields["parts_dropped"] = self.dropped
        if self.dropped_sections:
            fields["sections_dropped"] = self.dropped_sections
        if self.dropped_tables:
            fields["tables_dropped"] = self.dropped_tables
        if self.dropped_figures:
            fields["figures_dropped"] = self.dropped_figures
        if self.notes:
            fields["notes"] = self.notes
        first = next((part.text for part in self.parts), "")
        yield AssetDraft(
            kind="document",
            title=clip(self.title, 300),
            locator="root",
            text="\n".join([self.title, *outline, *self.notes, clean_space(first)[:1500]] if outline or first
                            else [self.title, *self.notes]),
            fields=fields,
            tags=["document", self.fmt, *tags],
            level=level,
            method=method,
            evidence={"text_sha256": text_hash("\n".join(part.text for part in self.parts))},
        )
        for number, part in enumerate(self.parts, start=1):
            where = {key: value for key, value in (("page", part.page), ("anchor", part.anchor)) if value is not None}
            heading = " > ".join(part.heading_path)
            head = self.title if not heading else f"{self.title} > {heading}"
            for piece, chunk in enumerate(split_paragraphs(part.text, MAX_CHARS) or [""], start=1):
                section_fields: dict[str, Any] = {
                    **self.base, **where, **part.extra, "heading_path": part.heading_path, "ordinal": number,
                }
                if len(chunk) <= _SHORT_CONTEXT_CHARS:
                    preamble = _context_preamble(self.title, outline, part.heading_path, chunk)
                    if preamble:
                        section_fields["context_preamble"] = preamble
                yield AssetDraft(
                    kind="section",
                    title=clip(f"{head} · {_where(part, self.fmt)}", 300),
                    locator=part.locator + (f"#p{piece}" if piece > 1 else ""),
                    text=chunk,
                    fields=section_fields,
                    tags=["section", self.fmt, *tags, *(["ocr"] if (part.method or method) == "ocr" else [])],
                    level=level,
                    method=part.method or method,
                    evidence={"text_sha256": text_hash(chunk)},
                    parent="root",
                )
        for part in self.tables:
            rows = part.extra["rows"]
            where = {key: value for key, value in (("page", part.page), ("anchor", part.anchor)) if value is not None}
            heading = " > ".join(part.heading_path)
            head = self.title if not heading else f"{self.title} > {heading}"
            table_text = "\n".join(
                [part.caption, *(" | ".join(row) for row in rows)] if part.caption
                else [" | ".join(row) for row in rows]
            )
            table_fields: dict[str, Any] = {
                **self.base, **where, **part.extra, "caption": part.caption or None,
                "n_rows": len(rows), "n_cols": max((len(row) for row in rows), default=0),
            }
            if part.heading_path:
                table_fields["heading_path"] = part.heading_path
            if len(table_text) <= _SHORT_CONTEXT_CHARS:
                preamble = _context_preamble(self.title, outline, part.heading_path, table_text)
                if preamble:
                    table_fields["context_preamble"] = preamble
            yield AssetDraft(
                kind="table",
                title=clip(f"{head} · table {_where(part, self.fmt)}"
                           + (f" · {part.caption}" if part.caption else ""), 300),
                locator=part.locator,
                text=table_text,
                fields=table_fields,
                tags=["table", self.fmt, *tags],
                level=level,
                method="deterministic",
                evidence={"caption": part.caption or None},
                parent="root",
            )
        for part in self.figures:
            alt = part.extra.get("alt")
            where = {key: value for key, value in (("page", part.page), ("anchor", part.anchor)) if value is not None}
            heading = " > ".join(part.heading_path)
            head = self.title if not heading else f"{self.title} > {heading}"
            figure_fields: dict[str, Any] = {
                **self.base, **where, **part.extra,
                "caption": part.caption or None, "alt": alt or None,
            }
            if part.heading_path:
                figure_fields["heading_path"] = part.heading_path
            yield AssetDraft(
                kind="figure",
                title=clip(f"{head} · figure {_where(part, self.fmt)}"
                           + (f" · {part.caption or alt}" if (part.caption or alt) else ""), 300),
                locator=part.locator,
                text=part.caption or alt or "",
                fields=figure_fields,
                tags=["figure", self.fmt, *tags],
                level=level,
                method="deterministic",
                evidence={"caption": part.caption or None},
                parent="root",
            )


def _outline(parts: list[Part]) -> list[str]:
    """The headings in order of first appearance, each once."""
    seen: set[tuple[str, ...]] = set()
    titles: list[str] = []
    for part in parts:
        path = tuple(part.heading_path)
        for depth in range(1, len(path) + 1):
            prefix = path[:depth]
            if prefix not in seen:
                seen.add(prefix)
                titles.append(prefix[-1])
    return titles


def _where(part: Part, fmt: str) -> str:
    if part.page is not None:
        return f"p. {part.page}"
    if part.anchor:
        return f"#{part.anchor}"
    return part.locator
