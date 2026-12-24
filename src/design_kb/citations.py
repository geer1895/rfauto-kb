"""Answer-level citation verification against recorded assets and their fields."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .formula_normalizer import normalize_formula_key
from .store import Store, embed_text
from .textutil import meaningful, tokenize

_PURE_NUMERIC = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_MIN_NON_NUMERIC_CHARS = 3


def _normalize(text: Any) -> str:
    """Normalize whitespace, case, and surrounding quotes/punctuation for verbatim lookup."""
    return " ".join(str(text or "").split()).casefold().strip("\"'“”‘’.,;: ")


def _core_chars(needle: str) -> str:
    """Strip whitespace and punctuation so single-char bypass quotes are caught."""
    return re.sub(r"[\s\W_]+", "", needle, flags=re.UNICODE)


def _match_needle(needle: str, haystack: str, *, is_pure_numeric: bool) -> bool:
    if is_pure_numeric:
        pattern = rf"(?<![\d.+-]){re.escape(needle)}(?![\d.])"
        return re.search(pattern, haystack) is not None
    return needle in haystack


def _suggest_quotes(asset: dict[str, Any], quote: str, limit: int = 2) -> list[str]:
    """Return 1-2 closest real verbatim lines/field strings from ``asset`` to help self-correction."""
    candidates: list[str] = []
    seen_norm: set[str] = set()
    for raw_line in (asset.get("text") or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        norm = _normalize(line)
        if len(_core_chars(norm)) >= _MIN_NON_NUMERIC_CHARS and norm not in seen_norm:
            seen_norm.add(norm)
            candidates.append(line[:180])
    fields = asset.get("fields") or {}
    for entry in _flatten_fields(fields):
        if ":" not in entry and "=" not in entry:
            continue
        clean = " ".join(entry.split()).strip()
        norm = _normalize(clean)
        if len(_core_chars(norm)) >= _MIN_NON_NUMERIC_CHARS and norm not in seen_norm:
            seen_norm.add(norm)
            candidates.append(clean[:180])
    if not candidates:
        return []
    q_toks = set(meaningful(tokenize(quote)) or tokenize(quote))
    if not q_toks:
        return candidates[:limit]
    scored = []
    for cand in candidates:
        c_toks = set(meaningful(tokenize(cand)) or tokenize(cand))
        overlap = len(q_toks & c_toks)
        scored.append((overlap, -len(cand), cand))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _flatten_fields(value: Any, prefix: str = "") -> list[str]:
    """Render nested structured fields as flat searchable ``key: value`` and ``key=value`` strings."""
    parts: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            full_key = f"{prefix}.{key}" if prefix else str(key)
            parts.extend(_flatten_fields(item, full_key))
    elif isinstance(value, list):
        parts.append(f"{prefix}: {json.dumps(value, ensure_ascii=False)}" if prefix else json.dumps(value, ensure_ascii=False))
        for item in value:
            parts.extend(_flatten_fields(item, prefix))
    elif value is not None:
        short_key = prefix.rsplit(".", 1)[-1] if "." in prefix else prefix
        if prefix:
            parts.append(f"{prefix}: {value}")
            parts.append(f"{prefix}={value}")
        if short_key and short_key != prefix:
            parts.append(f"{short_key}: {value}")
            parts.append(f"{short_key}={value}")
        parts.append(str(value))
    return parts


def verify_citations(store: Store, claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify answer claims and verbatim quotes against recorded assets in ``store``.

    Each item in ``claims`` supports:
      - ``asset_id`` (required): recorded asset identifier
      - ``quote`` (required): verbatim excerpt or field value expected in the asset
      - ``claim`` (optional): human-readable statement supported by the quote
      - ``expected_path`` (optional): expected substring of a linked source file path
    """
    items: list[dict[str, Any]] = []
    verified = 0
    for index, entry in enumerate(claims, start=1):
        if not isinstance(entry, dict):
            items.append({
                "index": index,
                "claim": "",
                "asset_id": "",
                "quote": "",
                "ok": False,
                "reason": "citation entry must be an object",
                "matched_in": None,
                "provenance": None,
            })
            continue
        asset_id = str(entry.get("asset_id") or "").strip()
        quote = str(entry.get("quote") or "")
        claim = str(entry.get("claim") or "")
        expected_path = str(entry.get("expected_path") or "").strip()

        if not asset_id:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": "",
                "quote": quote,
                "ok": False,
                "reason": "missing asset_id",
                "matched_in": None,
                "provenance": None,
            })
            continue

        asset = store.get_asset(asset_id)
        if asset is None:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": f"asset not found: {asset_id}",
                "matched_in": None,
                "provenance": None,
            })
            continue

        files_summary = [
            {"root": item["root"], "path": item["rel_path"]}
            for item in (asset.get("files") or [])
        ]
        provenance = {
            "kind": asset["kind"],
            "title": asset["title"],
            "locator": asset["locator"],
            "files": files_summary,
        }

        if expected_path:
            norm_expected = expected_path.replace("\\", "/").casefold()
            matched_path = any(
                norm_expected in f["path"].replace("\\", "/").casefold()
                or norm_expected in f"{f['root']}:{f['path']}".replace("\\", "/").casefold()
                for f in files_summary
            )
            if not matched_path:
                items.append({
                    "index": index,
                    "claim": claim,
                    "asset_id": asset_id,
                    "quote": quote,
                    "ok": False,
                    "reason": f"path mismatch: expected {expected_path!r}",
                    "matched_in": None,
                    "provenance": provenance,
                })
                continue

        needle = _normalize(quote)
        if not needle:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": "empty quote",
                "matched_in": None,
                "provenance": provenance,
                "suggestions": _suggest_quotes(asset, quote),
            })
            continue

        core = _core_chars(needle)
        is_pure_numeric = bool(_PURE_NUMERIC.fullmatch(needle))
        if not core:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": "empty quote",
                "matched_in": None,
                "provenance": provenance,
                "suggestions": _suggest_quotes(asset, quote),
            })
            continue
        if is_pure_numeric:
            digits_only = re.sub(r"\D", "", needle)
            if len(digits_only) < 2:
                items.append({
                    "index": index,
                    "claim": claim,
                    "asset_id": asset_id,
                    "quote": quote,
                    "ok": False,
                    "reason": "single-digit numeric quote requires key context (e.g. 'n_ports: 3')",
                    "matched_in": None,
                    "provenance": provenance,
                    "suggestions": _suggest_quotes(asset, quote),
                })
                continue
        elif len(core) < _MIN_NON_NUMERIC_CHARS:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": f"quote too short (minimum {_MIN_NON_NUMERIC_CHARS} alphanumeric/CJK characters)",
                "matched_in": None,
                "provenance": provenance,
                "suggestions": _suggest_quotes(asset, quote),
            })
            continue

        text_haystack = _normalize(embed_text(asset.get("title") or "", asset.get("text") or ""))
        fields = asset.get("fields") or {}
        fields_parts = [json.dumps(fields, ensure_ascii=False), *_flatten_fields(fields)]
        fields_haystack = _normalize(" | ".join(fields_parts))

        matched_in: str | None = None
        if _match_needle(needle, text_haystack, is_pure_numeric=is_pure_numeric):
            matched_in = "text"
        elif _match_needle(needle, fields_haystack, is_pure_numeric=is_pure_numeric):
            matched_in = "fields"

        ok = matched_in is not None
        if ok:
            verified += 1
        result_item: dict[str, Any] = {
            "index": index,
            "claim": claim,
            "asset_id": asset_id,
            "quote": quote,
            "ok": ok,
            "reason": "ok" if ok else "quote not found verbatim in asset text or fields",
            "matched_in": matched_in,
            "provenance": provenance,
        }
        if not ok:
            result_item["suggestions"] = _suggest_quotes(asset, quote)
        items.append(result_item)

    total = len(items)
    return {
        "total": total,
        "verified": verified,
        "failed": total - verified,
        "ratio": round(verified / total, 4) if total else 1.0,
        "items": items,
    }


# ---------------------------------------------------------------------------
# Wave W9: BibTeX / arXiv paper-equation-curve-repro graph & opt-in GROBID
# ---------------------------------------------------------------------------

_BIB_ENTRY_START_RE = re.compile(r"@([a-zA-Z]+)\s*\{\s*([^,\s]+)\s*,")


def _read_bib_value(text: str, pos: int) -> tuple[str, int]:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n:
        return "", pos
    ch = text[pos]
    if ch == "{":
        depth = 0
        start = pos + 1
        while pos < n:
            if text[pos] == "{":
                depth += 1
            elif text[pos] == "}":
                depth -= 1
                if depth == 0:
                    return text[start:pos].strip(), pos + 1
            pos += 1
        return text[start:].strip(), n
    if ch == '"':
        pos += 1
        start = pos
        while pos < n:
            if text[pos] == '"' and text[pos - 1] != "\\":
                return text[start:pos].strip(), pos + 1
            pos += 1
        return text[start:].strip(), n
    start = pos
    while pos < n and text[pos] not in ",}\r\n":
        pos += 1
    return text[start:pos].strip(), pos


def parse_bibtex_entries(text: str) -> list[dict[str, Any]]:
    """Pure-stdlib BibTeX parser supporting nested braces and quoted values."""
    entries: list[dict[str, Any]] = []
    n = len(text)
    pos = 0
    while True:
        m = _BIB_ENTRY_START_RE.search(text, pos)
        if not m:
            break
        entry_type = m.group(1).lower()
        cite_key = m.group(2).strip()
        cur = m.end()
        fields: dict[str, str] = {}
        while cur < n:
            while cur < n and text[cur] in " \t\r\n,":
                cur += 1
            if cur >= n or text[cur] == "}":
                cur += 1
                break
            eq = text.find("=", cur)
            brace_end = text.find("}", cur)
            if eq < 0 or (0 <= brace_end < eq):
                cur = brace_end + 1 if brace_end >= 0 else n
                break
            key = text[cur:eq].strip().lower()
            val, cur = _read_bib_value(text, eq + 1)
            if key:
                fields[key] = re.sub(r"\s+", " ", val).strip()
        authors_raw = fields.get("author", "")
        authors = [a.strip() for a in re.split(r"\s+and\s+", authors_raw) if a.strip()] if authors_raw else []
        entries.append({
            "cite_key": cite_key,
            "entry_type": entry_type,
            "title": fields.get("title", ""),
            "authors": authors,
            "year": fields.get("year", ""),
            "journal": fields.get("journal") or fields.get("booktitle") or "",
            "doi": fields.get("doi", ""),
            "arxiv_id": fields.get("eprint") or fields.get("arxiv") or "",
            "raw_fields": fields,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        })
        pos = cur
    return entries


def parse_arxiv_metadata(xml_or_dict: str | Mapping[str, Any]) -> list[dict[str, Any]]:
    """Parse arXiv Atom XML (XXE-hardened) or metadata dict into normalized paper entries."""
    if isinstance(xml_or_dict, Mapping):
        raw_id = str(xml_or_dict.get("id") or xml_or_dict.get("arxiv_id") or "")
        return [{
            "arxiv_id": raw_id.rsplit("/", 1)[-1],
            "title": str(xml_or_dict.get("title") or "").strip(),
            "authors": [str(a).strip() for a in (xml_or_dict.get("authors") or ()) if str(a).strip()],
            "year": str(xml_or_dict.get("year") or str(xml_or_dict.get("published") or "")[:4]),
            "summary": str(xml_or_dict.get("summary") or "").strip(),
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }]
    xml_text = str(xml_or_dict or "")
    upper = xml_text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValueError("arXiv XML rejected: DTD/ENTITY declarations are not allowed")
    root = ET.fromstring(xml_text)

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    out: list[dict[str, Any]] = []
    for elem in root:
        if _local(elem.tag) != "entry":
            continue
        arxiv_id = ""
        title = ""
        summary = ""
        published = ""
        authors: list[str] = []
        for ch in elem:
            lt = _local(ch.tag)
            if lt == "id" and ch.text:
                arxiv_id = ch.text.strip().rsplit("/", 1)[-1]
            elif lt == "title" and ch.text:
                title = re.sub(r"\s+", " ", ch.text).strip()
            elif lt == "summary" and ch.text:
                summary = re.sub(r"\s+", " ", ch.text).strip()
            elif lt == "published" and ch.text:
                published = ch.text.strip()[:4]
            elif lt == "author":
                for sub in ch:
                    if _local(sub.tag) == "name" and sub.text:
                        authors.append(sub.text.strip())
        out.append({
            "arxiv_id": arxiv_id,
            "title": title,
            "authors": authors,
            "year": published,
            "summary": summary,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        })
    return out


def extract_and_link_paper_graph(
    papers: Sequence[Mapping[str, Any]],
    *,
    equations: Sequence[str | Mapping[str, Any]] | None = None,
    digitized_curve_ids: Sequence[str | Mapping[str, Any]] | None = None,
    repro_run_ids: Sequence[str | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a traceable 4-stage ``paper -> equation -> curve -> repro_run`` provenance graph.

    Only creates edges between entities that share an explicit citation ID
    (``cite_key`` / ``arxiv_id`` / ``doi`` / ``paper_id``), ``asset_id``,
    ``file_id``, or explicit cross-reference field. Never invents Cartesian
    edges between unrelated items.
    """
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    seen_edges: set[tuple[str, str, str]] = set()
    linked_nodes: set[str] = set()

    def _norm_tok(value: Any) -> str:
        return str(value or "").strip()

    def _link_keys(item: Mapping[str, Any], *, include_primary_asset: bool = True) -> set[str]:
        keys: set[str] = set()
        for field in ("cite_key", "arxiv_id", "doi", "paper_id", "file_id"):
            val = _norm_tok(item.get(field))
            if val:
                keys.add(f"{field}:{val.lower()}")
        if include_primary_asset:
            aid = _norm_tok(item.get("asset_id"))
            if aid:
                keys.add(f"asset_id:{aid.lower()}")
        return keys

    def _add_node(nid: str, kind: str, label: str, extra: dict[str, Any] | None = None) -> None:
        if nid not in seen_nodes:
            seen_nodes.add(nid)
            node = {"id": nid, "kind": kind, "label": label, "derived": True}
            if extra:
                node.update(extra)
            nodes.append(node)

    def _add_edge(src: str, dst: str, rel: str, evidence_key: str) -> None:
        ekey = (src, dst, rel)
        if src == dst or ekey in seen_edges:
            return
        seen_edges.add(ekey)
        linked_nodes.add(src)
        linked_nodes.add(dst)
        edges.append({
            "src": src,
            "dst": dst,
            "rel": rel,
            "evidence_key": evidence_key,
            "derived": True,
        })

    paper_records: list[tuple[str, set[str], set[str], set[str], set[str]]] = []
    for idx, paper in enumerate(papers):
        pid_tok = (
            _norm_tok(paper.get("cite_key"))
            or _norm_tok(paper.get("arxiv_id"))
            or _norm_tok(paper.get("doi"))
            or _norm_tok(paper.get("asset_id"))
            or f"p{idx}"
        )
        pid = f"paper:{pid_tok}"
        _add_node(pid, "paper", str(paper.get("title") or pid_tok), {"year": str(paper.get("year") or "")})
        p_keys = _link_keys(paper)
        p_keys.add(f"paper_id:{pid_tok.lower()}")
        p_eqs = {
            normalize_formula_key(str(e))
            for e in (paper.get("equations") or ())
            if normalize_formula_key(str(e))
        }
        p_curves = {_norm_tok(c) for c in (paper.get("curve_ids") or ()) if _norm_tok(c)}
        p_runs = {_norm_tok(r) for r in (paper.get("repro_run_ids") or ()) if _norm_tok(r)}
        paper_records.append((pid, p_keys, p_eqs, p_curves, p_runs))

    eq_records: list[tuple[str, str, set[str], set[str]]] = []
    for eq in equations or ():
        if isinstance(eq, Mapping):
            eq_text = _norm_tok(eq.get("equation") or eq.get("formula") or eq.get("text"))
            e_keys = _link_keys(eq)
            e_curves = {_norm_tok(c) for c in (eq.get("curve_ids") or ()) if _norm_tok(c)}
        else:
            eq_text = _norm_tok(eq)
            e_keys = set()
            e_curves = set()
        key = normalize_formula_key(eq_text)
        if not key:
            continue
        eid = f"eq:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}"
        _add_node(eid, "equation", eq_text, {"formula_key": key})
        eq_records.append((eid, key, e_keys, e_curves))

    curve_records: list[tuple[str, str, set[str], set[str], set[str]]] = []
    for item in digitized_curve_ids or ():
        if isinstance(item, Mapping):
            raw_cid = _norm_tok(item.get("curve_id") or item.get("id") or item.get("asset_id"))
            c_keys = _link_keys(item)
            c_eq_keys = set()
            for ek in (item.get("equation"), item.get("equation_key"), item.get("formula")):
                nk = normalize_formula_key(str(ek or ""))
                if nk:
                    c_eq_keys.add(nk)
            c_runs = {_norm_tok(r) for r in (item.get("repro_run_ids") or ()) if _norm_tok(r)}
        else:
            raw_cid = _norm_tok(item)
            c_keys = set()
            c_eq_keys = set()
            c_runs = set()
        if not raw_cid:
            continue
        full_cid = f"curve:{raw_cid}"
        _add_node(full_cid, "digitized_curve", raw_cid)
        curve_records.append((full_cid, raw_cid, c_keys, c_eq_keys, c_runs))

    run_records: list[tuple[str, str, set[str], set[str]]] = []
    for item in repro_run_ids or ():
        if isinstance(item, Mapping):
            raw_rid = _norm_tok(item.get("run_id") or item.get("id") or item.get("asset_id"))
            r_keys = _link_keys(item)
            r_curves = {_norm_tok(c) for c in (item.get("curve_ids") or ()) if _norm_tok(c)}
            single_c = _norm_tok(item.get("curve_id"))
            if single_c:
                r_curves.add(single_c)
        else:
            raw_rid = _norm_tok(item)
            r_keys = set()
            r_curves = set()
        if not raw_rid:
            continue
        full_rid = f"run:{raw_rid}"
        _add_node(full_rid, "repro_run", raw_rid)
        run_records.append((full_rid, raw_rid, r_keys, r_curves))

    # 1. paper -> equation (explicit listing or shared citation/asset/file ID)
    for pid, p_keys, p_eqs, _p_curves, _p_runs in paper_records:
        for eid, eq_key, e_keys, _e_curves in eq_records:
            if eq_key in p_eqs:
                _add_edge(pid, eid, "defines_equation", f"equation:{eq_key}")
            else:
                shared = sorted(p_keys & e_keys)
                if shared:
                    _add_edge(pid, eid, "defines_equation", shared[0])

    # 2. equation -> curve (explicit curve_id or shared formula/citation/asset/file ID)
    for eid, eq_key, e_keys, e_curves in eq_records:
        for full_cid, raw_cid, c_keys, c_eq_keys, _c_runs in curve_records:
            if raw_cid in e_curves or eq_key in c_eq_keys:
                _add_edge(eid, full_cid, "digitized_as", f"equation:{eq_key}")
            else:
                shared = sorted(e_keys & c_keys)
                if shared:
                    _add_edge(eid, full_cid, "digitized_as", shared[0])

    # 3. paper -> curve (explicit curve_id or shared citation/asset/file ID)
    for pid, p_keys, _p_eqs, p_curves, _p_runs in paper_records:
        for full_cid, raw_cid, c_keys, _c_eq_keys, _c_runs in curve_records:
            if raw_cid in p_curves:
                _add_edge(pid, full_cid, "digitized_as", f"curve_id:{raw_cid}")
            else:
                shared = sorted(p_keys & c_keys)
                if shared:
                    _add_edge(pid, full_cid, "digitized_as", shared[0])

    # 4. curve -> repro_run (explicit curve/run ID or shared citation/asset/file ID)
    for full_cid, raw_cid, c_keys, _c_eq_keys, c_runs in curve_records:
        for full_rid, raw_rid, r_keys, r_curves in run_records:
            if raw_rid in c_runs or raw_cid in r_curves:
                _add_edge(full_cid, full_rid, "reproduced_by", f"curve_id:{raw_cid}")
            else:
                shared = sorted(c_keys & r_keys)
                if shared:
                    _add_edge(full_cid, full_rid, "reproduced_by", shared[0])

    unlinked_count = sum(1 for n in nodes if n["id"] not in linked_nodes)
    return {
        "nodes": nodes,
        "edges": edges,
        "n_nodes": len(nodes),
        "n_edges": len(edges),
        "unlinked_count": unlinked_count,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def parse_pdf_via_grobid(
    pdf_path: str | Path,
    *,
    endpoint: str | None = None,
    timeout_s: float = 10.0,
    http_post: Callable[[str, bytes, float], str] | None = None,
) -> dict[str, Any]:
    """Strictly opt-in GROBID TEI/XML client (zero silent network requests when disabled)."""
    if not endpoint or not str(endpoint).strip():
        return {
            "ok": False,
            "available": False,
            "fallback": "grobid_disabled",
            "title": "",
            "authors": [],
            "formulas": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    target = Path(pdf_path)
    if not target.is_file():
        return {
            "ok": False,
            "available": False,
            "fallback": "pdf_not_found",
            "title": "",
            "authors": [],
            "formulas": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    url = str(endpoint).rstrip("/") + "/api/processFulltextDocument"
    pdf_bytes = target.read_bytes()
    try:
        if http_post is not None:
            tei_xml = http_post(url, pdf_bytes, float(timeout_s))
        else:
            req = urllib.request.Request(
                url,
                data=pdf_bytes,
                headers={"Content-Type": "application/pdf"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
                tei_xml = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return {
            "ok": False,
            "available": False,
            "fallback": f"grobid_error:{type(exc).__name__}",
            "title": "",
            "authors": [],
            "formulas": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    upper = tei_xml.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValueError("GROBID TEI XML rejected: DTD/ENTITY declarations are not allowed")
    root = ET.fromstring(tei_xml)

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    title = ""
    authors: list[str] = []
    formulas: list[str] = []
    for elem in root.iter():
        lt = _local(elem.tag)
        if not title and lt == "title" and elem.attrib.get("type") == "main" and elem.text:
            title = re.sub(r"\s+", " ", elem.text).strip()
        elif lt == "persName":
            parts = [sub.text.strip() for sub in elem if _local(sub.tag) in ("forename", "surname") and sub.text]
            if parts:
                authors.append(" ".join(parts))
        elif lt == "formula":
            txt = " ".join("".join(elem.itertext()).split())
            if txt:
                formulas.append(txt)
    return {
        "ok": True,
        "available": True,
        "fallback": None,
        "title": title,
        "authors": authors,
        "formulas": formulas,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
