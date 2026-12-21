"""Opt-in CLI bridge for MinerU (``mineru`` / ``magic-pdf``) and Marker (``marker_single``).

The source PDF is strictly read-only: a temporary copy and all CLI output are
placed exclusively inside ``work_dir``. Neither package is imported at top level
or required at runtime.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .docbuilder import DocumentBuilder, clip

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_PAGE_MARKER_RE = re.compile(r"^\s*<!--\s*page\s*[:=]?\s*(\d+)\s*-->\s*$", re.IGNORECASE)
_INLINE_MATH_RE = re.compile(r"(?<!\$)\$(?!\$)(.+?)(?<!\$)\$(?!\$)")
_CAPTION_RE = re.compile(
    r"^\s*(?:Table|Tab\.?|Figure|Fig\.?|表|图)\s*\.?\s*\d",
    re.IGNORECASE,
)


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _looks_like_table_header(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    return "|" in lines[idx] and bool(_TABLE_SEP_RE.match(lines[idx + 1]))


class MinerUMarkerBridge:
    """Sandboxed CLI wrapper for MinerU and Marker PDF-to-Markdown converters."""

    def __init__(self, backend: str = "mineru") -> None:
        normalized = backend.strip().lower()
        if normalized not in ("mineru", "marker"):
            raise ValueError(f"unsupported backend {backend!r} (expected 'mineru' or 'marker')")
        self.backend = normalized

    def executable(self) -> str | None:
        """Return the resolved CLI path on ``PATH``, or ``None`` if unavailable."""
        candidates = ("mineru", "magic-pdf") if self.backend == "mineru" else ("marker_single",)
        for name in candidates:
            found = shutil.which(name)
            if found:
                return found
        return None

    def is_available(self) -> bool:
        return self.executable() is not None

    def convert_pdf_to_markdown(
        self,
        pdf_path: Path,
        work_dir: Path,
        *,
        timeout_s: int = 300,
    ) -> str:
        """Convert ``pdf_path`` to Markdown using only scratch files inside ``work_dir``."""
        exe = self.executable()
        if exe is None:
            raise RuntimeError(f"the {self.backend} CLI is not installed or not on PATH")
        src = Path(pdf_path)
        if not src.is_file():
            raise RuntimeError(f"PDF file not found: {src}")

        scratch = Path(work_dir)
        scratch.mkdir(parents=True, exist_ok=True)
        out_dir = scratch / f"{self.backend}_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        input_copy = scratch / f"input_{src.name}"
        shutil.copyfile(src, input_copy)

        if self.backend == "mineru":
            cmd = [exe, "-p", str(input_copy), "-o", str(out_dir)]
        else:
            cmd = [exe, str(input_copy), "--output_dir", str(out_dir)]

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(scratch),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"{self.backend} timed out after {timeout_s}s") from exc
        except OSError as exc:
            raise RuntimeError(f"failed to invoke {self.backend}: {exc}") from exc

        if proc.returncode != 0:
            detail = clip(proc.stderr or proc.stdout or f"exit code {proc.returncode}", 240)
            raise RuntimeError(f"{self.backend} failed: {detail}")

        md_files = sorted(
            (p for p in out_dir.rglob("*.md") if p.is_file()),
            key=lambda p: (-p.stat().st_size, p.as_posix()),
        )
        if not md_files:
            raise RuntimeError(f"{self.backend} exited cleanly but produced no Markdown output in {out_dir}")
        return md_files[0].read_text(encoding="utf-8", errors="replace")

    def parse_markdown_to_drafts(
        self,
        md_text: str,
        ctx: ExtractContext,
        *,
        method: str = "tool",
    ) -> list[AssetDraft]:
        """Parse converted Markdown into ``DocumentBuilder`` drafts preserving tables and LaTeX."""
        builder = DocumentBuilder(ctx.file, fmt="pdf")
        lines = md_text.splitlines()
        heading_stack: list[tuple[int, str]] = []
        para_buf: list[str] = []
        page: int | None = None
        saw_page_marker = False
        max_page = 0
        sections: Counter[int | None] = Counter()
        tables: Counter[int | None] = Counter()
        pending_caption: str | None = None

        def current_heading() -> list[str]:
            return [title for _lvl, title in heading_stack]

        def next_section_locator(p: int | None) -> str:
            sections[p] += 1
            n = sections[p]
            if p is not None:
                return f"p{p}" if n == 1 else f"p{p}.{n}"
            return f"s{n}"

        def flush_para() -> None:
            nonlocal pending_caption
            if not para_buf:
                return
            text = "\n".join(para_buf).strip()
            para_buf.clear()
            if not text:
                return
            extra: dict[str, Any] = {}
            inline_eq = [m.group(0) for m in _INLINE_MATH_RE.finditer(text)]
            if inline_eq:
                extra["formulas"] = inline_eq[:50]
            builder.add_section(
                next_section_locator(page),
                current_heading(),
                text,
                page=page,
                extra=extra,
            )

        i = 0
        while i < len(lines):
            raw = lines[i]
            stripped = raw.strip()

            if stripped == "\f":
                flush_para()
                saw_page_marker = True
                page = (page or 1) + 1
                max_page = max(max_page, page)
                i += 1
                continue

            pm = _PAGE_MARKER_RE.match(stripped)
            if pm:
                flush_para()
                saw_page_marker = True
                page = int(pm.group(1))
                max_page = max(max_page, page)
                i += 1
                continue

            if not stripped:
                flush_para()
                i += 1
                continue

            # Display math block: $$ ... $$ (single-line or multi-line)
            if stripped.startswith("$$"):
                flush_para()
                if len(stripped) > 4 and stripped.endswith("$$"):
                    formula_block = stripped
                    i += 1
                else:
                    eq_lines = [raw]
                    i += 1
                    while i < len(lines):
                        eq_lines.append(lines[i])
                        if lines[i].strip().endswith("$$"):
                            i += 1
                            break
                        i += 1
                    formula_block = "\n".join(eq_lines).strip()
                latex_inner = formula_block.strip()
                if latex_inner.startswith("$$"):
                    latex_inner = latex_inner[2:]
                if latex_inner.endswith("$$"):
                    latex_inner = latex_inner[:-2]
                latex_inner = latex_inner.strip()
                builder.add_section(
                    next_section_locator(page),
                    current_heading(),
                    formula_block,
                    page=page,
                    extra={"formula": latex_inner, "display_math": True},
                )
                continue

            hm = _HEADING_RE.match(stripped)
            if hm:
                flush_para()
                lvl = len(hm.group(1))
                title = clip(hm.group(2), 200)
                if lvl == 1 and "title" not in builder.info and title:
                    builder.info["title"] = title
                while heading_stack and heading_stack[-1][0] >= lvl:
                    heading_stack.pop()
                heading_stack.append((lvl, title))
                pending_caption = None
                i += 1
                continue

            if _looks_like_table_header(lines, i):
                flush_para()
                header = _split_md_table_row(lines[i])
                rows: list[list[str]] = [header]
                i += 2  # skip header and separator row
                while i < len(lines) and "|" in lines[i] and lines[i].strip():
                    rows.append(_split_md_table_row(lines[i]))
                    i += 1
                tables[page] += 1
                loc = f"p{page}:t{tables[page]}" if page is not None else f"t{tables[page]}"
                builder.add_table(
                    loc,
                    rows,
                    page=page,
                    caption=pending_caption,
                    heading_path=current_heading(),
                )
                pending_caption = None
                continue

            if _CAPTION_RE.match(stripped) and len(stripped) <= 300:
                if i + 1 < len(lines) and _looks_like_table_header(lines, i + 1):
                    flush_para()
                    pending_caption = stripped
                    i += 1
                    continue
                if i + 2 < len(lines) and not lines[i + 1].strip() and _looks_like_table_header(lines, i + 2):
                    flush_para()
                    pending_caption = stripped
                    i += 1
                    continue

            para_buf.append(raw)
            i += 1

        flush_para()
        builder.info["pdf_backend"] = self.backend
        if saw_page_marker and max_page > 0:
            builder.info["n_pages"] = max_page
        has_content = bool(builder.parts or builder.tables or builder.figures)
        return list(
            builder.drafts(
                ctx,
                level=Level.DOCUMENT if has_content else Level.PARSED,
                method=method,
                tags=["text", self.backend],
            )
        )
