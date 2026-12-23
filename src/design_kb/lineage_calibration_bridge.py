"""Pure-stdlib cross-session bridge for ``calibration_profile``, ``hil_measurement``,
``merkle_lineage``, and ``tapeout_certificate`` inside ``.rfpack.zip v3`` bundles.

Uses existing Schema v15 tables (``roots``, ``files``, ``assets``, ``file_assets``,
``assets_fts``, ``asset_edges``) with zero schema bump and zero new mandatory
dependencies. Strictly enforces dual-layer ``roots.nda = 1`` exclusion and marks
every derived output with ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import hashlib
import json
import math
import zipfile
from collections import deque
from pathlib import Path
from typing import Any

from .causal_graph import nda_asset_ids
from .connectors.rfauto_helm import is_safe_rfpack_path
from .store import Store, utcnow
from .textutil import token_string

_MAX_RFPACK_BYTES = 16 * 1024 * 1024
_LINEAGE_KINDS = frozenset({
    "hil_measurement",
    "calibration_profile",
    "merkle_lineage",
    "tapeout_certificate",
})
_TARGET_JSON_BASENAMES: dict[str, str] = {
    "hil_measurement.json": "hil_measurement",
    "calibration_profile.json": "calibration_profile",
    "merkle_lineage.json": "merkle_lineage",
    "tapeout_certificate.json": "tapeout_certificate",
}


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _ensure_root(store: Store, *, root_name: str, source_name: str, nda: bool) -> str:
    row = store.conn.execute("SELECT id FROM roots WHERE name = ?", (root_name,)).fetchone()
    if row is not None:
        rid = str(row[0])
        store.conn.execute("UPDATE roots SET nda = ? WHERE id = ?", (1 if nda else 0, rid))
        return rid
    now = utcnow()
    rid = "lc_" + hashlib.sha256(root_name.encode("utf-8")).hexdigest()[:12]
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, ?, ?)",
        (rid, root_name, source_name, 1 if nda else 0, json.dumps({"source": "lineage_calibration_bridge"}), now),
    )
    return rid


def _extract_bundle_payloads(rfpack_path: Path) -> tuple[str, dict[str, Any], dict[str, dict[str, Any]]]:
    raw_bytes = rfpack_path.read_bytes()
    if len(raw_bytes) > _MAX_RFPACK_BYTES:
        raise ValueError(f"rfpack exceeds max size limit ({_MAX_RFPACK_BYTES} bytes)")
    bundle_sha = hashlib.sha256(raw_bytes).hexdigest()
    manifest: dict[str, Any] = {}
    extracted: dict[str, dict[str, Any]] = {}
    with zipfile.ZipFile(rfpack_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member = info.filename.replace("\\", "/")
            if not is_safe_rfpack_path(member):
                raise ValueError(f"unsafe path in rfpack archive: {member}")
            base = member.rsplit("/", 1)[-1].lower()
            if base == "manifest.json":
                try:
                    obj = json.loads(zf.read(info).decode("utf-8"))
                    if isinstance(obj, dict):
                        manifest = obj
                except (UnicodeDecodeError, ValueError):
                    pass
                continue
            if base in _TARGET_JSON_BASENAMES:
                kind = _TARGET_JSON_BASENAMES[base]
                try:
                    obj = json.loads(zf.read(info).decode("utf-8"))
                    if isinstance(obj, dict):
                        extracted[kind] = obj
                except (UnicodeDecodeError, ValueError):
                    continue
    return bundle_sha, manifest, extracted


def _insert_asset(
    store: Store,
    *,
    root_id: str,
    root_name: str,
    asset_id: str,
    kind: str,
    title: str,
    text: str,
    fields: dict[str, Any],
    tags: list[str],
    bundle_sha: str,
    now: str,
) -> None:
    file_id = f"lcf_{asset_id}"
    raw_json = json.dumps(fields, sort_keys=True, ensure_ascii=False)
    rel_path = f"{root_name}/{asset_id}.json"
    store.conn.execute(
        """
        INSERT OR REPLACE INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns,
            content_sha256, status, n_assets, scanned_at
        ) VALUES (?, ?, ?, ?, '.json', ?, 0, ?, 'ok', 1, ?)
        """,
        (file_id, root_id, rel_path, f"{asset_id}.json", len(raw_json.encode("utf-8")), bundle_sha, now),
    )
    store.conn.execute(
        """
        INSERT OR REPLACE INTO assets (
            asset_id, kind, title, text, fields_json, tags_json,
            locator, level, method, evidence_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'lineage_calibration_bridge', ?, ?)
        """,
        (
            asset_id,
            kind,
            title,
            text,
            raw_json,
            json.dumps(tags, ensure_ascii=False),
            f"bundle:{bundle_sha[:16]}:{kind}",
            json.dumps({"bundle_sha256": bundle_sha}),
            now,
        ),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (file_id, asset_id),
    )
    store.conn.execute("DELETE FROM assets_fts WHERE asset_id = ?", (asset_id,))
    store.conn.execute(
        "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?, ?, ?, ?)",
        (asset_id, token_string(title), token_string(text), token_string(" ".join(tags))),
    )


def _insert_edge(store: Store, src_id: str, dst_id: str, rel: str, now: str) -> None:
    if not src_id or not dst_id or src_id == dst_id:
        return
    store.conn.execute(
        """
        INSERT OR REPLACE INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at)
        VALUES (?, ?, ?, 1.0, 'lineage_calibration_bridge', ?)
        """,
        (src_id, dst_id, rel, now),
    )


def _load_existing_by_nda(store: Store, *, nda: bool) -> list[dict[str, Any]]:
    """Fetch existing lineage assets strictly within the matching NDA visibility partition."""
    nda_flag = 1 if nda else 0
    rows = store.conn.execute(
        """
        SELECT DISTINCT a.asset_id, a.kind, a.fields_json
        FROM assets a
        JOIN file_assets fa ON fa.asset_id = a.asset_id
        JOIN files f ON f.file_id = fa.file_id
        JOIN roots r ON r.id = f.root_id
        WHERE r.nda = ?
          AND a.kind IN ('hil_measurement', 'calibration_profile', 'merkle_lineage', 'tapeout_certificate')
        """,
        (nda_flag,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            fields = json.loads(str(row[2] or "{}"))
        except ValueError:
            fields = {}
        if isinstance(fields, dict):
            out.append({"asset_id": str(row[0]), "kind": str(row[1]), "fields": fields})
    return out


def ingest_calibration_hil_lineage_bundle(
    store: Store,
    rfpack_path: str | Path,
    *,
    root_name: str = "rfpack_lineage",
    nda: bool = False,
    session_id: str = "session_default",
) -> dict[str, Any]:
    """Ingest ``calibration_profile``, ``hil_measurement``, ``merkle_lineage``, and
    optional ``tapeout_certificate`` from an ``.rfpack.zip v3`` bundle into Schema v15.
    """
    target = Path(rfpack_path)
    if not target.is_file():
        raise FileNotFoundError(f"rfpack bundle not found: {target.name}")

    bundle_sha, manifest, extracted = _extract_bundle_payloads(target)
    now = utcnow()
    rid = _ensure_root(store, root_name=root_name, source_name=target.name, nda=nda)

    default_tpl = str(
        manifest.get("template_family")
        or manifest.get("template")
        or manifest.get("topology")
        or ""
    ).strip()
    merkle_payload = extracted.get("merkle_lineage") or {}
    merkle_root = str(merkle_payload.get("bundle_merkle_root") or merkle_payload.get("merkle_root") or "").strip()

    created_ids: dict[str, str] = {}
    for kind, payload in extracted.items():
        tpl = str(payload.get("template") or payload.get("topology") or default_tpl or "generic_rf").strip()
        aid = f"{kind[:4]}_" + hashlib.sha256(f"{root_name}:{bundle_sha}:{kind}".encode()).hexdigest()[:14]
        fields: dict[str, Any] = {
            **payload,
            "session_id": str(session_id),
            "bundle_sha256": bundle_sha,
            "bundle_name": target.name,
            "template": tpl,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
        if merkle_root and "bundle_merkle_root" not in fields:
            fields["bundle_merkle_root"] = merkle_root

        if kind == "hil_measurement":
            cal_method = str(payload.get("cal_method") or "unknown")
            title = f"HIL Measurement ({tpl}, {cal_method})"
            text = f"Session {session_id} HIL measurement {cal_method} status={payload.get('status', 'unknown')}"
        elif kind == "calibration_profile":
            pid = str(payload.get("profile_id") or aid)
            fields["profile_id"] = pid
            title = f"Calibration Profile {pid} ({tpl})"
            text = f"Session {session_id} calibration profile delta_er={payload.get('delta_er')} delta_f0_hz={payload.get('delta_f0_hz')}"
        elif kind == "merkle_lineage":
            stage = str(payload.get("stage") or "unknown")
            title = f"Merkle Lineage {stage} ({tpl})"
            text = f"Session {session_id} stage={stage} root={merkle_root[:16]}"
        else:
            verdict = str(payload.get("verdict") or payload.get("status") or "UNKNOWN")
            title = f"Tapeout Certificate {verdict} ({tpl})"
            text = f"Session {session_id} tapeout verdict={verdict} exit_code={payload.get('exit_code')}"

        tags = [kind, f"session:{session_id}", tpl]
        _insert_asset(
            store,
            root_id=rid,
            root_name=root_name,
            asset_id=aid,
            kind=kind,
            title=title,
            text=text,
            fields=fields,
            tags=tags,
            bundle_sha=bundle_sha,
            now=now,
        )
        created_ids[kind] = aid

    # Build deterministic cross-session lineage edges inside the same NDA visibility partition.
    existing = _load_existing_by_nda(store, nda=nda)
    by_root: dict[str, list[str]] = {}
    by_hil_sha: dict[str, list[str]] = {}
    by_profile_id: dict[str, list[str]] = {}
    for item in existing:
        f = item["fields"]
        item_aid = item["asset_id"]
        if item["kind"] == "merkle_lineage":
            mr = str(f.get("bundle_merkle_root") or f.get("merkle_root") or "").strip()
            if mr:
                by_root.setdefault(mr, []).append(item_aid)
        elif item["kind"] == "hil_measurement":
            ts = str(f.get("trace_sha256") or "").strip()
            if ts:
                by_hil_sha.setdefault(ts, []).append(item_aid)
        elif item["kind"] == "calibration_profile":
            pid = str(f.get("profile_id") or "").strip()
            if pid:
                by_profile_id.setdefault(pid, []).append(item_aid)

    edges_added = 0

    def _link(src: str, dst: str, rel: str) -> None:
        nonlocal edges_added
        if src and dst and src != dst:
            _insert_edge(store, src, dst, rel, now)
            edges_added += 1

    hil_id = created_ids.get("hil_measurement", "")
    cal_id = created_ids.get("calibration_profile", "")
    lin_id = created_ids.get("merkle_lineage", "")
    cert_id = created_ids.get("tapeout_certificate", "")

    if cal_id and hil_id:
        _link(cal_id, hil_id, "calibrated_by")
    if lin_id and hil_id:
        _link(lin_id, hil_id, "derived_from")
    if lin_id and cal_id:
        _link(lin_id, cal_id, "calibrated_by")
    if cert_id and lin_id:
        _link(lin_id, cert_id, "reverified_by")
        _link(cert_id, lin_id, "derived_from")

    # Cross-session links via declared parent_roots, source_hil_sha256, and profile_id.
    if cal_id:
        cal_payload = extracted["calibration_profile"]
        src_hil_sha = str(cal_payload.get("source_hil_sha256") or "").strip()
        for prev_hil in by_hil_sha.get(src_hil_sha, ()):
            _link(cal_id, prev_hil, "calibrated_by")
        parent_br = str(cal_payload.get("parent_bundle_root") or "").strip()
        for prev_lin in by_root.get(parent_br, ()):
            _link(cal_id, prev_lin, "derived_from")

    if lin_id:
        parent_roots = merkle_payload.get("parent_roots") or ()
        if isinstance(parent_roots, (list, tuple)):
            stage_low = str(merkle_payload.get("stage") or "").lower()
            is_reverify = bool(cert_id) or any(tok in stage_low for tok in ("reverify", "reverification", "tapeout", "refined"))
            for pr in parent_roots:
                pr_str = str(pr or "").strip()
                for prev_lin in by_root.get(pr_str, ()):
                    _link(lin_id, prev_lin, "derived_from")
                    if is_reverify:
                        _link(prev_lin, lin_id, "reverified_by")
        pid_ref = str(merkle_payload.get("profile_id") or "").strip()
        for prev_cal in by_profile_id.get(pid_ref, ()):
            _link(lin_id, prev_cal, "calibrated_by")

    store.conn.commit()
    return {
        "ok": True,
        "root_name": root_name,
        "nda": bool(nda),
        "session_id": str(session_id),
        "bundle_sha256": bundle_sha,
        "merkle_root": merkle_root,
        "ingested_kinds": sorted(created_ids.keys()),
        "asset_ids": created_ids,
        "n_assets_ingested": len(created_ids),
        "n_edges_linked": edges_added,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def trace_measurement_to_reverification(
    store: Store,
    *,
    template: str | None = None,
    bundle_root: str | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Trace cross-session ``measured -> sim_bias -> process_fix -> reverification`` chains.

    Enforces dual-layer ``roots.nda = 1`` exclusion (SQL filter + in-memory guard).
    """
    blocked = nda_asset_ids(store)
    total_row = store.conn.execute(
        "SELECT COUNT(*) FROM assets WHERE kind IN ('hil_measurement', 'calibration_profile', 'merkle_lineage', 'tapeout_certificate')"
    ).fetchone()
    total_lineage = int(total_row[0]) if total_row else 0

    rows = store.conn.execute(
        """
        SELECT a.asset_id, a.kind, a.title, a.fields_json
        FROM assets a
        WHERE a.kind IN ('hil_measurement', 'calibration_profile', 'merkle_lineage', 'tapeout_certificate')
          AND NOT EXISTS (
              SELECT 1
              FROM file_assets fa
              JOIN files f ON f.file_id = fa.file_id
              JOIN roots r ON r.id = f.root_id
              WHERE fa.asset_id = a.asset_id AND r.nda = 1
          )
        ORDER BY a.asset_id
        """
    ).fetchall()

    visible_nodes: dict[str, dict[str, Any]] = {}
    for row in rows:
        aid = str(row[0])
        if aid in blocked:
            continue
        kind = str(row[1])
        try:
            fields = json.loads(str(row[3] or "{}"))
        except ValueError:
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        visible_nodes[aid] = {
            "asset_id": aid,
            "kind": kind,
            "title": str(row[2] or ""),
            "session_id": str(fields.get("session_id") or ""),
            "template": str(fields.get("template") or ""),
            "merkle_root": str(fields.get("bundle_merkle_root") or fields.get("merkle_root") or ""),
            "profile_id": str(fields.get("profile_id") or ""),
            "fields": fields,
        }

    n_nda_excluded = max(len(blocked), max(0, total_lineage - len(visible_nodes)))

    edge_rows = store.conn.execute(
        "SELECT src_id, dst_id, rel FROM asset_edges ORDER BY src_id, dst_id, rel"
    ).fetchall()
    visible_edges: list[dict[str, str]] = []
    adj: dict[str, list[str]] = {aid: [] for aid in visible_nodes}
    for er in edge_rows:
        s, d, rel = str(er[0]), str(er[1]), str(er[2])
        if s in visible_nodes and d in visible_nodes:
            visible_edges.append({"src_id": s, "dst_id": d, "rel": rel})
            adj[s].append(d)
            adj[d].append(s)

    tpl_f = str(template or "").strip().lower()
    root_f = str(bundle_root or "").strip()
    pid_f = str(profile_id or "").strip()

    seen: set[str] = set()
    chains: list[dict[str, Any]] = []
    all_sessions: set[str] = set()

    for aid in sorted(visible_nodes):
        if aid in seen:
            continue
        comp: list[str] = []
        q = deque([aid])
        seen.add(aid)
        while q:
            cur = q.popleft()
            comp.append(cur)
            for nb in adj.get(cur, ()):
                if nb not in seen:
                    seen.add(nb)
                    q.append(nb)
        comp_set = set(comp)
        comp_nodes = [visible_nodes[c] for c in sorted(comp)]

        if tpl_f and not any(tpl_f in n["template"].lower() for n in comp_nodes):
            continue
        if root_f and not any(n["merkle_root"] == root_f for n in comp_nodes):
            continue
        if pid_f and not any(n["profile_id"] == pid_f for n in comp_nodes):
            continue

        measured = [n for n in comp_nodes if n["kind"] == "hil_measurement"]
        cal_profiles = [n for n in comp_nodes if n["kind"] == "calibration_profile"]
        lineage_nodes = [n for n in comp_nodes if n["kind"] == "merkle_lineage"]
        certs = [n for n in comp_nodes if n["kind"] == "tapeout_certificate"]
        sessions = sorted({n["session_id"] for n in comp_nodes if n["session_id"]})
        all_sessions.update(sessions)

        bias_items = []
        for src_node in cal_profiles + measured:
            f = src_node["fields"]
            d_er = _finite_float(f.get("delta_er"))
            d_f0 = _finite_float(f.get("delta_f0_hz"))
            er_nom = _finite_float(f.get("er_nominal"))
            er_cal = _finite_float(f.get("er_calibrated"))
            if any(v is not None for v in (d_er, d_f0, er_nom, er_cal)):
                bias_items.append({
                    "asset_id": src_node["asset_id"],
                    "er_nominal": er_nom,
                    "er_calibrated": er_cal,
                    "delta_er": d_er,
                    "delta_f0_hz": d_f0,
                })

        comp_edges = [e for e in visible_edges if e["src_id"] in comp_set and e["dst_id"] in comp_set]
        chains.append({
            "chain_id": "ch_" + hashlib.sha256("|".join(sorted(comp)).encode("utf-8")).hexdigest()[:12],
            "sessions": sessions,
            "measured": [
                {
                    "asset_id": n["asset_id"],
                    "session_id": n["session_id"],
                    "cal_method": n["fields"].get("cal_method"),
                    "snr_db": n["fields"].get("snr_db"),
                    "ota_mainlobe_err_db": n["fields"].get("ota_mainlobe_err_db"),
                    "afr_max_err": n["fields"].get("afr_max_err"),
                    "status": n["fields"].get("status"),
                }
                for n in measured
            ],
            "sim_bias_root_cause": bias_items,
            "process_correction": [
                {
                    "asset_id": n["asset_id"],
                    "session_id": n["session_id"],
                    "profile_id": n["profile_id"],
                    "delta_er": n["fields"].get("delta_er"),
                    "delta_f0_hz": n["fields"].get("delta_f0_hz"),
                    "process_fix": n["fields"].get("process_fix", ""),
                }
                for n in cal_profiles
            ],
            "reverification": [
                {
                    "asset_id": n["asset_id"],
                    "kind": n["kind"],
                    "session_id": n["session_id"],
                    "stage": n["fields"].get("stage"),
                    "merkle_root": n["merkle_root"],
                    "verdict": n["fields"].get("verdict"),
                    "exit_code": n["fields"].get("exit_code"),
                }
                for n in (lineage_nodes + certs)
            ],
            "edges": comp_edges,
            "chain_complete": bool(measured and (cal_profiles or bias_items) and (lineage_nodes or certs)),
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        })

    return {
        "chains": chains,
        "n_chains": len(chains),
        "n_edges": len(visible_edges),
        "n_nda_excluded_assets": n_nda_excluded,
        "sessions_spanned": sorted(all_sessions),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


__all__ = [
    "ingest_calibration_hil_lineage_bundle",
    "trace_measurement_to_reverification",
]
