"""Keysight ADS project files: workspace (``.wrk``), schematic (``.dsn``), dataset (``.ds``).

Pure-stdlib deterministic readers requiring no ADS runtime or license:

- ``.wrk``: parses XML or plain-text workspace definitions for workspace name,
  library references, cell names, substrate references, and comments/notes.
- ``.dsn``: parses text schematics containing ADS tokens (``Component``,
  ``VAR``, ``PORT``, ``Substrate``, ``MSUB``, ``Term``) at Level 1. Binary
  files (such as OrCAD/Capture OLE compound schematics) are registered honestly
  at Level 0 with a clear note.
- ``.ds``: probes up to the first 64 KB for ASCII header/variable tokens
  (``Freq``, ``S[1,1]``, ``Indep``, ``Dep``, ADS version strings). Returns
  Level 1 when header tokens are found, else honest Level 0 with
  ``runtime_required=True``.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields
from .rfauto_common import redact

MAX_TEXT_MB = 32
MAX_DS_PROBE_BYTES = 65_536
MAX_ITEMS = 500
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_ENTITY_RE = re.compile(rb"<!ENTITY", re.IGNORECASE)
_ADS_DSN_TOKEN_RE = re.compile(r"\b(?:Component|VAR|PORT|Substrate|MSUB|Term)\b")
_ADS_VERSION_RE = re.compile(r"\b(?:Keysight\s+)?ADS[\s_\-]*v?(\d{4}(?:\.\d+)?(?:\s+Update\s+\d+)?|\d+\.\d+)", re.IGNORECASE)
_DS_SPARAM_RE = re.compile(r"\bS\s*[\[\(]\s*\d+\s*,\s*\d+\s*[\]\)]")
_DS_INDEP_RE = re.compile(r"\bIndep\b[\s:=]+([A-Za-z_][\w\[\],().-]*)", re.IGNORECASE)
_DS_DEP_RE = re.compile(r"\bDep\b[\s:=]+([A-Za-z_][\w\[\],().-]*)", re.IGNORECASE)
_DS_FREQ_RE = re.compile(r"\bFreq(?:uency)?\b", re.IGNORECASE)
_DS_TOKEN_RE = re.compile(r"\b(?:Indep|Dep|Freq|Frequency|ADS|DataSet|Dataset|BEGIN|END|S\s*[\[\(]\s*\d+\s*,\s*\d+\s*[\]\)])\b")
_SUBST_FILE_RE = re.compile(r"[\w.\-/\\]{1,256}\.subst\b", re.IGNORECASE)

# Text schematic parsers
_DSN_COMP_RE = re.compile(r"^\s*Component\b\s+(.+)$", re.IGNORECASE)
_DSN_VAR_RE = re.compile(r"^\s*VAR\b[\s(:]+([A-Za-z_$][\w$]*)\s*(?:=|,)\s*(.+?)\s*\)?\s*$", re.IGNORECASE)
_DSN_PORT_RE = re.compile(r"^\s*PORT\b\s+(.+)$", re.IGNORECASE)
_DSN_TERM_RE = re.compile(r"^\s*Term\b\s+(.+)$", re.IGNORECASE)
_DSN_SUBSTRATE_RE = re.compile(r"^\s*(?:Substrate|MSUB)\b\s+(.+)$", re.IGNORECASE)

# Plain-text workspace parsers
_WRK_NAME_RE = re.compile(r"^\s*(?:WORKSPACE|NAME)\s*[=:]?\s*(.+?)\s*$", re.IGNORECASE)
_WRK_LIB_RE = re.compile(r"^\s*(?:DEFINE|LIBRARY|LIB)\s+([A-Za-z0-9_.\-]+)(?:\s+(.+?))?\s*$", re.IGNORECASE)
_WRK_CELL_RE = re.compile(r"^\s*CELL\s+(.+?)\s*$", re.IGNORECASE)
_WRK_SUBST_RE = re.compile(r"^\s*SUBSTRATE\s+(.+?)\s*$", re.IGNORECASE)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _dedupe_append(target: list[str], seen: set[str], value: str, *, limit: int = MAX_ITEMS) -> None:
    cleaned = value.strip()
    if cleaned and cleaned not in seen and len(target) < limit:
        seen.add(cleaned)
        target.append(cleaned[:200])


def _clean_note(value: str) -> str:
    return redact(" ".join(value.split()))[:300]


def _is_binary(data: bytes) -> bool:
    if data.startswith(OLE_MAGIC) or b"\x00" in data[:8192]:
        return True
    sample = data[:4096]
    if not sample:
        return False
    # High proportion of non-printable control bytes indicates binary content.
    ctrl = sum(1 for b in sample if b < 9 or (13 < b < 32))
    return ctrl / len(sample) > 0.1


def _parse_wrk_xml(data: bytes, fallback_name: str) -> dict[str, Any]:
    root = ElementTree.fromstring(data)
    workspace_name = (
        root.attrib.get("name")
        or root.attrib.get("workspaceName")
        or root.attrib.get("Name")
        or ""
    ).strip()
    libraries: list[str] = []
    lib_seen: set[str] = set()
    cells: list[str] = []
    cell_seen: set[str] = set()
    substrates: list[str] = []
    subst_seen: set[str] = set()
    comments: list[str] = []
    comment_seen: set[str] = set()

    for elem in root.iter():
        tag = _local(elem.tag).lower()
        attrs = {k.lower(): v.strip() for k, v in elem.attrib.items() if v and v.strip()}
        elem_text = (elem.text or "").strip()

        if tag in ("workspace", "workspacename") and not workspace_name:
            workspace_name = attrs.get("name") or attrs.get("workspacename") or elem_text
        elif tag in ("library", "lib", "libraryref"):
            name = attrs.get("name") or attrs.get("libname") or attrs.get("ref") or elem_text
            _dedupe_append(libraries, lib_seen, name)
        elif tag in ("cell", "cellref", "design"):
            name = attrs.get("name") or attrs.get("cellname") or elem_text
            _dedupe_append(cells, cell_seen, name)
        elif tag in ("substrate", "subst", "substrateref"):
            name = attrs.get("name") or attrs.get("file") or attrs.get("ref") or elem_text
            _dedupe_append(substrates, subst_seen, name)
        elif tag in ("comment", "note", "description"):
            note = attrs.get("text") or elem_text
            if note:
                _dedupe_append(comments, comment_seen, _clean_note(note), limit=100)

        for val in attrs.values():
            if ".subst" in val.lower():
                for match in _SUBST_FILE_RE.findall(val):
                    _dedupe_append(substrates, subst_seen, match)
        if elem_text and ".subst" in elem_text.lower():
            for match in _SUBST_FILE_RE.findall(elem_text):
                _dedupe_append(substrates, subst_seen, match)

    return {
        "format": "ADS workspace (XML)",
        "parse_depth": "full_text",
        "workspace_name": workspace_name or fallback_name,
        "libraries": libraries,
        "cells": cells,
        "substrates": substrates,
        "comments": comments,
    }


def _parse_wrk_text(text: str, fallback_name: str) -> dict[str, Any]:
    workspace_name = ""
    libraries: list[str] = []
    lib_seen: set[str] = set()
    cells: list[str] = []
    cell_seen: set[str] = set()
    substrates: list[str] = []
    subst_seen: set[str] = set()
    comments: list[str] = []
    comment_seen: set[str] = set()

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("#", "!", ";", "//")):
            note = _clean_note(line.lstrip("#!;/ "))
            if note:
                _dedupe_append(comments, comment_seen, note, limit=100)
            continue
        if (m := _WRK_NAME_RE.match(line)) and not workspace_name:
            workspace_name = m.group(1).strip().strip('"')
        elif m := _WRK_LIB_RE.match(line):
            _dedupe_append(libraries, lib_seen, m.group(1).strip('"'))
        elif m := _WRK_CELL_RE.match(line):
            _dedupe_append(cells, cell_seen, m.group(1).strip('"'))
        elif m := _WRK_SUBST_RE.match(line):
            _dedupe_append(substrates, subst_seen, m.group(1).strip('"'))
        if ".subst" in line.lower():
            for match in _SUBST_FILE_RE.findall(line):
                _dedupe_append(substrates, subst_seen, match)

    return {
        "format": "ADS workspace (text)",
        "parse_depth": "full_text",
        "workspace_name": workspace_name or fallback_name,
        "libraries": libraries,
        "cells": cells,
        "substrates": substrates,
        "comments": comments,
    }


_MSUB_KV_RE = re.compile(r"\b(Er|TanD|H|Cond|T|Hu|Rough)\s*=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(mm|mil|um|m)?", re.IGNORECASE)


def _unit_to_mm(val: float, unit: str) -> float:
    u = (unit or "mm").strip().lower()
    if u in ("mil", "mils"):
        return val * 0.0254
    if u in ("inch", "in", "inches"):
        return val * 25.4
    if u in ("um", "micron", "microns", "micrometer", "micrometers"):
        return val * 0.001
    if u in ("cm", "centimeter", "centimeters"):
        return val * 10.0
    if u in ("m", "meter", "meters"):
        return val * 1000.0
    # millimeter / mm
    return val


def _parse_subst_xml(text: str) -> dict[str, Any] | None:
    """Safely parse Keysight ADS ``.subst`` XML into normalized ``substrate`` metadata."""
    import xml.etree.ElementTree as ET

    if "<" not in text:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    # Build lookup map from <materials><material name="..." er="..." tand="..."/>
    materials_map: dict[str, dict[str, float]] = {}
    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag != "material":
            continue
        attrib = {k.lower(): v for k, v in elem.attrib.items()}
        mat_name = str(attrib.get("name") or "").strip()
        if not mat_name:
            continue
        props: dict[str, float] = {}
        for ek in ("er", "permittivity", "er_real", "epsr"):
            if ek in attrib:
                try:
                    props["er"] = float(attrib[ek])
                    break
                except ValueError:
                    pass
        for tk in ("tand", "tan_delta", "loss", "losstangent"):
            if tk in attrib:
                try:
                    props["tan_delta"] = float(attrib[tk])
                    break
                except ValueError:
                    pass
        if props:
            materials_map[mat_name.casefold()] = props

    er_val: float | None = None
    tan_d_val: float | None = None
    h_mm_val: float | None = None
    layers: list[dict[str, Any]] = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        attrib = {k.lower(): v for k, v in elem.attrib.items()}
        if tag in ("substrate", "dielectric", "material", "layer", "interface"):
            layer_info: dict[str, Any] = {"tag": tag}
            for k in (
                "name",
                "materialname",
                "er",
                "permittivity",
                "tand",
                "loss",
                "thickness",
                "thickness_unit",
                "thick",
                "thickunit",
            ):
                if k in attrib:
                    layer_info[k] = attrib[k]
            mat_ref = str(attrib.get("materialname") or attrib.get("name") or "").strip().casefold()
            mat_props = materials_map.get(mat_ref, {})
            for ek in ("er", "permittivity", "er_real", "epsr"):
                if ek in attrib:
                    try:
                        val = float(attrib[ek])
                        if er_val is None:
                            er_val = val
                        break
                    except ValueError:
                        pass
            if er_val is None and "er" in mat_props:
                er_val = mat_props["er"]
            for tk in ("tand", "tan_delta", "loss", "losstangent"):
                if tk in attrib:
                    try:
                        val = float(attrib[tk])
                        if tan_d_val is None:
                            tan_d_val = val
                        break
                    except ValueError:
                        pass
            if tan_d_val is None and "tan_delta" in mat_props:
                tan_d_val = mat_props["tan_delta"]
            raw_thick = attrib.get("thick") if "thick" in attrib else attrib.get("thickness")
            raw_unit = attrib.get("thickunit") if "thickunit" in attrib else attrib.get("thickness_unit", "mm")
            if raw_thick is not None:
                try:
                    t_mm = _unit_to_mm(float(raw_thick), raw_unit)
                    layer_info["h_mm"] = round(t_mm, 9)
                    if h_mm_val is None and tag in ("substrate", "dielectric", "material"):
                        h_mm_val = t_mm
                except ValueError:
                    pass
            if "er" in mat_props and "er" not in layer_info:
                layer_info["er"] = mat_props["er"]
            if "tan_delta" in mat_props and "tand" not in layer_info:
                layer_info["tand"] = mat_props["tan_delta"]
            if len(layer_info) > 1 and len(layers) < MAX_ITEMS:
                layers.append(layer_info)
    # Fallback thickness from any layer if no substrate/dielectric tag carried thick.
    if h_mm_val is None:
        for lyr in layers:
            if isinstance(lyr.get("h_mm"), (int, float)):
                h_mm_val = float(lyr["h_mm"])
                break
    out = _compact({
        "format": "ADS substrate (XML)",
        "parse_depth": "full_text",
        "substrate": _compact({"er": er_val, "tan_delta": tan_d_val, "h_mm": h_mm_val}),
        "layers": layers,
    })
    return out if ("substrate" in out or "layers" in out) else None


def _parse_dsn_text(text: str) -> dict[str, Any] | None:
    if not _ADS_DSN_TOKEN_RE.search(text):
        return None
    components: list[str] = []
    comp_seen: set[str] = set()
    variables: dict[str, str] = {}
    ports: list[str] = []
    port_seen: set[str] = set()
    substrates: list[str] = []
    subst_seen: set[str] = set()
    tokens_found: set[str] = set()
    substrate_props: dict[str, float] = {}

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "!", ";", "//")):
            continue
        for tok in _ADS_DSN_TOKEN_RE.findall(line):
            tokens_found.add(tok)
        if m := _DSN_COMP_RE.match(line):
            _dedupe_append(components, comp_seen, m.group(1).strip())
        elif m := _DSN_VAR_RE.match(line):
            vname = m.group(1).strip()
            vval = m.group(2).strip().strip('"')[:200]
            if len(variables) < MAX_ITEMS:
                variables[vname] = vval
        elif m := _DSN_PORT_RE.match(line):
            _dedupe_append(ports, port_seen, m.group(1).strip())
        elif m := _DSN_TERM_RE.match(line):
            _dedupe_append(ports, port_seen, f"Term {m.group(1).strip()}")
        elif m := _DSN_SUBSTRATE_RE.match(line):
            _dedupe_append(substrates, subst_seen, m.group(1).strip())
        if "MSUB" in line.upper():
            for km in _MSUB_KV_RE.finditer(line):
                k = km.group(1).lower()
                try:
                    num = float(km.group(2))
                except ValueError:
                    continue
                if k == "er" and "er" not in substrate_props:
                    substrate_props["er"] = num
                elif k == "tand" and "tan_delta" not in substrate_props:
                    substrate_props["tan_delta"] = num
                elif k == "h" and "h_mm" not in substrate_props:
                    substrate_props["h_mm"] = _unit_to_mm(num, km.group(3) or "mm")

    result: dict[str, Any] = {
        "format": "ADS schematic (text)",
        "parse_depth": "full_text",
        "components": components,
        "variables": variables,
        "ports": ports,
        "substrates": substrates,
        "tokens": sorted(tokens_found),
    }
    if substrate_props:
        result["substrate"] = substrate_props
    return result


def _probe_ds_header(raw: bytes) -> dict[str, Any] | None:
    """Safely inspect up to the first 64 KB of an ADS ``.ds`` dataset for ASCII tokens."""
    probe = raw[:MAX_DS_PROBE_BYTES]
    text = probe.decode("latin-1", errors="ignore")
    # Restrict search to readable ASCII runs to avoid binary noise matches.
    ascii_runs = re.findall(r"[\x20-\x7e]{3,}", text)
    joined = "\n".join(ascii_runs)

    ads_version = None
    if vm := _ADS_VERSION_RE.search(joined):
        ads_version = vm.group(0).strip()[:80]

    indep: list[str] = []
    indep_seen: set[str] = set()
    for m in _DS_INDEP_RE.finditer(joined):
        _dedupe_append(indep, indep_seen, m.group(1), limit=100)

    dep: list[str] = []
    dep_seen: set[str] = set()
    for m in _DS_DEP_RE.finditer(joined):
        _dedupe_append(dep, dep_seen, m.group(1), limit=200)

    s_params: list[str] = []
    s_seen: set[str] = set()
    for m in _DS_SPARAM_RE.finditer(joined):
        norm = re.sub(r"\s+", "", m.group(0))
        _dedupe_append(s_params, s_seen, norm, limit=100)

    has_freq = bool(_DS_FREQ_RE.search(joined))
    tokens: list[str] = []
    tok_seen: set[str] = set()
    for m in _DS_TOKEN_RE.finditer(joined):
        _dedupe_append(tokens, tok_seen, re.sub(r"\s+", "", m.group(0)), limit=100)

    if not (ads_version or indep or dep or s_params or has_freq):
        return None

    variables: list[str] = []
    var_seen: set[str] = set()
    for name in (*indep, *dep, *s_params):
        _dedupe_append(variables, var_seen, name, limit=200)
    if has_freq and not any(v.lower().startswith("freq") for v in variables):
        _dedupe_append(variables, var_seen, "Freq", limit=200)

    return {
        "format": "ADS dataset (header probe)",
        "parse_depth": "header_probe",
        "ads_version": ads_version,
        "indep": indep,
        "dep": dep,
        "s_params": s_params,
        "variables": variables,
        "has_freq": has_freq,
        "tokens": tokens,
        "probe_bytes": len(probe),
        "runtime_required": True,
    }


def _compact(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v not in (None, "", [], {})}


class AdsConnector:
    id = "ads"
    version = "1"
    extensions = ("wrk", "dsn", "ds", "subst")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        ext = rec.ext.lower()
        if rec.size == 0:
            raise ValueError(f"ADS file could not be read: {rec.name} is empty")
        try:
            if ext == "ds":
                data = ctx.read_bytes(limit=MAX_DS_PROBE_BYTES)
            elif rec.size > MAX_TEXT_MB << 20:
                fields = _compact({
                    **catalog_fields(rec),
                    "note": f"larger than {MAX_TEXT_MB} MB: registered, not parsed",
                })
                yield AssetDraft(
                    kind="ads_project",
                    title=rec.name,
                    locator="root",
                    text=" ".join([rec.name, *rec.siblings]),
                    fields=fields,
                    tags=["ads", ext],
                    level=Level.CATALOG,
                )
                return
            else:
                data = ctx.read_bytes()
        except OSError as exc:
            raise ValueError(f"ADS file could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc

        if not data:
            raise ValueError(f"ADS file could not be read: {rec.name} is empty")

        if ext == "wrk":
            yield from self._extract_wrk(ctx, data)
        elif ext == "dsn":
            yield from self._extract_dsn(ctx, data)
        elif ext == "ds":
            yield from self._extract_ds(ctx, data)
        elif ext == "subst":
            yield from self._extract_subst(ctx, data)
        else:
            raise ValueError(f"ADS file could not be read: unsupported extension .{ext}")

    def _extract_subst(self, ctx: ExtractContext, data: bytes) -> Iterable[AssetDraft]:
        rec = ctx.file
        if _ENTITY_RE.search(data):
            yield AssetDraft(
                kind="pcb_stackup",
                title=rec.name,
                locator="root",
                text=rec.name,
                fields=_compact({**catalog_fields(rec), "note": "declares XML entities: registered, not parsed"}),
                tags=["ads", "subst"],
                level=Level.CATALOG,
            )
            return
        from ..textutil import decode_text_bytes

        text = decode_text_bytes(data, errors="replace")
        parsed = _parse_subst_xml(text)
        if parsed is None:
            yield AssetDraft(
                kind="pcb_stackup",
                title=rec.name,
                locator="root",
                text=rec.name,
                fields=_compact({**catalog_fields(rec), "format": "ADS substrate", "note": "no XML substrate properties parsed"}),
                tags=["ads", "subst"],
                level=Level.CATALOG,
            )
            return
        sub = parsed.get("substrate") or {}
        searchable = " ".join([rec.name, *(f"{k}={v}" for k, v in sub.items())])
        yield AssetDraft(
            kind="pcb_stackup",
            title=rec.name,
            locator="root",
            text=searchable,
            fields=_compact({**catalog_fields(rec), **parsed}),
            tags=["ads", "subst", "substrate"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(searchable), "parser": "ads_subst"},
        )

    def _extract_wrk(self, ctx: ExtractContext, data: bytes) -> Iterable[AssetDraft]:
        rec = ctx.file
        if _is_binary(data):
            fields = _compact({
                **catalog_fields(rec),
                "format": "ADS workspace (binary)",
                "note": "binary ADS workspace file: registered, not parsed",
            })
            yield AssetDraft(
                kind="em_project",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields=fields,
                tags=["ads", "wrk", "binary"],
                level=Level.CATALOG,
            )
            return

        if _ENTITY_RE.search(data):
            fields = _compact({
                **catalog_fields(rec),
                "note": "declares XML entities: registered, not parsed",
            })
            yield AssetDraft(
                kind="ads_project",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields=fields,
                tags=["ads", "wrk"],
                level=Level.CATALOG,
            )
            return

        from ..textutil import decode_text_bytes

        raw_no_bom = data.removeprefix(b"\xef\xbb\xbf")
        stripped = raw_no_bom.lstrip()
        parsed: dict[str, Any]
        if stripped.startswith(b"<"):
            try:
                parsed = _parse_wrk_xml(raw_no_bom, rec.name.rsplit(".", 1)[0])
            except ElementTree.ParseError as exc:
                raise ValueError(f"ADS workspace XML could not be parsed: {str(exc)[:160]}") from exc
        else:
            text = decode_text_bytes(data, errors="replace")
            if not text.strip():
                raise ValueError(f"ADS file could not be read: {rec.name} is empty")
            parsed = _parse_wrk_text(text, rec.name.rsplit(".", 1)[0])

        fields = _compact({**catalog_fields(rec), **parsed})
        searchable = " ".join(
            [
                rec.name,
                parsed.get("workspace_name", ""),
                *parsed.get("libraries", []),
                *parsed.get("cells", []),
                *parsed.get("substrates", []),
                *parsed.get("comments", []),
            ]
        )
        ws_title = parsed.get("workspace_name")
        yield AssetDraft(
            kind="ads_project",
            title=f"{rec.name} ({ws_title})" if ws_title else rec.name,
            locator="root",
            text=searchable,
            fields=fields,
            tags=["ads", "wrk", "workspace"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(searchable), "parser": "ads_wrk"},
        )

    def _extract_dsn(self, ctx: ExtractContext, data: bytes) -> Iterable[AssetDraft]:
        rec = ctx.file
        if _is_binary(data):
            is_ole = data.startswith(OLE_MAGIC)
            note = (
                "binary schematic (OLE compound file, e.g. OrCAD/Capture): registered, not parsed"
                if is_ole
                else "binary schematic file: registered, not parsed"
            )
            fields = _compact({
                **catalog_fields(rec),
                "format": "OLE compound schematic" if is_ole else "binary schematic",
                "parse_depth": "catalog_runtime_required",
                "binary": True,
                "note": note,
            })
            yield AssetDraft(
                kind="em_project",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields=fields,
                tags=["ads", "dsn", "binary"],
                level=Level.CATALOG,
            )
            return

        from ..textutil import decode_text_bytes

        text = decode_text_bytes(data, errors="replace")
        if not text.strip():
            raise ValueError(f"ADS file could not be read: {rec.name} is empty")
        parsed = _parse_dsn_text(text)
        if parsed is None:
            fields = _compact({
                **catalog_fields(rec),
                "format": "schematic (text)",
                "note": "no ADS schematic tokens found (Component, VAR, PORT, Substrate, MSUB, Term): registered, not parsed",
            })
            yield AssetDraft(
                kind="ads_project",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields=fields,
                tags=["ads", "dsn"],
                level=Level.CATALOG,
            )
            return

        fields = _compact({**catalog_fields(rec), **parsed})
        searchable = " ".join(
            [
                rec.name,
                *parsed.get("components", []),
                *(f"{k} = {v}" for k, v in parsed.get("variables", {}).items()),
                *parsed.get("ports", []),
                *parsed.get("substrates", []),
            ]
        )
        yield AssetDraft(
            kind="ads_project",
            title=rec.name,
            locator="root",
            text=searchable,
            fields=fields,
            tags=["ads", "dsn", "schematic"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(searchable), "parser": "ads_dsn"},
        )

    def _extract_ds(self, ctx: ExtractContext, data: bytes) -> Iterable[AssetDraft]:
        rec = ctx.file
        probed = _probe_ds_header(data)
        if probed is None:
            fields = _compact({
                **catalog_fields(rec),
                "format": "ADS dataset (binary)",
                "parse_depth": "catalog_runtime_required",
                "runtime_required": True,
                "probe_bytes": len(data),
                "note": "opaque ADS dataset; no readable ASCII header tokens in first 64 KB (ADS runtime required)",
            })
            yield AssetDraft(
                kind="ads_project",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields=fields,
                tags=["ads", "ds", "dataset"],
                level=Level.CATALOG,
            )
            return

        fields = _compact({
            **catalog_fields(rec),
            **probed,
            "note": "header tokens probed statically from first 64 KB without ADS runtime",
        })
        searchable = " ".join(
            [
                rec.name,
                probed.get("ads_version") or "",
                *probed.get("indep", []),
                *probed.get("dep", []),
                *probed.get("s_params", []),
                *probed.get("variables", []),
            ]
        )
        yield AssetDraft(
            kind="ads_project",
            title=rec.name,
            locator="root",
            text=searchable,
            fields=fields,
            tags=["ads", "ds", "dataset"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(searchable), "parser": "ads_ds_probe", "probe_bytes": len(data)},
        )
