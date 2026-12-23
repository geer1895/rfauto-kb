"""The engineering knowledge graph: deterministic relations between assets, and a
Personalized PageRank walk over them.

Every relation below is read out of what the assets themselves record — no model
is called, no physics is computed. Edges connect an asset to a *hub* (a template,
a rule, a document, a design run); assets that merely share an attribute are never
linked to each other. Like the full-text index, the edge table is derived data:
``build`` can make all of it again from the assets at any time.

The relation vocabulary (also in :data:`RELATIONS`, the machine-readable copy):

- ``uses_template``: a work asset (design_run, eval_point, design_point, s_param,
  recipe, verified_design) -> the template whose ``template`` name is the same
  asset's ``template_family``. Names are normalised (case, hyphen/underscore and
  any other non-alphanumeric run collapsed away). If no template name matches
  exactly, names where one normalised side is a prefix of the other (3+ chars)
  match with weight 0.5 — the same fallback tier the diagnoser uses.
- ``has_substrate``: design_run -> template assets whose ``substrate`` names the
  run's recorded substrate (``fields.substrate``, else
  ``fields.param_values_other.substrate``), excluding templates the run already
  points at through ``uses_template``. A template states its substrate either as
  a plain string or as an object with a ``name``; anything else cannot be matched
  against a run's name honestly and is skipped.
- ``triggered_rule``: design_run -> the rule assets named in its diagnosis:
  ids listed in ``fields.diagnosis.rules_applied`` (a list, or a single id) and
  the ``rule_id`` of each entry in ``fields.diagnosis.diagnoses``. Rules are
  looked up by the exact ``id`` field of ``rule`` assets.
- ``measured_by``: a run/point -> the ``s_param`` asset that is its curve.
  Matched only on what the records carry: a curve naming a ``run_id`` belongs to
  that design_run; a curve with the same ``folder``, ``point`` and ``file`` as a
  design_point's ``curve.file`` is that point's curve; an eval_point gets its
  curve only when the point itself names the curve file. A run's trials share the
  run's curve only through the run — linking each trial to every curve of the run
  would be the shared-attribute clique this graph avoids.
- ``derived_from``: the reverse of membership, so the walk can leave a hub again:
  eval_point -> design_run (``fields.run_id``); s_param -> the design_run it
  names or the design_point whose folder/point/file it matches;
  sensitivity_ranking -> design_run (``fields.source_run``, when it equals a
  recorded ``run_id``).
- ``governs_param``: sensitivity_ranking -> the template whose parameters it
  ranks (``fields.template``, matched like ``uses_template``).
- ``applies_to_template``: rule -> the template family it is written for, named in
  ``fields.applicable_models`` or ``fields.applicable_templates`` (matched like
  ``uses_template``). A rule for "all" models names nobody and gets no edge. This is
  what joins a rule to the runs of a family when no run's diagnosis names the rule,
  which is the common case in a library whose runs record only a count of rules applied.
- ``part_of``: section / table / figure -> the document asset of the same file,
  taken from ``file_assets.parent_asset_id`` when that is a document, otherwise
  from the file's ``document`` asset at locator ``root``.
- ``supported_by``: ``note:<note_id>`` -> each evidence asset of a design note
  that still takes part (status ``approved``, ``invalid_at`` NULL), for evidence
  assets that are still in the library. A note cites asset *ids*: when an
  evidence asset comes back from a re-scan with new content and therefore a new
  id, the note is not silently re-linked — its evidence now shows as missing
  until the note itself is revised.
- ``supersedes`` is deliberately absent: no run, recipe or verified-design
  record states that it replaces an earlier one, and ranking runs by cost would
  be this library's own judgement, not a record.
- ``near_duplicate_of``: a copy -> the asset chosen to stand for it, and that
  asset -> each of its copies, read from ``asset_duplicates`` (filled by
  ``dedup.py``). It says where else the same text is, nothing more. A full
  ``build`` makes these edges again from the table; :func:`index_duplicates`
  makes them alone. The PageRank walk leaves them out by default: a copy adds
  nothing to what a hit already said.

Path notation used by :func:`ppr_expand` and :func:`neighbors`: ``rel`` means the
edge was walked forward (from its ``src_id`` to its ``dst_id``), ``~rel`` means
backward (from ``dst_id`` to ``src_id``).
"""

from __future__ import annotations

import hashlib
import json
import mmap
import re
import struct
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from .store import Store

REL_USES_TEMPLATE = "uses_template"
REL_HAS_SUBSTRATE = "has_substrate"
REL_TRIGGERED_RULE = "triggered_rule"
REL_MEASURED_BY = "measured_by"
REL_DERIVED_FROM = "derived_from"
REL_GOVERNS_PARAM = "governs_param"
REL_APPLIES_TO_TEMPLATE = "applies_to_template"
REL_PART_OF = "part_of"
REL_SUPPORTED_BY = "supported_by"
REL_NEAR_DUPLICATE = "near_duplicate_of"
REL_VALIDATED_BY = "validated_by"
REL_REFUTED_BY = "refuted_by"

#: The vocabulary above: relation -> one-line description (meaning and direction).
RELATIONS: dict[str, str] = {
    REL_USES_TEMPLATE: "work asset -> template named by its template_family",
    REL_HAS_SUBSTRATE: "design_run -> template naming the same substrate",
    REL_TRIGGERED_RULE: "design_run -> rule named in its diagnosis",
    REL_MEASURED_BY: "run/point -> the s_param asset that is its curve",
    REL_DERIVED_FROM: "point/curve/ranking -> the run or point it belongs to",
    REL_GOVERNS_PARAM: "sensitivity_ranking -> template whose parameters it ranks",
    REL_APPLIES_TO_TEMPLATE: "rule -> template family it is written for",
    REL_PART_OF: "section/table/figure -> document asset of the same file",
    REL_SUPPORTED_BY: "note -> each evidence asset of an active note",
    REL_NEAR_DUPLICATE: "copy <-> the asset that stands for it (dedup.py)",
    REL_VALIDATED_BY: "claim/prior/note -> validation receipt confirming it",
    REL_REFUTED_BY: "claim/prior/note -> validation receipt refuting it",
}

_NOTE_PREFIX = "note:"
_WEIGHT_EXACT = 1.0
_WEIGHT_PREFIX = 0.5
_RUN_KIND = "design_run"
_POINT_KIND = "design_point"
_CURVE_KIND = "s_param"
_TRIAL_KIND = "eval_point"
_RANKING_KIND = "sensitivity_ranking"
_RULE_KIND = "rule"
_EVERY_TEMPLATE = ("all", "*", "any", "")  # what a rule for every model family says
# Kinds whose fields carry links, and the (narrow) fields each relation reads.
# One multi-path json_extract per row: the whole record is parsed once, not once
# per field, and the large bodies of a run asset are never pulled into Python.
_KIND_QUERIES: dict[str, str] = {
    _RUN_KIND: (
        "SELECT asset_id, json_extract(fields_json, '$.template_family') AS fam, "
        "json_extract(fields_json, '$.run_id') AS rid, "
        "json_extract(fields_json, '$.substrate') AS sub, "
        "json_extract(fields_json, '$.param_values_other.substrate') AS psub, "
        "json_extract(fields_json, '$.diagnosis') AS diag "
        "FROM assets WHERE kind = 'design_run'"
    ),
    _TRIAL_KIND: (
        "SELECT asset_id, json_extract(fields_json, '$.template_family') AS fam, "
        "json_extract(fields_json, '$.run_id') AS rid, "
        "json_extract(fields_json, '$.source_file') AS sfile, "
        "json_extract(fields_json, '$.curve.file') AS curve_file "
        "FROM assets WHERE kind = 'eval_point'"
    ),
    _POINT_KIND: (
        "SELECT asset_id, json_extract(fields_json, '$.template_family') AS fam, "
        "json_extract(fields_json, '$.folder') AS folder, "
        "json_extract(fields_json, '$.point') AS point, "
        "json_extract(fields_json, '$.curve.file') AS curve_file "
        "FROM assets WHERE kind = 'design_point'"
    ),
    _CURVE_KIND: (
        "SELECT asset_id, json_extract(fields_json, '$.template_family') AS fam, "
        "json_extract(fields_json, '$.run_id') AS rid, "
        "json_extract(fields_json, '$.folder') AS folder, "
        "json_extract(fields_json, '$.point') AS point, "
        "json_extract(fields_json, '$.file') AS file "
        "FROM assets WHERE kind = 's_param'"
    ),
    "recipe": (
        "SELECT asset_id, json_extract(fields_json, '$.template_family') AS fam "
        "FROM assets WHERE kind = 'recipe'"
    ),
    "verified_design": (
        "SELECT asset_id, json_extract(fields_json, '$.template_family') AS fam "
        "FROM assets WHERE kind = 'verified_design'"
    ),
    _RANKING_KIND: (
        "SELECT asset_id, json_extract(fields_json, '$.template') AS tpl, "
        "json_extract(fields_json, '$.source_run') AS srun "
        "FROM assets WHERE kind = 'sensitivity_ranking'"
    ),
    _RULE_KIND: (
        "SELECT asset_id, json_extract(fields_json, '$.applicable_models') AS models, "
        "json_extract(fields_json, '$.applicable_templates') AS templates "
        "FROM assets WHERE kind = 'rule'"
    ),
}
# What the membership index needs: who a run_id belongs to, and which curve sits where.
_RUN_INDEX_SQL = (
    "SELECT asset_id, json_extract(fields_json, '$.run_id') AS rid FROM assets WHERE kind = 'design_run'"
)
_CURVE_INDEX_SQL = (
    "SELECT asset_id, json_extract(fields_json, '$.run_id') AS rid, "
    "json_extract(fields_json, '$.folder') AS folder, "
    "json_extract(fields_json, '$.point') AS point, "
    "json_extract(fields_json, '$.file') AS file FROM assets WHERE kind = 's_param'"
)
_POINT_INDEX_SQL = (
    "SELECT asset_id, json_extract(fields_json, '$.folder') AS folder, "
    "json_extract(fields_json, '$.point') AS point, "
    "json_extract(fields_json, '$.curve.file') AS curve_file FROM assets WHERE kind = 'design_point'"
)
_STRUCTURE_SELECT = (
    "SELECT a.asset_id AS aid, fa.parent_asset_id AS pid, fa.file_id AS fid "
    "FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
    "WHERE a.kind IN ('section', 'table', 'figure')"
)
_NOTE_SELECT = (
    "SELECT n.note_id AS nid, e.asset_id AS aid FROM design_notes n "
    "JOIN design_note_evidence e ON e.note_id = n.note_id "
    "WHERE n.status = 'approved' AND n.invalid_at IS NULL"
)
_CHUNK = 400


def _norm_key(name: Any) -> str:
    """Lowercase and strip everything that is not a letter or a digit."""
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _json(value: Any) -> Any:
    """Parse the JSON text that json_extract hands back for an object field."""
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return None
    return None


def _chunk_list(ids: Sequence[str]) -> list[list[str]]:
    return [list(ids[start : start + _CHUNK]) for start in range(0, len(ids), _CHUNK)]


def _marks(chunk: Sequence[str]) -> str:
    return ",".join("?" * len(chunk))


# ------------------------------------------------------------------ hub lookups
def _load_templates(conn: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """(normalised template name -> asset ids, normalised substrate name -> asset ids),
    both id-sorted so that several templates recording the same name stay deterministic."""
    by_name: dict[str, list[str]] = {}
    by_substrate: dict[str, list[str]] = {}
    for asset_id, fields_json in conn.execute(
        "SELECT asset_id, fields_json FROM assets WHERE kind = 'template'"
    ):
        try:
            fields = json.loads(fields_json or "{}")
        except ValueError:
            continue
        name = fields.get("template")
        if not isinstance(name, str) or not name:
            continue
        by_name.setdefault(_norm_key(name), []).append(asset_id)
        substrate = fields.get("substrate")
        if isinstance(substrate, dict):
            substrate = substrate.get("name")
        if isinstance(substrate, str) and substrate:
            by_substrate.setdefault(_norm_key(substrate), []).append(asset_id)
    for index in (by_name, by_substrate):
        for ids in index.values():
            ids.sort()
    return by_name, by_substrate


def _load_rules(conn: Any) -> dict[str, list[str]]:
    """Rule id -> the rule assets carrying it, id-sorted for determinism."""
    out: dict[str, list[str]] = {}
    for asset_id, fields_json in conn.execute("SELECT asset_id, fields_json FROM assets WHERE kind = 'rule'"):
        try:
            rule_id = json.loads(fields_json or "{}").get("id")
        except ValueError:
            continue
        if isinstance(rule_id, str) and rule_id.strip():
            out.setdefault(rule_id.strip(), []).append(asset_id)
    for ids in out.values():
        ids.sort()
    return out


def _load_documents(conn: Any) -> tuple[set[str], dict[str, str]]:
    """Document asset ids, and each file's document asset at locator ``root``."""
    doc_ids: set[str] = set()
    by_file: dict[str, str] = {}
    for row in conn.execute(
        "SELECT fa.file_id AS fid, a.asset_id AS aid FROM assets a "
        "JOIN file_assets fa ON fa.asset_id = a.asset_id "
        "WHERE a.kind = 'document' AND a.locator = 'root' ORDER BY a.asset_id"
    ):
        doc_ids.add(row["aid"])
        by_file.setdefault(row["fid"], row["aid"])
    return doc_ids, by_file


def _match_templates(by_name: dict[str, list[str]], family: Any) -> tuple[list[str], float]:
    """(template asset ids, weight): exact normalised name first, else one prefix tier."""
    key = _norm_key(family)
    if not key:
        return [], 0.0
    exact = by_name.get(key)
    if exact:
        return list(exact), _WEIGHT_EXACT
    if len(key) < 3:
        return [], 0.0
    prefix = sorted(name for name in by_name if len(name) >= 3 and (name.startswith(key) or key.startswith(name)))
    return [asset_id for name in prefix for asset_id in by_name[name]], _WEIGHT_PREFIX


def _names(value: Any) -> list[Any]:
    """The names a rule is written for: a list as recorded, or a single name; anything else is nothing."""
    if isinstance(value, str) and value[:1] in "[\"":
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, (str, int, float)) and str(item).strip()]
    return [value] if isinstance(value, str) and value.strip() else []


def _named_rules(diagnosis: Any) -> list[tuple[str, str]]:
    """(rule id, source method) that a run's diagnosis names; stable order, deduped."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    block = _json(diagnosis)
    if not isinstance(block, dict):
        return out
    applied = block.get("rules_applied")
    if isinstance(applied, str) and applied.strip():
        candidates = [applied.strip()]
    elif isinstance(applied, list):
        candidates = [str(item).strip() for item in applied if isinstance(item, str) and str(item).strip()]
    else:
        candidates = []
    for rule_id in candidates:
        if rule_id and rule_id not in seen:
            seen.add(rule_id)
            out.append((rule_id, "fields.diagnosis.rules_applied"))
    for entry in block.get("diagnoses") or []:
        if isinstance(entry, dict) and isinstance(entry.get("rule_id"), str) and entry["rule_id"].strip():
            rule_id = entry["rule_id"].strip()
            if rule_id not in seen:
                seen.add(rule_id)
                out.append((rule_id, "fields.diagnosis.diagnoses[].rule_id"))
    return out


def _existing_assets(conn: Any, ids: set[str]) -> set[str]:
    out: set[str] = set()
    for chunk in _chunk_list(sorted(ids)):
        out.update(row[0] for row in conn.execute(
            f"SELECT asset_id FROM assets WHERE asset_id IN ({_marks(chunk)})", chunk))
    return out


# ------------------------------------------------------------------- extraction
class _Extractor:
    """Reads the assets once and assembles every edge the records state.

    Three hub indexes — templates, rules, documents — and the membership index of
    runs and curves are always read over the whole library, so a partial build can
    still see who the re-extracted assets belong to. Only the *edge pass* is
    narrowed to the requested ids.
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.templates_by_name, self.templates_by_substrate = _load_templates(conn)
        self.rules = _load_rules(conn)
        self.doc_ids, self.docs_by_file = _load_documents(conn)
        self.edges: dict[tuple[str, str, str], tuple[float, str]] = {}
        self.seen: set[str] = set()
        self.runs_by_rid: dict[str, list[str]] = {}
        self.curves_by_run: dict[str, list[tuple[str, str]]] = {}
        self.curves_by_key: dict[tuple[str, str, str], list[str]] = {}
        self.points_by_key: dict[tuple[str, str, str], list[str]] = {}

    def add(self, src: str, dst: str, rel: str, weight: float, method: str) -> None:
        if src and dst and src != dst:
            self.edges.setdefault((src, dst, rel), (weight, method))
            self.seen.add(src)

    # -- membership index: read over the whole library, even for a partial build
    def _index_runs_and_curves(self) -> None:
        for asset_id, rid in self.conn.execute(_RUN_INDEX_SQL):
            if isinstance(rid, str) and rid:
                self.runs_by_rid.setdefault(rid, []).append(asset_id)
        for asset_id, rid, folder, point, file in self.conn.execute(_CURVE_INDEX_SQL):
            if isinstance(rid, str) and rid:
                self.curves_by_run.setdefault(rid, []).append((asset_id, file))
            key = (folder, point, file)
            if all(isinstance(part, str) and part for part in key):
                self.curves_by_key.setdefault(key, []).append(asset_id)
        for asset_id, folder, point, curve_file in self.conn.execute(_POINT_INDEX_SQL):
            key = (folder, point, curve_file)
            if all(isinstance(part, str) and part for part in key):
                self.points_by_key.setdefault(key, []).append(asset_id)
        for index in (self.runs_by_rid, self.curves_by_key, self.points_by_key):
            for entries in index.values():
                entries.sort()
        for entries in self.curves_by_run.values():
            entries.sort()

    # -- the edge pass, narrowed to ``chunks`` (None: every asset)
    def _work_rows(self, chunks: list[list[str]] | None) -> list[tuple[str, list[Any]]]:
        out: list[tuple[str, list[Any]]] = []
        for kind, sql in _KIND_QUERIES.items():
            if chunks is None:
                rows = list(self.conn.execute(sql + " ORDER BY asset_id"))
            else:
                rows = []
                for chunk in chunks:
                    rows.extend(self.conn.execute(
                        sql + f" AND asset_id IN ({_marks(chunk)}) ORDER BY asset_id", chunk))
            if rows:
                out.append((kind, rows))
        return out

    def collect(self, chunks: list[list[str]] | None, note_ids: list[str] | None) -> None:
        """``chunks``: asset-id chunks to re-extract (None for all); ``note_ids``:
        design notes to redo on top of the notes citing the chunks."""
        self._index_runs_and_curves()
        for kind, rows in self._work_rows(chunks):
            for row in rows:
                if kind not in (_RANKING_KIND, _RULE_KIND):
                    self._uses_template(row["asset_id"], row["fam"])
                if kind == _RUN_KIND:
                    self._run_edges(row)
                elif kind == _TRIAL_KIND:
                    self._trial_edges(row)
                elif kind == _POINT_KIND:
                    self._point_edges(row)
                elif kind == _CURVE_KIND:
                    self._curve_edges(row)
                elif kind == _RANKING_KIND:
                    self._ranking_edges(row)
                elif kind == _RULE_KIND:
                    self._rule_edges(row)
        self._collect_structures(chunks)
        notes: set[str] = set(note_ids or [])
        if chunks is not None:
            notes.update(self._notes_citing([item for chunk in chunks for item in chunk]))
        self._collect_notes(None if chunks is None and note_ids is None else sorted(notes))
        self._collect_outcome_receipts(chunks)

    def _uses_template(self, asset_id: str, family: Any) -> None:
        template_ids, weight = _match_templates(self.templates_by_name, family)
        for target in template_ids:
            self.add(asset_id, target, REL_USES_TEMPLATE, weight, "fields.template_family")

    def _run_edges(self, row: Any) -> None:
        asset_id = row["asset_id"]
        used = set(_match_templates(self.templates_by_name, row["fam"])[0])
        substrate = row["sub"] if isinstance(row["sub"], str) and row["sub"] else row["psub"]
        key = _norm_key(substrate) if isinstance(substrate, str) else ""
        for target in self.templates_by_substrate.get(key, []) if key else ():
            if target not in used:
                self.add(asset_id, target, REL_HAS_SUBSTRATE, _WEIGHT_EXACT, "fields.substrate")
        for rule_id, method in _named_rules(row["diag"]):
            for target in self.rules.get(rule_id, []):
                self.add(asset_id, target, REL_TRIGGERED_RULE, _WEIGHT_EXACT, method)
        if isinstance(row["rid"], str) and row["rid"]:
            for curve_id, _file in self.curves_by_run.get(row["rid"], []):
                self.add(asset_id, curve_id, REL_MEASURED_BY, _WEIGHT_EXACT, "fields.run_id")

    def _trial_edges(self, row: Any) -> None:
        asset_id, rid = row["asset_id"], row["rid"]
        if not isinstance(rid, str) or not rid:
            return
        for run_id in self.runs_by_rid.get(rid, []):
            self.add(asset_id, run_id, REL_DERIVED_FROM, _WEIGHT_EXACT, "fields.run_id")
        named = {part for part in (row["curve_file"], row["sfile"]) if isinstance(part, str) and part}
        if named:
            for curve_id, file in self.curves_by_run.get(rid, []):
                if file in named:
                    self.add(asset_id, curve_id, REL_MEASURED_BY, _WEIGHT_EXACT, "fields.curve.file/source_file")

    def _point_edges(self, row: Any) -> None:
        key = (row["folder"], row["point"], row["curve_file"])
        if all(isinstance(part, str) and part for part in key):
            for curve_id in self.curves_by_key.get(key, []):
                self.add(row["asset_id"], curve_id, REL_MEASURED_BY, _WEIGHT_EXACT,
                         "fields.folder+point+curve.file")

    def _curve_edges(self, row: Any) -> None:
        asset_id = row["asset_id"]
        if isinstance(row["rid"], str) and row["rid"]:
            for run_id in self.runs_by_rid.get(row["rid"], []):
                self.add(asset_id, run_id, REL_DERIVED_FROM, _WEIGHT_EXACT, "fields.run_id")
        key = (row["folder"], row["point"], row["file"])
        if all(isinstance(part, str) and part for part in key):
            for point_id in self.points_by_key.get(key, []):
                self.add(asset_id, point_id, REL_DERIVED_FROM, _WEIGHT_EXACT, "fields.folder+point+file")

    def _ranking_edges(self, row: Any) -> None:
        asset_id = row["asset_id"]
        template_ids, weight = _match_templates(self.templates_by_name, row["tpl"])
        for target in template_ids:
            self.add(asset_id, target, REL_GOVERNS_PARAM, weight, "fields.template")
        if isinstance(row["srun"], str) and row["srun"].strip():
            for run_id in self.runs_by_rid.get(row["srun"].strip(), []):
                self.add(asset_id, run_id, REL_DERIVED_FROM, _WEIGHT_EXACT, "fields.source_run")

    def _rule_edges(self, row: Any) -> None:
        asset_id = row["asset_id"]
        for column, method in (("models", "fields.applicable_models"), ("templates", "fields.applicable_templates")):
            names = _names(row[column])
            for name in names:
                if str(name).strip().lower() in _EVERY_TEMPLATE:
                    continue
                targets, weight = _match_templates(self.templates_by_name, name)
                for target in targets:
                    self.add(asset_id, target, REL_APPLIES_TO_TEMPLATE, weight, method)

    def _collect_structures(self, chunks: list[list[str]] | None) -> None:
        if chunks is None:
            rows = list(self.conn.execute(_STRUCTURE_SELECT))
        else:
            rows = []
            for chunk in chunks:
                rows.extend(self.conn.execute(
                    _STRUCTURE_SELECT + f" AND a.asset_id IN ({_marks(chunk)}) ORDER BY a.asset_id", chunk))
        for row in rows:
            asset_id, parent, file_id = row["aid"], row["pid"], row["fid"]
            target = parent if isinstance(parent, str) and parent in self.doc_ids else self.docs_by_file.get(file_id)
            if isinstance(target, str) and target != asset_id:
                method = "file_assets.parent_asset_id" if target == parent else "file_assets.document_of_file"
                self.add(asset_id, target, REL_PART_OF, _WEIGHT_EXACT, method)

    def _notes_citing(self, asset_ids: list[str]) -> set[str]:
        """Active or not: every note that cites one of these assets gets rebuilt."""
        citing: set[str] = set()
        for chunk in _chunk_list(asset_ids):
            citing.update(row[0] for row in self.conn.execute(
                "SELECT DISTINCT note_id FROM design_note_evidence "
                f"WHERE asset_id IN ({_marks(chunk)})", chunk))
        return citing

    def _hub_incoming_sources(self, hub_ids: list[str]) -> set[str]:
        """Find existing assets that should point AT newly added/updated hub assets."""
        if not hub_ids:
            return set()
        hub_kinds: dict[str, list[str]] = {
            "template": [], "rule": [], "design_run": [], "document": [],
            "s_param": [], "design_point": [], "eval_point": [],
        }
        for chunk in _chunk_list(hub_ids):
            for row in self.conn.execute(
                f"SELECT asset_id, kind FROM assets WHERE asset_id IN ({_marks(chunk)})", chunk
            ):
                if row["kind"] in hub_kinds:
                    hub_kinds[row["kind"]].append(row["asset_id"])
        sources: set[str] = set()
        if hub_kinds["template"]:
            tpl_names: set[str] = set()
            tpl_subs: set[str] = set()
            for chunk in _chunk_list(hub_kinds["template"]):
                for row in self.conn.execute(
                    f"SELECT fields_json FROM assets WHERE asset_id IN ({_marks(chunk)})", chunk
                ):
                    fields = _json(row[0]) or {}
                    if isinstance(fields.get("template"), str):
                        tpl_names.add(_norm_key(fields["template"]))
                    sub = fields.get("substrate")
                    if isinstance(sub, dict):
                        sub = sub.get("name")
                    if isinstance(sub, str):
                        tpl_subs.add(_norm_key(sub))
            tpl_names.discard("")
            tpl_subs.discard("")
            if tpl_names or tpl_subs:
                for kind in (_RUN_KIND, _TRIAL_KIND, _POINT_KIND, _CURVE_KIND, "recipe", "verified_design"):
                    for row in self.conn.execute(_KIND_QUERIES[kind]):
                        fam_key = _norm_key(row["fam"])
                        if fam_key and any(
                            fam_key == n or (len(fam_key) >= 3 and len(n) >= 3 and (fam_key.startswith(n) or n.startswith(fam_key)))
                            for n in tpl_names
                        ):
                            sources.add(row["asset_id"])
                        elif kind == _RUN_KIND and tpl_subs:
                            sub = row["sub"] if isinstance(row["sub"], str) and row["sub"] else row["psub"]
                            if _norm_key(sub) in tpl_subs:
                                sources.add(row["asset_id"])
                for row in self.conn.execute(_KIND_QUERIES[_RANKING_KIND]):
                    t_key = _norm_key(row["tpl"])
                    if t_key and any(
                        t_key == n or (len(t_key) >= 3 and len(n) >= 3 and (t_key.startswith(n) or n.startswith(t_key)))
                        for n in tpl_names
                    ):
                        sources.add(row["asset_id"])
                for row in self.conn.execute(_KIND_QUERIES[_RULE_KIND]):
                    for col in ("models", "templates"):
                        for name in _names(row[col]):
                            n_key = _norm_key(name)
                            if n_key and any(
                                n_key == n or (len(n_key) >= 3 and len(n) >= 3 and (n_key.startswith(n) or n.startswith(n_key)))
                                for n in tpl_names
                            ):
                                sources.add(row["asset_id"])
        if hub_kinds["rule"]:
            rule_ids: set[str] = set()
            for chunk in _chunk_list(hub_kinds["rule"]):
                for row in self.conn.execute(
                    f"SELECT json_extract(fields_json, '$.id') FROM assets WHERE asset_id IN ({_marks(chunk)})", chunk
                ):
                    if isinstance(row[0], str) and row[0].strip():
                        rule_ids.add(row[0].strip())
            if rule_ids:
                for row in self.conn.execute(_KIND_QUERIES[_RUN_KIND]):
                    if any(rid in rule_ids for rid, _m in _named_rules(row["diag"])):
                        sources.add(row["asset_id"])
        if hub_kinds["design_run"]:
            rids: set[str] = set()
            for chunk in _chunk_list(hub_kinds["design_run"]):
                for row in self.conn.execute(
                    f"SELECT json_extract(fields_json, '$.run_id') FROM assets WHERE asset_id IN ({_marks(chunk)})", chunk
                ):
                    if isinstance(row[0], str) and row[0].strip():
                        rids.add(row[0].strip())
            if rids:
                for kind in (_TRIAL_KIND, _CURVE_KIND):
                    for row in self.conn.execute(_KIND_QUERIES[kind]):
                        if isinstance(row["rid"], str) and row["rid"] in rids:
                            sources.add(row["asset_id"])
                for row in self.conn.execute(_KIND_QUERIES[_RANKING_KIND]):
                    if isinstance(row["srun"], str) and row["srun"].strip() in rids:
                        sources.add(row["asset_id"])
        if hub_kinds["document"]:
            file_ids: set[str] = set()
            doc_set = set(hub_kinds["document"])
            for chunk in _chunk_list(hub_kinds["document"]):
                for row in self.conn.execute(
                    f"SELECT file_id FROM file_assets WHERE asset_id IN ({_marks(chunk)})", chunk
                ):
                    file_ids.add(row[0])
            for row in self.conn.execute(_STRUCTURE_SELECT):
                if row["fid"] in file_ids or row["pid"] in doc_set:
                    sources.add(row["aid"])
        if hub_kinds["s_param"]:
            curve_rids: set[str] = set()
            curve_keys: set[tuple[str, str, str]] = set()
            curve_files: set[tuple[str, str]] = set()
            for chunk in _chunk_list(hub_kinds["s_param"]):
                for row in self.conn.execute(
                    f"SELECT json_extract(fields_json, '$.run_id') AS rid, "
                    f"json_extract(fields_json, '$.folder') AS folder, "
                    f"json_extract(fields_json, '$.point') AS point, "
                    f"json_extract(fields_json, '$.file') AS file "
                    f"FROM assets WHERE asset_id IN ({_marks(chunk)})",
                    chunk,
                ):
                    rid, folder, point, file = row["rid"], row["folder"], row["point"], row["file"]
                    if isinstance(rid, str) and rid:
                        curve_rids.add(rid)
                        if isinstance(file, str) and file:
                            curve_files.add((rid, file))
                    if all(isinstance(part, str) and part for part in (folder, point, file)):
                        curve_keys.add((folder, point, file))
            if curve_rids:
                for row in self.conn.execute(_KIND_QUERIES[_RUN_KIND]):
                    if isinstance(row["rid"], str) and row["rid"] in curve_rids:
                        sources.add(row["asset_id"])
            if curve_files:
                for row in self.conn.execute(_KIND_QUERIES[_TRIAL_KIND]):
                    rid = row["rid"]
                    if isinstance(rid, str) and rid:
                        if any((rid, f) in curve_files for f in (row["curve_file"], row["sfile"]) if isinstance(f, str) and f):
                            sources.add(row["asset_id"])
            if curve_keys:
                for row in self.conn.execute(_KIND_QUERIES[_POINT_KIND]):
                    key = (row["folder"], row["point"], row["curve_file"])
                    if key in curve_keys:
                        sources.add(row["asset_id"])
        if hub_kinds["design_point"]:
            point_keys: set[tuple[str, str, str]] = set()
            for chunk in _chunk_list(hub_kinds["design_point"]):
                for row in self.conn.execute(
                    f"SELECT json_extract(fields_json, '$.folder') AS folder, "
                    f"json_extract(fields_json, '$.point') AS point, "
                    f"json_extract(fields_json, '$.curve.file') AS curve_file "
                    f"FROM assets WHERE asset_id IN ({_marks(chunk)})",
                    chunk,
                ):
                    key = (row["folder"], row["point"], row["curve_file"])
                    if all(isinstance(part, str) and part for part in key):
                        point_keys.add(key)
            if point_keys:
                for row in self.conn.execute(_KIND_QUERIES[_CURVE_KIND]):
                    key = (row["folder"], row["point"], row["file"])
                    if key in point_keys:
                        sources.add(row["asset_id"])
        if hub_kinds["eval_point"]:
            eval_rids: set[str] = set()
            for chunk in _chunk_list(hub_kinds["eval_point"]):
                for row in self.conn.execute(
                    f"SELECT json_extract(fields_json, '$.run_id') AS rid "
                    f"FROM assets WHERE asset_id IN ({_marks(chunk)})",
                    chunk,
                ):
                    if isinstance(row["rid"], str) and row["rid"]:
                        eval_rids.add(row["rid"])
            if eval_rids:
                for row in self.conn.execute(_KIND_QUERIES[_RUN_KIND]):
                    if isinstance(row["rid"], str) and row["rid"] in eval_rids:
                        sources.add(row["asset_id"])
        return sources

    def _collect_outcome_receipts(self, chunks: list[list[str]] | None) -> None:
        """Load durable validation/refutation receipts so they survive full graph rebuilds."""
        has_table = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'outcome_receipts'"
        ).fetchone()
        if not has_table:
            return
        if chunks is None:
            rows = list(self.conn.execute(
                "SELECT source_asset_id, target_asset_id, outcome FROM outcome_receipts "
                "ORDER BY created_at, rowid"
            ))
        else:
            rows = []
            for chunk in chunks:
                marks = _marks(chunk)
                rows.extend(self.conn.execute(
                    f"SELECT source_asset_id, target_asset_id, outcome FROM outcome_receipts "
                    f"WHERE source_asset_id IN ({marks}) OR target_asset_id IN ({marks}) "
                    f"ORDER BY created_at, rowid",
                    (*chunk, *chunk),
                ))
        for src_id, dst_id, outcome in rows:
            rel = str(outcome or "").strip()
            if rel in (REL_VALIDATED_BY, REL_REFUTED_BY):
                self.add(src_id, dst_id, rel, _WEIGHT_EXACT, "outcome_receipts")

    def _collect_notes(self, note_ids: list[str] | None) -> None:
        if note_ids is None:
            rows = list(self.conn.execute(_NOTE_SELECT))
        else:
            rows = []
            for chunk in _chunk_list(note_ids):
                rows.extend(self.conn.execute(f"{_NOTE_SELECT} AND n.note_id IN ({_marks(chunk)})", chunk))
        by_note: dict[str, list[str]] = {}
        for row in rows:
            by_note.setdefault(row["nid"], []).append(row["aid"])
        present = _existing_assets(self.conn, {aid for aids in by_note.values() for aid in aids})
        for note_id in sorted(by_note):
            for asset_id in sorted(set(by_note[note_id]) & present):
                self.add(f"{_NOTE_PREFIX}{note_id}", asset_id, REL_SUPPORTED_BY, _WEIGHT_EXACT,
                         "design_note_evidence.asset_id")


# ----------------------------------------------------------------------- build
def build(store: Store, *, asset_ids: Sequence[str] | None = None) -> dict[str, Any]:
    """Derive every relation from the assets and write them through ``store.set_edges``.

    Without ``asset_ids``: a full build — the whole edge table is cleared first,
    then made again. With ``asset_ids``: a partial build — the outgoing edges of
    these ids are cleared (and the edges of design notes citing them, or naming a
    ``note:`` id directly), then re-extracted; edges other assets point *at*
    these ids stay, because they are derived from those other assets' records.
    One transaction either way. Returns ``{"edges", "by_rel", "assets_seen",
    "seconds", "partial"}``, where ``assets_seen`` counts the distinct sources
    that produced at least one edge.
    """
    started = time.perf_counter()
    conn = store.conn
    requested = [str(a) for a in asset_ids] if asset_ids is not None else None
    note_ids = sorted({a for a in (requested or []) if a.startswith(_NOTE_PREFIX)})
    asset_ids = [a for a in (requested or []) if not a.startswith(_NOTE_PREFIX)]
    partial = requested is not None
    joined = False
    if conn.in_transaction:  # a caller's transaction is open: join it, do not commit for it
        conn.execute("SAVEPOINT dkb_graph")
        joined = True
    try:
        extractor = _Extractor(conn)
        if partial:
            extra_sources = extractor._hub_incoming_sources(asset_ids) - set(asset_ids)
            citing_notes = extractor._notes_citing(asset_ids)
            clear_ids = [*asset_ids, *note_ids, *(f"{_NOTE_PREFIX}{nid}" for nid in citing_notes)]
            store.clear_edges(clear_ids)
            expanded_ids = sorted(set(asset_ids) | extra_sources)
            expanded_chunks = _chunk_list(expanded_ids)
            all_note_ids = sorted({*note_ids, *citing_notes})
            extractor.collect(expanded_chunks, all_note_ids)
        else:
            store.clear_edges([row[0] for row in conn.execute("SELECT DISTINCT src_id FROM asset_edges")])
            extractor.collect(None, None)
        rows = [(src, dst, rel, weight, method)
                for (src, dst, rel), (weight, method) in sorted(extractor.edges.items())]
        written = store.set_edges(rows)
        if not partial:
            # The table of copies was cleared with everything else: make its edges again.
            written += _duplicate_edges(store)
        if joined:
            conn.execute("RELEASE SAVEPOINT dkb_graph")
        else:
            conn.commit()
    except BaseException:
        if joined:
            conn.execute("ROLLBACK TO SAVEPOINT dkb_graph")
            conn.execute("RELEASE SAVEPOINT dkb_graph")
        else:
            conn.rollback()
        raise
    by_rel: dict[str, int] = {}
    for _src, _dst, rel, _weight, _method in rows:
        by_rel[rel] = by_rel.get(rel, 0) + 1
    copies = conn.execute("SELECT COUNT(*) FROM asset_duplicates").fetchone()[0]
    if copies and not partial:
        by_rel[REL_NEAR_DUPLICATE] = 2 * copies
    return {
        "edges": written,
        "by_rel": by_rel,
        "assets_seen": len(extractor.seen),
        "seconds": round(time.perf_counter() - started, 3),
        "partial": partial,
    }


def index_assets(store: Store, asset_ids: Sequence[str]) -> dict[str, Any]:
    """Rebuild the edges of one file's assets; what the pipeline calls after a re-scan."""
    return build(store, asset_ids=asset_ids)


def _duplicate_edges(store: Store) -> int:
    """Write the ``near_duplicate_of`` edges again from ``asset_duplicates``; inside the caller's transaction."""
    rows = store.conn.execute(
        "SELECT asset_id, canonical_id, similarity, method FROM asset_duplicates ORDER BY asset_id"
    ).fetchall()
    edges = []
    for copy, canonical, similarity, method in rows:
        weight = float(similarity) if similarity is not None else 1.0
        edges.append((copy, canonical, REL_NEAR_DUPLICATE, weight, f"dedup:{method}"))
        edges.append((canonical, copy, REL_NEAR_DUPLICATE, weight, f"dedup:{method}"))
    return store.set_edges(edges)


def index_duplicates(store: Store) -> int:
    """Make every ``near_duplicate_of`` edge again from what ``dkb dedup mark`` wrote.

    Only these edges are touched, in one transaction. Call it after marking copies:
    a partial rebuild of other assets' edges leaves them alone.
    """
    conn = store.conn
    store.delete_edges_of(REL_NEAR_DUPLICATE)
    written = _duplicate_edges(store)
    conn.commit()
    return written


# ------------------------------------------------------------------------- PPR
_Adjacency = dict[str, list[tuple[str, str, float]]]
# The adjacency lists of the whole graph, kept per store while its relations do not change.
# Reading every relation once costs a few hundred milliseconds on a real library; a walk from a
# handful of seeds then costs little, and a server answers many walks in a row.
_ADJACENCY: WeakKeyDictionary = WeakKeyDictionary()
_ADJACENCY_LOCK = threading.RLock()


def _adjacency(store: Store, skip: frozenset[str]) -> tuple[_Adjacency, _Adjacency]:
    """``(forward, backward)`` adjacency lists: node -> sorted ``[(neighbour, rel, weight)]``.

    Relations named in ``skip`` are left out. Kept until this connection writes a relation
    (``store.edge_generation``) or another connection commits to the library (SQLite's
    ``data_version``).
    """
    conn = store.conn
    generation = (store.edge_generation, conn.execute("PRAGMA data_version").fetchone()[0], skip)
    with _ADJACENCY_LOCK:
        kept = _ADJACENCY.get(store)
        if kept is not None and kept[0] == generation:
            return kept[1], kept[2]
    out_adj: _Adjacency = {}
    in_adj: _Adjacency = {}
    for src, dst, rel, weight in conn.execute("SELECT src_id, dst_id, rel, weight FROM asset_edges"):
        if rel in skip:
            continue
        out_adj.setdefault(src, []).append((dst, rel, float(weight)))
        in_adj.setdefault(dst, []).append((src, rel, float(weight)))
    for adjacency in (out_adj, in_adj):
        for entries in adjacency.values():
            entries.sort()
    with _ADJACENCY_LOCK:
        _ADJACENCY[store] = (generation, out_adj, in_adj)
    return out_adj, in_adj


def ppr_expand(
    store: Store,
    seed_ids: Sequence[str],
    *,
    alpha: float = 0.5,
    steps: int = 10,
    top_k: int = 12,
    skip: Sequence[str] = (REL_NEAR_DUPLICATE,),
    max_neighbors: int = 256,
) -> list[dict[str, Any]]:
    """Personalized PageRank over the edges, walked in both directions.

    At each iteration a node hands ``alpha`` of its mass to its neighbours along
    incident edges (either direction, in proportion to their weights); a larger
    ``alpha`` therefore spreads farther. At most ``steps`` power iterations run,
    stopping early once the scores settle. Seeds are excluded from the result;
    the remaining ``top_k`` nodes are returned best first, ties broken by id,
    each with its hop count and the shortest path from the seed set: ``rel`` for
    a forward walk, ``~rel`` for a backward walk. Deterministic throughout.
    Relations named in ``skip`` are not walked; by default that is
    ``near_duplicate_of``, which only says where else a text is.
    ``max_neighbors`` caps per-node fan-out to guard against super-hub blowup.
    """
    seeds = sorted({str(seed) for seed in seed_ids if str(seed)})
    if not seeds or steps < 0 or top_k <= 0:
        return []
    alpha = min(max(float(alpha), 0.0), 1.0)
    out_adj, in_adj = _adjacency(store, frozenset(skip))
    seed_set = set(seeds)
    share = 1.0 / len(seeds)
    cap = max(int(max_neighbors), 1)

    def _incident(node: str) -> list[tuple[str, str, float]]:
        inc = out_adj.get(node, []) + in_adj.get(node, [])
        if len(inc) > cap:
            inc.sort(key=lambda item: (-item[2], item[0], item[1]))
            inc = inc[:cap]
        return inc

    scores: dict[str, float] = {seed: share for seed in seeds}
    for _ in range(steps):
        nxt: dict[str, float] = {}
        for node, mass in scores.items():
            incident = _incident(node)
            total = sum(weight for _neighbor, _rel, weight in incident)
            if total <= 0.0:  # nothing to walk: the mass stays where it is
                nxt[node] = nxt.get(node, 0.0) + alpha * mass
            else:
                for neighbor, _rel, weight in incident:
                    nxt[neighbor] = nxt.get(neighbor, 0.0) + alpha * mass * (weight / total)
        for seed in seeds:  # the (1 - alpha) remainder always comes back to the seeds
            nxt[seed] = nxt.get(seed, 0.0) + (1.0 - alpha) * share
        delta = sum(abs(nxt.get(node, 0.0) - mass) for node, mass in scores.items())
        delta += sum(abs(mass) for node, mass in nxt.items() if node not in scores)
        scores = nxt
        if delta < 1e-12:
            break
    # Breadth-first from the seed set: hop counts and one deterministic shortest
    # path per node (first discovery wins; neighbours are visited in sorted order).
    dist = {seed: 0 for seed in seeds}
    parent: dict[str, tuple[str, str]] = {}
    queue = list(seeds)
    head = 0
    while head < len(queue):
        node = queue[head]
        head += 1
        forward = [(other, rel, False, w) for other, rel, w in out_adj.get(node, [])]
        backward = [(other, rel, True, w) for other, rel, w in in_adj.get(node, [])]
        edges_here = forward + backward
        if len(edges_here) > cap:
            edges_here.sort(key=lambda part: (-part[3], part[0], part[1], part[2]))
            edges_here = edges_here[:cap]
        for other, rel, back, _w in sorted(edges_here, key=lambda part: (part[0], part[1], part[2])):
            if other not in dist:
                dist[other] = dist[node] + 1
                parent[other] = (node, f"~{rel}" if back else rel)
                queue.append(other)
    ranked = sorted(
        ((node, mass) for node, mass in scores.items() if node not in seed_set and mass > 0.0),
        key=lambda item: (-item[1], item[0]),
    )
    results: list[dict[str, Any]] = []
    for node, mass in ranked[:top_k]:
        path: list[dict[str, str]] = []
        walker = node
        while walker not in seed_set:
            previous, notation = parent[walker]
            path.append({"id": walker, "rel": notation})
            walker = previous
        path.reverse()
        path_summary = " -> ".join(step["rel"] for step in path)
        results.append({
            "id": node,
            "score": mass,
            "hops": dist[node],
            "path": path,
            "path_summary": path_summary,
        })
    return results


def _node_label(store: Store, node_id: str, cache: dict[str, str]) -> str:
    """Compact human-readable label for a graph node (asset kind or ``design_note``)."""
    if node_id in cache:
        return cache[node_id]
    if node_id.startswith(_NOTE_PREFIX):
        label = "design_note"
    else:
        row = store.conn.execute(
            "SELECT kind FROM assets WHERE asset_id = ?", (node_id,)
        ).fetchone()
        label = str(row[0]) if row is not None and row[0] else node_id
    cache[node_id] = label
    return label


def explain_path(
    store: Store,
    src_id: str,
    dst_id: str,
    *,
    max_hops: int = 4,
    skip: Sequence[str] = (REL_NEAR_DUPLICATE,),
) -> dict[str, Any]:
    """Shortest undirected BFS path between ``src_id`` and ``dst_id`` over ``asset_edges``.

    Uses the cached adjacency lists. Returns
    ``{"found", "hops", "nodes", "edges", "summary"}`` where each edge is
    ``{"src", "rel", "dst"}`` and backward edges are prefixed with ``~``.
    """
    src = str(src_id or "")
    dst = str(dst_id or "")
    not_found: dict[str, Any] = {
        "found": False, "hops": -1, "nodes": [], "edges": [], "summary": "",
    }
    if not src or not dst or max_hops < 0:
        return not_found
    if src == dst:
        label = _node_label(store, src, {})
        return {"found": True, "hops": 0, "nodes": [src], "edges": [], "summary": label}

    out_adj, in_adj = _adjacency(store, frozenset(skip))
    visited: set[str] = {src}
    parent: dict[str, tuple[str, str]] = {}
    queue: list[tuple[str, int]] = [(src, 0)]
    head = 0
    found = False
    while head < len(queue):
        node, depth = queue[head]
        head += 1
        if depth >= max_hops:
            continue
        forward = [(other, rel, False) for other, rel, _w in out_adj.get(node, [])]
        backward = [(other, rel, True) for other, rel, _w in in_adj.get(node, [])]
        for other, rel, is_back in sorted(forward + backward, key=lambda part: (part[0], part[2], part[1])):
            if other in visited:
                continue
            visited.add(other)
            parent[other] = (node, f"~{rel}" if is_back else rel)
            if other == dst:
                found = True
                break
            queue.append((other, depth + 1))
        if found:
            break

    if not found:
        return not_found

    nodes: list[str] = []
    edges: list[dict[str, str]] = []
    walker = dst
    while walker != src:
        prev, notation = parent[walker]
        nodes.append(walker)
        edges.append({"src": prev, "rel": notation, "dst": walker})
        walker = prev
    nodes.append(src)
    nodes.reverse()
    edges.reverse()

    label_cache: dict[str, str] = {}
    parts = [_node_label(store, nodes[0], label_cache)]
    for edge in edges:
        parts.append(edge["rel"])
        parts.append(_node_label(store, edge["dst"], label_cache))
    return {
        "found": True,
        "hops": len(edges),
        "nodes": nodes,
        "edges": edges,
        "summary": " -> ".join(parts),
    }


# ------------------------------------------------------------------- neighbours
def neighbors(store: Store, seeds: Sequence[str], *, hops: int = 1, limit: int = 200) -> dict[str, Any]:
    """The graph around ``seeds``: nodes with kind and title, the edges among
    them, and any design notes in reach — what a CLI or MCP tool renders."""
    empty: dict[str, Any] = {"nodes": [], "edges": [], "notes": []}
    seed_set = sorted({str(seed) for seed in seeds if str(seed)})
    if not seed_set or hops < 0 or limit <= 0:
        return empty
    why: dict[str, tuple[int, str]] = {seed: (0, "seed") for seed in seed_set}
    parent_rel: dict[str, tuple[str, str]] = {}
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    frontier = seed_set
    for depth in range(1, hops + 1):
        if not frontier:
            break
        reached: list[str] = []
        for row in [*store.edges_from(frontier), *store.edges_to(frontier)]:
            src, dst, rel = row["src_id"], row["dst_id"], row["rel"]
            found.setdefault((src, dst, rel), {
                "src": src, "dst": dst, "rel": rel,
                "weight": float(row["weight"]), "source_method": row["source_method"],
            })
            if dst not in why:
                why[dst] = (depth, f"via {rel} from {src}")
                parent_rel[dst] = (src, rel)
                reached.append(dst)
            if src not in why:
                why[src] = (depth, f"via ~{rel} from {dst}")
                parent_rel[src] = (dst, f"~{rel}")
                reached.append(src)
        frontier = sorted(set(reached))

    def _rel_chain(node: str) -> list[str]:
        chain: list[str] = []
        walker = node
        seen: set[str] = set()
        while walker in parent_rel and walker not in seen:
            seen.add(walker)
            prev, notation = parent_rel[walker]
            chain.append(notation)
            walker = prev
        chain.reverse()
        return chain

    kind_title: dict[str, tuple[str, str]] = {}
    asset_ids = [node for node in sorted(why) if not node.startswith(_NOTE_PREFIX)]
    for chunk in _chunk_list(asset_ids):
        for row in store.conn.execute(
            f"SELECT asset_id, kind, title FROM assets WHERE asset_id IN ({_marks(chunk)})", chunk
        ):
            kind_title[row["asset_id"]] = (row["kind"], row["title"])
    nodes: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    for node in sorted(why, key=lambda item: (why[item][0], item)):
        if len(nodes) >= limit:
            break
        depth, reached_via = why[node]
        chain = _rel_chain(node)
        if node.startswith(_NOTE_PREFIX):
            note = store.get_note(node[len(_NOTE_PREFIX):])
            if note is not None:
                notes.append(note)
            nodes.append({
                "id": node, "kind": "design_note",
                "title": (note or {}).get("claim", ""),
                "hops": depth, "why": reached_via, "path": chain,
            })
        else:
            kind, title = kind_title.get(node, ("unknown", ""))
            nodes.append({
                "id": node, "kind": kind, "title": title,
                "hops": depth, "why": reached_via, "path": chain,
            })
    kept = {item["id"] for item in nodes}
    edges = sorted(
        (entry for key, entry in found.items() if key[0] in kept and key[1] in kept),
        key=lambda entry: (entry["src"], entry["dst"], entry["rel"]),
    )
    return {"nodes": nodes, "edges": edges, "notes": notes}


# ----------------------------------------------------------------------- stats
def stats(store: Store) -> dict[str, Any]:
    """``store.edge_stats()`` plus, per relation, how many distinct sources it
    has, and how many assets of each kind no edge touches at all."""
    base = store.edge_stats()
    sources_by_rel = {
        row["rel"]: row["n"] for row in store.conn.execute(
            "SELECT rel, COUNT(DISTINCT src_id) AS n FROM asset_edges GROUP BY rel ORDER BY rel"
        )
    }
    unlinked_by_kind = {
        row["kind"]: row["n"] for row in store.conn.execute(
            "SELECT a.kind AS kind, COUNT(*) AS n FROM assets a WHERE NOT EXISTS ("
            "SELECT 1 FROM asset_edges e WHERE e.src_id = a.asset_id OR e.dst_id = a.asset_id) "
            "GROUP BY a.kind ORDER BY n DESC, a.kind"
        )
    }
    return {**base, "sources_by_rel": sources_by_rel, "unlinked_by_kind": unlinked_by_kind}


# ---------------------------------------------------------------------------
# Wave W9: Pure-stdlib read-only mmap-CSR disk graph store (zero full-RAM dict)
# ---------------------------------------------------------------------------

_CSR_MAGIC = b"RFKBCSR1"
_CSR_VERSION = 1


def _graph_db_stamp(store: Store) -> str:
    """Deterministic stamp of the current ``asset_edges`` table contents."""
    h = hashlib.sha256()
    cnt = 0
    for src, dst, rel, weight in store.conn.execute(
        "SELECT src_id, dst_id, rel, weight FROM asset_edges ORDER BY src_id, dst_id, rel, weight"
    ):
        cnt += 1
        h.update(f"{src}\x00{dst}\x00{rel}\x00{float(weight):.17g}\n".encode())
    return f"{cnt}:{h.hexdigest()[:24]}"


def _pack_csr_section(
    adj: dict[str, list[tuple[str, str, float]]],
    node_to_idx: dict[str, int],
    rel_to_id: dict[str, int],
    n_nodes: int,
) -> tuple[bytes, bytes, bytes, bytes]:
    indptr = bytearray((n_nodes + 1) * 4)
    indices = bytearray()
    weights = bytearray()
    rel_ids = bytearray()
    pos = 0
    for nid, n_idx in node_to_idx.items():
        struct.pack_into("<I", indptr, n_idx * 4, pos)
        entries = adj.get(nid)
        if entries:
            for other, rel, w in entries:
                indices.extend(struct.pack("<I", node_to_idx[other]))
                weights.extend(struct.pack("<d", float(w)))
                rel_ids.extend(struct.pack("<H", rel_to_id[rel]))
                pos += 1
    struct.pack_into("<I", indptr, n_nodes * 4, pos)
    return bytes(indptr), bytes(indices), bytes(weights), bytes(rel_ids)


def build_mmap_csr(store: Store, out_dir: str | Path) -> dict[str, Any]:
    """Serialize ``asset_edges`` into a compact read-only mmap-CSR binary + JSON sidecar."""
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    bin_path = dest / "graph_csr.bin"
    meta_path = dest / "graph_csr.meta.json"

    out_adj: dict[str, list[tuple[str, str, float]]] = {}
    in_adj: dict[str, list[tuple[str, str, float]]] = {}
    node_set: set[str] = set()
    rel_set: set[str] = set()
    n_edges = 0
    h = hashlib.sha256()

    for src, dst, rel, weight in store.conn.execute(
        "SELECT src_id, dst_id, rel, weight FROM asset_edges ORDER BY src_id, dst_id, rel, weight"
    ):
        w = float(weight)
        out_adj.setdefault(src, []).append((dst, rel, w))
        in_adj.setdefault(dst, []).append((src, rel, w))
        node_set.add(src)
        node_set.add(dst)
        rel_set.add(rel)
        n_edges += 1
        h.update(f"{src}\x00{dst}\x00{rel}\x00{w:.17g}\n".encode())

    node_ids = sorted(node_set)
    rel_vocab = sorted(rel_set)
    node_to_idx = {nid: i for i, nid in enumerate(node_ids)}
    rel_to_id = {r: i for i, r in enumerate(rel_vocab)}
    stamp = f"{n_edges}:{h.hexdigest()[:24]}"

    out_ip, out_idx, out_w, out_r = _pack_csr_section(out_adj, node_to_idx, rel_to_id, len(node_ids))
    in_ip, in_idx, in_w, in_r = _pack_csr_section(in_adj, node_to_idx, rel_to_id, len(node_ids))

    buf = bytearray()
    buf.extend(_CSR_MAGIC)
    buf.extend(struct.pack("<II", _CSR_VERSION, 0))
    sections: dict[str, list[int]] = {}
    for name, payload in (
        ("out_indptr", out_ip),
        ("out_indices", out_idx),
        ("out_weights", out_w),
        ("out_rel_ids", out_r),
        ("in_indptr", in_ip),
        ("in_indices", in_idx),
        ("in_weights", in_w),
        ("in_rel_ids", in_r),
    ):
        pad = (-len(buf)) & 7
        if pad:
            buf.extend(b"\x00" * pad)
        off = len(buf)
        buf.extend(payload)
        sections[name] = [off, len(payload)]

    bin_path.write_bytes(bytes(buf))
    meta = {
        "magic": _CSR_MAGIC.decode("ascii"),
        "version": _CSR_VERSION,
        "db_stamp": stamp,
        "node_count": len(node_ids),
        "edge_count": n_edges,
        "node_ids": node_ids,
        "rel_vocab": rel_vocab,
        "sections": sections,
        "bin_bytes": len(buf),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {
        "ok": True,
        "bin_path": str(bin_path),
        "meta_path": str(meta_path),
        "node_count": len(node_ids),
        "edge_count": n_edges,
        "bin_bytes": len(buf),
        "db_stamp": stamp,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


class MmapCsrGraph:
    """Zero-copy read-only mmap-CSR graph store with deterministic Windows-safe close."""

    def __init__(self, out_dir: str | Path) -> None:
        self._dir = Path(out_dir)
        self._bin_path = self._dir / "graph_csr.bin"
        self._meta_path = self._dir / "graph_csr.meta.json"
        if not self._bin_path.is_file() or not self._meta_path.is_file():
            raise FileNotFoundError(f"mmap-CSR files missing under {self._dir}")

        meta = json.loads(self._meta_path.read_text(encoding="utf-8"))
        if meta.get("magic") != _CSR_MAGIC.decode("ascii") or int(meta.get("version") or 0) != _CSR_VERSION:
            raise ValueError("invalid mmap-CSR sidecar magic or version")

        self.db_stamp: str = str(meta.get("db_stamp") or "")
        self.node_ids: list[str] = list(meta.get("node_ids") or [])
        self._node_to_idx: dict[str, int] = {nid: i for i, nid in enumerate(self.node_ids)}
        self.rel_vocab: list[str] = list(meta.get("rel_vocab") or [])
        self.node_count: int = int(meta.get("node_count") or len(self.node_ids))
        self.edge_count: int = int(meta.get("edge_count") or 0)
        sections = dict(meta.get("sections") or {})

        self._fh = self._bin_path.open("rb")
        try:
            self._mm = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
            if self._mm[:8] != _CSR_MAGIC:
                raise ValueError("invalid mmap-CSR binary magic header")
            self._root_mv = memoryview(self._mm)
            self._views: list[memoryview] = []

            def _slice_cast(name: str, fmt: str) -> memoryview:
                off, length = sections[name]
                raw_v = self._root_mv[off : off + length]
                self._views.append(raw_v)
                if length == 0:
                    return raw_v
                typed = raw_v.cast(fmt)
                self._views.append(typed)
                return typed

            self._out_indptr = _slice_cast("out_indptr", "I")
            self._out_indices = _slice_cast("out_indices", "I")
            self._out_weights = _slice_cast("out_weights", "d")
            self._out_rel_ids = _slice_cast("out_rel_ids", "H")
            self._in_indptr = _slice_cast("in_indptr", "I")
            self._in_indices = _slice_cast("in_indices", "I")
            self._in_weights = _slice_cast("in_weights", "d")
            self._in_rel_ids = _slice_cast("in_rel_ids", "H")
            self._closed = False
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> MmapCsrGraph:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Release all memoryviews before closing mmap and file handle (Windows-safe)."""
        if getattr(self, "_closed", True):
            return
        self._closed = True
        for attr in (
            "_out_indptr", "_out_indices", "_out_weights", "_out_rel_ids",
            "_in_indptr", "_in_indices", "_in_weights", "_in_rel_ids",
        ):
            setattr(self, attr, None)
        for v in reversed(getattr(self, "_views", [])):
            try:
                v.release()
            except Exception:
                pass
        self._views = []
        root_mv = getattr(self, "_root_mv", None)
        if root_mv is not None:
            try:
                root_mv.release()
            except Exception:
                pass
            self._root_mv = None
        mm = getattr(self, "_mm", None)
        if mm is not None:
            try:
                mm.close()
            except Exception:
                pass
            self._mm = None
        fh = getattr(self, "_fh", None)
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
            self._fh = None

    def is_stale(self, store: Store) -> bool:
        return _graph_db_stamp(store) != self.db_stamp

    def _incident_raw(
        self,
        node_idx: int,
        *,
        skip_ids: frozenset[int],
        direction: str = "both",
    ) -> list[tuple[int, int, float, bool]]:
        out: list[tuple[int, int, float, bool]] = []
        if direction in ("out", "both"):
            s = int(self._out_indptr[node_idx])
            e = int(self._out_indptr[node_idx + 1])
            for pos in range(s, e):
                rid = int(self._out_rel_ids[pos])
                if rid not in skip_ids:
                    out.append((int(self._out_indices[pos]), rid, float(self._out_weights[pos]), False))
        if direction in ("in", "both"):
            s = int(self._in_indptr[node_idx])
            e = int(self._in_indptr[node_idx + 1])
            for pos in range(s, e):
                rid = int(self._in_rel_ids[pos])
                if rid not in skip_ids:
                    out.append((int(self._in_indices[pos]), rid, float(self._in_weights[pos]), True))
        return out

    def neighbors(
        self,
        node_id: str,
        *,
        direction: str = "both",
        skip: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        n_idx = self._node_to_idx.get(str(node_id))
        if n_idx is None:
            return []
        skip_set = frozenset(i for i, r in enumerate(self.rel_vocab) if r in skip)
        raw = self._incident_raw(n_idx, skip_ids=skip_set, direction=direction)
        return [
            {
                "id": self.node_ids[nb],
                "rel": f"~{self.rel_vocab[rid]}" if is_back else self.rel_vocab[rid],
                "weight": w,
            }
            for nb, rid, w, is_back in raw
        ]

    def personalized_pagerank(
        self,
        seed_ids: Sequence[str],
        *,
        alpha: float = 0.5,
        steps: int = 10,
        top_k: int = 12,
        skip: Sequence[str] = (REL_NEAR_DUPLICATE,),
        max_neighbors: int = 256,
    ) -> list[dict[str, Any]]:
        seeds = sorted({str(s) for s in seed_ids if str(s) in self._node_to_idx})
        if not seeds or steps < 0 or top_k <= 0:
            return []
        alpha = min(max(float(alpha), 0.0), 1.0)
        skip_set = frozenset(i for i, r in enumerate(self.rel_vocab) if r in skip)
        seed_idx_set = {self._node_to_idx[s] for s in seeds}
        share = 1.0 / len(seeds)
        cap = max(int(max_neighbors), 1)

        def _inc_capped(ni: int) -> list[tuple[int, int, float]]:
            raw = self._incident_raw(ni, skip_ids=skip_set, direction="both")
            items = [(nb, rid, w) for nb, rid, w, _b in raw]
            if len(items) > cap:
                items.sort(key=lambda t: (-t[2], self.node_ids[t[0]], self.rel_vocab[t[1]]))
                items = items[:cap]
            return items

        scores: dict[int, float] = {si: share for si in seed_idx_set}
        for _ in range(steps):
            nxt: dict[int, float] = {}
            for ni, mass in scores.items():
                inc = _inc_capped(ni)
                total = sum(w for _nb, _r, w in inc)
                if total <= 0.0:
                    nxt[ni] = nxt.get(ni, 0.0) + alpha * mass
                else:
                    for nb, _r, w in inc:
                        nxt[nb] = nxt.get(nb, 0.0) + alpha * mass * (w / total)
            for si in seed_idx_set:
                nxt[si] = nxt.get(si, 0.0) + (1.0 - alpha) * share
            delta = sum(abs(nxt.get(ni, 0.0) - mass) for ni, mass in scores.items())
            delta += sum(abs(mass) for ni, mass in nxt.items() if ni not in scores)
            scores = nxt
            if delta < 1e-12:
                break

        ranked = sorted(
            ((ni, mass) for ni, mass in scores.items() if ni not in seed_idx_set and mass > 0.0),
            key=lambda item: (-item[1], self.node_ids[item[0]]),
        )
        return [
            {"id": self.node_ids[ni], "score": mass}
            for ni, mass in ranked[:top_k]
        ]


def open_mmap_csr(out_dir: str | Path, *, store: Store | None = None) -> MmapCsrGraph | None:
    """Open a validated mmap-CSR graph; return ``None`` if absent, corrupt, or stale."""
    try:
        g = MmapCsrGraph(out_dir)
    except Exception:
        return None
    if store is not None and g.is_stale(store):
        g.close()
        return None
    return g
