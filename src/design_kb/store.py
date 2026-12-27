"""The SQLite library: roots, the file catalog, assets, and the full-text index.

Design rules that come from other people's painful experience:

- The file hash and the hash of the extracted text are different things and
  never stand in for each other.
- Assets are keyed by content, so two identical files share one set of assets
  and a re-scan of an unchanged file writes nothing.
- Deleting a file's assets only removes rows no other file still points to.
- The full-text index is derived data. It can be rebuilt from ``assets`` at any
  time, and nothing else depends on it.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from array import array
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contracts import AssetDraft, FileRecord
from .ids import short_id
from .textutil import token_string

SCHEMA_VERSION = 15

FACET_KINDS = frozenset({
    "design_run", "eval_point", "design_point", "s_param", "template",
    "recipe", "sensitivity_ranking", "verified_design", "em_project", "design",
    "pcb", "pcb_stackup",
})

STATUS_OK = "ok"
STATUS_EMPTY = "empty"  # a connector ran and reported nothing: not a success
STATUS_FAILED = "failed"
STATUS_MISSING = "missing"  # seen before, gone from disk now

# The full-text index stems English words: "place", "placed" and "placement" are one term
# there, so a question in other words than the passage still finds it. The text is cut
# into tokens before it reaches the index (see textutil), so the tokenizer only stems.
_FTS = """CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
    asset_id UNINDEXED, title, body, tags, tokenize='porter unicode61'
);"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roots (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    nda INTEGER NOT NULL DEFAULT 0,
    options_json TEXT NOT NULL DEFAULT '{}',
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    content_sha256 TEXT,
    container TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    connector_id TEXT,
    connector_version TEXT,
    level INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    n_assets INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    scanned_at TEXT NOT NULL,
    extracted_at TEXT,
    claimed_by TEXT,
    claims_json TEXT,
    UNIQUE (root_id, rel_path)
);
CREATE INDEX IF NOT EXISTS files_root_ext ON files (root_id, ext);
CREATE INDEX IF NOT EXISTS files_hash ON files (content_sha256);
CREATE INDEX IF NOT EXISTS files_claimed_by ON files (claimed_by);
CREATE TABLE IF NOT EXISTS assets (
    asset_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    fields_json TEXT NOT NULL DEFAULT '{}',
    tags_json TEXT NOT NULL DEFAULT '[]',
    locator TEXT NOT NULL DEFAULT '',
    level INTEGER NOT NULL,
    method TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assets_kind ON assets (kind);
CREATE INDEX IF NOT EXISTS assets_kind_created ON assets (kind, created_at);
CREATE TABLE IF NOT EXISTS file_assets (
    file_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    parent_asset_id TEXT,
    PRIMARY KEY (file_id, asset_id, ordinal)
);
CREATE INDEX IF NOT EXISTS file_assets_asset ON file_assets (asset_id);
""" + _FTS + """
-- Where each asset's row of the full-text index is. Asked for a row by asset id,
-- that index has to be read whole; asked by row id, it is a lookup. Re-indexing
-- a library file by file was quadratic before this table existed.
CREATE TABLE IF NOT EXISTS fts_rows (
    asset_id TEXT PRIMARY KEY,
    rowid INTEGER NOT NULL
);
-- Designs a person marked as good. The pack and the context pack put them first.
CREATE TABLE IF NOT EXISTS promotions (
    asset_id TEXT PRIMARY KEY,
    note TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
-- What a model said about an asset, held back until a person has looked at it.
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_asset ON reviews (asset_id);
-- One vector per asset and per encoder.
CREATE TABLE IF NOT EXISTS asset_vectors (
    asset_id TEXT NOT NULL,
    encoder TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (asset_id, encoder)
);
CREATE INDEX IF NOT EXISTS asset_vectors_encoder_asset ON asset_vectors (encoder, asset_id);
-- Relations stated between assets, derived deterministically from what the assets record
-- (see graph.py). Derived data like the full-text index: rebuildable from the assets at any
-- time. An id that starts with "note:" is a design note, not an asset.
CREATE TABLE IF NOT EXISTS asset_edges (
    src_id TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    rel TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    source_method TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (src_id, dst_id, rel)
);
CREATE INDEX IF NOT EXISTS asset_edges_dst ON asset_edges (dst_id, rel);
-- Copies of one text found across folders (see dedup.py), each behind the asset chosen to stand
-- for them. Derived from the assets like the relations: rebuildable at any time. Only a copy
-- has a row; the asset it stands behind has none.
CREATE TABLE IF NOT EXISTS asset_duplicates (
    asset_id TEXT PRIMARY KEY,
    canonical_id TEXT NOT NULL,
    similarity REAL NOT NULL,
    method TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS asset_duplicates_canonical ON asset_duplicates (canonical_id);
-- What was learned, held to the evidence for it. A note written by a model waits for a person;
-- one written by a person at the command line stands as theirs. A note that a later finding or
-- a person overturns is superseded, not deleted, and takes no part from then on. Whether the
-- evidence is still in the library is checked when a note is read, never stored.
CREATE TABLE IF NOT EXISTS design_notes (
    note_id TEXT PRIMARY KEY,
    scope_template TEXT NOT NULL DEFAULT '',
    scope_band TEXT NOT NULL DEFAULT '',
    claim TEXT NOT NULL,
    status TEXT NOT NULL,
    origin TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    valid_at TEXT NOT NULL,
    invalid_at TEXT,
    valid_from TEXT,
    valid_until TEXT,
    superseded_by TEXT,
    validated_count INTEGER NOT NULL DEFAULT 0,
    refuted_count INTEGER NOT NULL DEFAULT 0,
    event_time TEXT NOT NULL DEFAULT '',
    fidelity_tier TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS design_note_evidence (
    note_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    asset_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    PRIMARY KEY (note_id, ordinal)
);
CREATE INDEX IF NOT EXISTS design_note_evidence_asset ON design_note_evidence (asset_id);
CREATE INDEX IF NOT EXISTS design_notes_status_tpl ON design_notes (status, scope_template);
-- Indexed numeric/categorical projection of RF design assets for fast structured queries,
-- priors, Pareto, finder and worked-case assembly without scanning JSON payloads.
CREATE TABLE IF NOT EXISTS design_facets (
    asset_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    template TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    band TEXT NOT NULL DEFAULT '',
    substrate TEXT NOT NULL DEFAULT '',
    er REAL,
    h_mm REAL,
    f_min_ghz REAL,
    f_max_ghz REAL,
    bw_pct REAL,
    s11_max_db REAL,
    s11_min_db REAL,
    s21_min_db REAL,
    s21_max_db REAL,
    s21_ripple_db REAL,
    feasible INTEGER,
    cost REAL,
    solver TEXT NOT NULL DEFAULT '',
    fidelity_tier TEXT NOT NULL DEFAULT '',
    real_solver INTEGER,
    status TEXT NOT NULL DEFAULT '',
    contract_verified INTEGER,
    n_ports INTEGER,
    params_json TEXT NOT NULL DEFAULT '{}',
    dimensionless_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS design_facets_tpl_band ON design_facets (template, band, feasible);
CREATE INDEX IF NOT EXISTS design_facets_kind_freq ON design_facets (kind, f_min_ghz, f_max_ghz);
CREATE INDEX IF NOT EXISTS design_facets_run ON design_facets (run_id);
CREATE INDEX IF NOT EXISTS design_facets_substrate ON design_facets (substrate, feasible);
-- Compact resampled S-parameter waveform signatures for mask & curve similarity search.
CREATE TABLE IF NOT EXISTS waveform_signatures (
    asset_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    n_ports INTEGER NOT NULL,
    f_min_ghz REAL NOT NULL,
    f_max_ghz REAL NOT NULL,
    n_points INTEGER NOT NULL,
    n_bins INTEGER NOT NULL,
    s11_db BLOB,
    s21_db BLOB,
    s11_phase_rad BLOB,
    meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS waveform_sig_freq ON waveform_signatures (n_ports, f_min_ghz, f_max_ghz);
-- Durable record of validation/refutation receipts linking priors/notes to outcome assets.
CREATE TABLE IF NOT EXISTS outcome_receipts (
    receipt_id TEXT PRIMARY KEY,
    source_asset_id TEXT NOT NULL,
    target_asset_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outcome_receipts_src ON outcome_receipts (source_asset_id);
CREATE INDEX IF NOT EXISTS outcome_receipts_dst ON outcome_receipts (target_asset_id);
-- Derived RF waveform features extracted from S-parameter sweeps.
CREATE TABLE IF NOT EXISTS waveform_features (
    asset_id TEXT PRIMARY KEY,
    f_res_ghz REAL,
    s11_min_db REAL,
    fbw_10db_pct REAL,
    q_loaded REAL,
    s21_min_db REAL,
    s21_ripple_db REAL,
    gd_mean_ns REAL,
    gd_ripple_ns REAL,
    amp_imbalance_db REAL,
    phase_diff_deg REAL,
    phase_imbalance_deg REAL,
    isolation_min_db REAL,
    tdr_peaks_json TEXT NOT NULL DEFAULT '[]',
    tdr_res_ps REAL,
    features_json TEXT NOT NULL DEFAULT '{}',
    n_ports INTEGER,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wf_feat_ports_fres ON waveform_features (n_ports, f_res_ghz, s11_min_db);
-- Co-occurrence hyperedges summarizing template/substrate/band/solver/tier outcomes.
CREATE TABLE IF NOT EXISTS hyperedges (
    edge_id TEXT PRIMARY KEY,
    template TEXT NOT NULL DEFAULT '',
    substrate TEXT NOT NULL DEFAULT '',
    band_bucket TEXT NOT NULL DEFAULT '',
    solver TEXT NOT NULL DEFAULT '',
    fidelity_tier TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    failure_cluster TEXT NOT NULL DEFAULT '',
    rules_json TEXT NOT NULL DEFAULT '[]',
    notes_json TEXT NOT NULL DEFAULT '[]',
    asset_ids_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hyperedges_tpl_sub ON hyperedges (template, substrate);
CREATE INDEX IF NOT EXISTS idx_hyperedges_tpl_band ON hyperedges (template, band_bucket);
CREATE INDEX IF NOT EXISTS idx_hyperedges_tpl_tier ON hyperedges (template, fidelity_tier);
-- Persistent cache for model/reranker/embedding inference outputs.
CREATE TABLE IF NOT EXISTS inference_cache (
    cache_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    model_id TEXT NOT NULL,
    value_blob BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inference_cache_kind_model ON inference_cache (kind, model_id);
-- Sparse lexical weights per asset and encoder (e.g., BGE-M3 multi-head).
CREATE TABLE IF NOT EXISTS asset_sparse_vectors (
    asset_id TEXT NOT NULL,
    encoder TEXT NOT NULL,
    weights_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (asset_id, encoder)
);
-- Multi-patch visual embeddings per document page (e.g., ColPali/ColQwen style).
CREATE TABLE IF NOT EXISTS visual_page_index (
    page_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    encoder TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    n_patches INTEGER NOT NULL DEFAULT 0,
    patch_dim INTEGER NOT NULL DEFAULT 0,
    patches_blob BLOB NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_visual_page_file ON visual_page_index (file_id, page_no);
-- Hierarchical tree summary nodes over ingested files (deterministic or RAPTOR-style).
CREATE TABLE IF NOT EXISTS tree_summaries (
    node_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    parent_node_id TEXT NOT NULL DEFAULT '',
    level INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    child_asset_ids_json TEXT NOT NULL DEFAULT '[]',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    model TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tree_summaries_file ON tree_summaries (file_id, level);
-- Isolated projection tables for imported .dkbpack / .rfkb-pack v3 sections.
-- Never write synthetic rows into files, design_facets, waveform_features, or hyperedges.
CREATE TABLE IF NOT EXISTS pack_priors (
    content_sha256 TEXT PRIMARY KEY,
    pack_sha256 TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT '',
    sample_count INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pack_priors_tpl ON pack_priors (template);
CREATE TABLE IF NOT EXISTS pack_waveform_features (
    content_sha256 TEXT PRIMARY KEY,
    pack_sha256 TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT '',
    f_res_ghz REAL,
    s11_min_db REAL,
    fbw_10db_pct REAL,
    q_loaded REAL,
    n_ports INTEGER,
    payload_json TEXT NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pack_wf_feat_tpl ON pack_waveform_features (template);
CREATE TABLE IF NOT EXISTS pack_hypergraph (
    content_sha256 TEXT PRIMARY KEY,
    pack_sha256 TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT '',
    substrate TEXT NOT NULL DEFAULT '',
    band_bucket TEXT NOT NULL DEFAULT '',
    solver TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    failure_cluster TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pack_hypergraph_tpl ON pack_hypergraph (template);
-- Schema v13: materialized 9-D EM manifold index for fast bucket-pruned search.
CREATE TABLE IF NOT EXISTS em_manifold_index (
    asset_id TEXT PRIMARY KEY,
    template_norm TEXT NOT NULL DEFAULT '',
    template_raw TEXT NOT NULL DEFAULT '',
    n_ports INTEGER,
    fidelity_tier TEXT NOT NULL DEFAULT '',
    bucket_key TEXT NOT NULL DEFAULT '',
    theta_elec_rad REAL,
    fbw_10db_pct REAL,
    q_loaded REAL,
    h_over_lambda_g REAL,
    er REAL,
    gd_ripple_norm REAL,
    s11_min_db REAL,
    s21_pass_db REAL,
    band TEXT NOT NULL DEFAULT '',
    substrate TEXT NOT NULL DEFAULT '',
    solver TEXT NOT NULL DEFAULT '',
    feature_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_em_manifold_idx_lookup
    ON em_manifold_index (template_norm, n_ports, bucket_key);
CREATE INDEX IF NOT EXISTS idx_em_manifold_idx_bucket
    ON em_manifold_index (bucket_key, n_ports);
-- Schema v13: persistent federation / .rfkb-pack v3 incremental sync watermarks.
CREATE TABLE IF NOT EXISTS pack_sync_cursors (
    peer_id TEXT PRIMARY KEY,
    last_exported_cursor TEXT NOT NULL DEFAULT '',
    last_imported_cursor TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT NOT NULL DEFAULT '',
    policy TEXT NOT NULL DEFAULT 'skip_existing',
    stats_json TEXT NOT NULL DEFAULT '{}'
);
-- Schema v14: materialized Causal Remediation Graph edges (eliminates LIMIT 20000 truncation).
CREATE TABLE IF NOT EXISTS causal_remediation_edges (
    edge_id TEXT PRIMARY KEY,
    symptom_code TEXT NOT NULL,
    template_family TEXT NOT NULL DEFAULT '',
    action_key TEXT NOT NULL,
    delta_params_json TEXT NOT NULL DEFAULT '{}',
    n_validated INTEGER NOT NULL DEFAULT 0,
    n_refuted INTEGER NOT NULL DEFAULT 0,
    n_total INTEGER NOT NULL DEFAULT 0,
    wilson_lcb REAL NOT NULL DEFAULT 0.0,
    median_margin_gain_db REAL,
    source_asset_ids_json TEXT NOT NULL DEFAULT '[]',
    receipt_ids_json TEXT NOT NULL DEFAULT '[]',
    edge_sources_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_causal_rem_edges_lookup
    ON causal_remediation_edges (symptom_code, template_family, wilson_lcb DESC);
CREATE INDEX IF NOT EXISTS idx_causal_rem_edges_tpl
    ON causal_remediation_edges (template_family, wilson_lcb DESC);
-- Schema v14: 4 standardized public/synthetic engineering asset tables (zero private/NDA data).
CREATE TABLE IF NOT EXISTS substrates_dispersion (
    substrate_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    vendor TEXT NOT NULL DEFAULT '',
    er_nominal REAL,
    tan_delta_nominal REAL,
    ref_freq_ghz REAL,
    dispersion_model TEXT NOT NULL DEFAULT 'constant',
    roughness_rq_um REAL,
    thickness_min_mm REAL,
    thickness_max_mm REAL,
    notes TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '',
    license_or_origin TEXT NOT NULL DEFAULT '',
    is_synthetic INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_substrates_disp_model
    ON substrates_dispersion (dispersion_model, er_nominal);
CREATE TABLE IF NOT EXISTS stackups (
    stackup_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    layer_count INTEGER NOT NULL DEFAULT 0,
    total_thickness_mm REAL,
    layers_json TEXT NOT NULL DEFAULT '[]',
    freq_min_ghz REAL,
    freq_max_ghz REAL,
    notes TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '',
    license_or_origin TEXT NOT NULL DEFAULT '',
    is_synthetic INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stackups_layers
    ON stackups (layer_count, freq_max_ghz);
CREATE TABLE IF NOT EXISTS vendor_components (
    component_id TEXT PRIMARY KEY,
    part_number TEXT NOT NULL,
    vendor TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    package TEXT NOT NULL DEFAULT '',
    nominal_value REAL,
    nominal_unit TEXT NOT NULL DEFAULT '',
    srf_ghz REAL,
    parasitics_json TEXT NOT NULL DEFAULT '{}',
    sparam_summary_json TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '',
    license_or_origin TEXT NOT NULL DEFAULT '',
    is_synthetic INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vendor_components_cat
    ON vendor_components (category, vendor);
CREATE TABLE IF NOT EXISTS pdk_tech_nodes (
    node_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    foundry TEXT NOT NULL DEFAULT '',
    process_family TEXT NOT NULL DEFAULT '',
    top_metal_thickness_um REAL,
    top_metal_sigma_s_m REAL,
    min_line_width_um REAL,
    min_spacing_um REAL,
    beol_stack_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '',
    license_or_origin TEXT NOT NULL DEFAULT '',
    is_synthetic INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pdk_tech_nodes_foundry
    ON pdk_tech_nodes (foundry, process_family);
-- Schema v15: agent episode traces and 5-signal deterministic step-level PRM scores.
CREATE TABLE IF NOT EXISTS agent_episodes (
    episode_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    task_kind TEXT NOT NULL DEFAULT '',
    domain TEXT NOT NULL DEFAULT 'general',
    template TEXT NOT NULL DEFAULT '',
    band TEXT NOT NULL DEFAULT '',
    outcome_status TEXT NOT NULL DEFAULT 'open',
    total_steps INTEGER NOT NULL DEFAULT 0,
    mean_prm_score REAL,
    final_margin_db REAL,
    nda_clean INTEGER NOT NULL DEFAULT 1,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_episodes_domain_nda
    ON agent_episodes (domain, nda_clean, mean_prm_score DESC);
CREATE INDEX IF NOT EXISTS idx_agent_episodes_tpl
    ON agent_episodes (template, domain);
CREATE TABLE IF NOT EXISTS episode_steps (
    step_id TEXT PRIMARY KEY,
    episode_id TEXT NOT NULL REFERENCES agent_episodes(episode_id),
    step_index INTEGER NOT NULL,
    action_kind TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    input_json TEXT NOT NULL DEFAULT '{}',
    output_json TEXT NOT NULL DEFAULT '{}',
    evidence_asset_id TEXT NOT NULL DEFAULT '',
    signal_physics REAL NOT NULL DEFAULT 0.0,
    signal_margin_delta REAL NOT NULL DEFAULT 0.0,
    signal_schema REAL NOT NULL DEFAULT 0.0,
    signal_provenance REAL NOT NULL DEFAULT 0.0,
    signal_safety REAL NOT NULL DEFAULT 1.0,
    step_prm_score REAL NOT NULL DEFAULT 0.0,
    prm_details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (episode_id, step_index)
);
CREATE INDEX IF NOT EXISTS idx_episode_steps_ep
    ON episode_steps (episode_id, step_index);
CREATE INDEX IF NOT EXISTS idx_episode_steps_score
    ON episode_steps (step_prm_score DESC);
"""


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def utcnow_precise() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


_REAL_SOLVERS = frozenset({
    "hfss", "openems", "ads", "comsol", "elmer", "cst", "sonnet", "palace",
    "helm", "rfauto-helm",
})


def _norm_template_family(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def extract_design_facet(kind: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    """Project an RF design asset's recorded ``fields`` into indexed facet columns.

    Strictly records values already present in ``fields`` (plus band width derived
    only when both band bounds are recorded). Never invents physics or verdicts.
    """
    if kind not in FACET_KINDS or not isinstance(fields, dict):
        return None
    entry = fields.get("entry") if kind == "verified_design" and isinstance(fields.get("entry"), dict) else None

    def _pick_field(*keys: str) -> Any:
        for key in keys:
            val = fields.get(key)
            if val is not None and val != "":
                return val
        if entry is not None:
            for key in keys:
                val = entry.get(key)
                if val is not None and val != "":
                    return val
        return None

    template = _clean_text(_pick_field("template_family", "template"))
    run_id = _clean_text(_pick_field("run_id", "source_run"))

    sub_raw = _pick_field("substrate")
    substrate = ""
    er: float | None = None
    h_mm: float | None = None
    if isinstance(sub_raw, dict):
        substrate = _clean_text(sub_raw.get("name") or sub_raw.get("material"))
        er = _finite_float(sub_raw.get("er"))
        h_mm = _finite_float(sub_raw.get("h_mm"))
    elif isinstance(sub_raw, str):
        substrate = sub_raw.strip()

    f_min_ghz: float | None = None
    f_max_ghz: float | None = None
    band_str = ""
    band_raw = _pick_field("band_ghz", "band")
    if isinstance(band_raw, (list, tuple)) and len(band_raw) >= 2:
        lo, hi = _finite_float(band_raw[0]), _finite_float(band_raw[1])
        if lo is not None and hi is not None and hi >= lo:
            f_min_ghz, f_max_ghz = lo, hi
            band_str = f"{lo:g}-{hi:g}"
    elif isinstance(band_raw, str):
        band_str = band_raw.strip()

    if f_min_ghz is None or f_max_ghz is None:
        freq_range = _pick_field("freq_range_ghz")
        if isinstance(freq_range, (list, tuple)) and len(freq_range) >= 2:
            lo, hi = _finite_float(freq_range[0]), _finite_float(freq_range[1])
            if lo is not None and hi is not None and lo >= 0.0 and hi >= lo:
                f_min_ghz, f_max_ghz = lo, hi
    if f_min_ghz is None:
        f_min_hz = _finite_float(_pick_field("f_min_hz"))
        f_max_hz = _finite_float(_pick_field("f_max_hz"))
        if f_min_hz is not None and f_max_hz is not None and f_min_hz >= 0.0 and f_max_hz >= f_min_hz:
            f_min_ghz = f_min_hz / 1e9
            f_max_ghz = f_max_hz / 1e9
    if f_min_ghz is None:
        f0 = _finite_float(_pick_field("f0_ghz"))
        if f0 is not None and f0 >= 0.0:
            f_min_ghz, f_max_ghz = f0, f0

    bw_pct: float | None = None
    if f_min_ghz is not None and f_max_ghz is not None and f_min_ghz >= 0.0 and f_max_ghz > f_min_ghz:
        center = 0.5 * (f_min_ghz + f_max_ghz)
        if center > 0:
            bw_pct = 100.0 * (f_max_ghz - f_min_ghz) / center

    metrics: dict[str, Any] = {}
    for src_dict in (fields, entry) if entry is not None else (fields,):
        for src_key in ("metrics", "outcome", "metrics_recorded"):
            val = src_dict.get(src_key)
            if isinstance(val, dict):
                for mk, mv in val.items():
                    metrics.setdefault(str(mk), mv)

    def pick_metric(*keys: str) -> float | None:
        for key in keys:
            num = _finite_float(metrics.get(key))
            if num is not None:
                return num
            num = _finite_float(fields.get(key))
            if num is not None:
                return num
            if entry is not None:
                num = _finite_float(entry.get(key))
                if num is not None:
                    return num
        # Fall back to band-suffixed metric keys like s11_db_max_in_band@2.3-2.5
        for key in keys:
            prefix = key + "@"
            for mk, mv in metrics.items():
                if mk.startswith(prefix):
                    num = _finite_float(mv)
                    if num is not None:
                        return num
        return None

    s11_max_db = pick_metric("s11_db_max_in_band", "s11_max_db", "s11_worst_db")
    s11_min_db = pick_metric("s11_db_min_in_band", "s11_min_db", "s11_notch_db")
    s21_min_db = pick_metric("s21_db_min_in_band", "s21_min_db", "s21_db_mean_in_band")
    s21_max_db = pick_metric("s21_db_max_in_band", "s21_max_db")
    s21_ripple_db = pick_metric("s21_db_ripple_in_band", "s21_ripple_db", "ripple_db")

    raw_verdict = fields.get("verdict")
    if raw_verdict is None or raw_verdict == "":
        verdict_rec = fields.get("verdict_record")
        if isinstance(verdict_rec, dict):
            raw_verdict = verdict_rec.get("verdict") or verdict_rec.get("status")
        else:
            raw_verdict = verdict_rec
    if (raw_verdict is None or raw_verdict == "") and entry is not None:
        raw_verdict = entry.get("verdict")
    verdict = _clean_text(raw_verdict)
    status = _clean_text(_pick_field("status"))
    feasible: int | None = None
    v_up = verdict.upper()
    if v_up in ("PASS", "FEASIBLE", "OK"):
        feasible = 1
    elif v_up in ("FAIL", "INFEASIBLE", "REJECT", "REJECTED"):
        feasible = 0
    elif isinstance(_pick_field("feasible"), bool):
        feasible = int(_pick_field("feasible"))

    cost = _finite_float(_pick_field("cost"))
    solver = _clean_text(_pick_field("solver"))
    fidelity_tier = _clean_text(_pick_field("fidelity_tier", "channel"))
    real_solver_raw = _pick_field("real_solver")
    if isinstance(real_solver_raw, bool):
        real_solver: int | None = int(real_solver_raw)
    else:
        tier_low = fidelity_tier.lower()
        if tier_low in _REAL_SOLVERS:
            real_solver = 1
        elif tier_low == "fake":
            real_solver = 0
        else:
            real_solver = None

    contract_verified: int | None = None
    audit = fields.get("contract_audit")
    if isinstance(audit, dict) and isinstance(audit.get("physics_verified"), bool):
        contract_verified = int(audit["physics_verified"])
    elif isinstance(fields.get("contract_verified"), bool):
        contract_verified = int(fields["contract_verified"])
    elif entry is not None and isinstance(entry.get("contract_verified"), bool):
        contract_verified = int(entry["contract_verified"])

    n_ports_raw = _pick_field("n_ports")
    n_ports = int(n_ports_raw) if isinstance(n_ports_raw, int) and not isinstance(n_ports_raw, bool) else None

    params_raw = _pick_field("params", "design_params", "nominal_params")
    params_clean: dict[str, Any] = {}
    if isinstance(params_raw, dict):
        for pk, pv in params_raw.items():
            if isinstance(pv, (int, float, str, bool)) or pv is None:
                if isinstance(pv, float) and not math.isfinite(pv):
                    continue
                params_clean[str(pk)] = pv
    imp_raw = _pick_field("impedance_constraints")
    if isinstance(imp_raw, list):
        for item in imp_raw:
            if not isinstance(item, dict):
                continue
            z0 = _finite_float(item.get("z0_ohm"))
            if z0 is not None and "z0_ohm" not in params_clean:
                params_clean["z0_ohm"] = z0
            zdiff = _finite_float(item.get("zdiff_ohm"))
            if zdiff is not None and "zdiff_ohm" not in params_clean:
                params_clean["zdiff_ohm"] = zdiff
            w_mm = _finite_float(item.get("width_mm"))
            if w_mm is not None and "impedance_width_mm" not in params_clean:
                params_clean["impedance_width_mm"] = w_mm

    return {
        "kind": kind,
        "template": template,
        "run_id": run_id,
        "band": band_str,
        "substrate": substrate,
        "er": er,
        "h_mm": h_mm,
        "f_min_ghz": f_min_ghz,
        "f_max_ghz": f_max_ghz,
        "bw_pct": bw_pct,
        "s11_max_db": s11_max_db,
        "s11_min_db": s11_min_db,
        "s21_min_db": s21_min_db,
        "s21_max_db": s21_max_db,
        "s21_ripple_db": s21_ripple_db,
        "feasible": feasible,
        "cost": cost,
        "solver": solver,
        "fidelity_tier": fidelity_tier,
        "real_solver": real_solver,
        "status": status or verdict,
        "contract_verified": contract_verified,
        "n_ports": n_ports,
        "params_json": json.dumps(params_clean, ensure_ascii=False, sort_keys=True),
    }


def file_id_for(root_id: str, rel_path: str) -> str:
    return short_id("file", root_id, rel_path)


def embed_text(title: str, text: str) -> str:
    """Combine asset title and body for embedding without duplicating a leading title."""
    clean_title = (title or "").strip()
    body = text or ""
    if not clean_title:
        return body
    if body.lstrip().startswith(clean_title):
        return body
    return f"{clean_title}\n{body}" if body else clean_title


def asset_id_for(
    draft: AssetDraft,
    connector_id: str,
    connector_version: str,
    content_sha256: str,
    ordinal: int = 0,
) -> str:
    """Content-keyed id. Two drafts with no locator are told apart by their order."""
    if draft.asset_id:
        return draft.asset_id
    return short_id(
        "asset", draft.kind, connector_id, connector_version, content_sha256,
        draft.locator or f"#{ordinal}", draft.method,
    )


class Store:
    """Thin, explicit data access. All SQL lives here."""

    def __init__(self, conn: sqlite3.Connection, *, db_path: Path | None = None, readonly: bool = False) -> None:
        conn.row_factory = sqlite3.Row
        self.conn = conn
        self.db_path = db_path
        self.readonly = bool(readonly)
        self._vec_cache: dict[str, tuple[list[str], Any]] = {}
        # Counts the changes made to the relations through this connection, so that a walk over
        # them (graph.py) can keep its adjacency lists until the edges change.
        self._edge_generation = 0

    @property
    def edge_generation(self) -> int:
        """Changes each time relations are written or removed through this store."""
        return self._edge_generation

    @classmethod
    def open(
        cls,
        db_path: str | Path,
        *,
        threaded: bool = False,
        readonly: bool = False,
    ) -> Store:
        path = Path(db_path)
        if readonly:
            resolved = path.resolve()
            # Build a proper file URI with mode=ro so SQLite never mutates the DB or creates WAL/SHM on RO mounts.
            uri = resolved.as_uri() + "?mode=ro"
            conn = sqlite3.connect(
                uri,
                uri=True,
                isolation_level="DEFERRED",
                check_same_thread=not threaded,
                timeout=30,
            )
            conn.execute("PRAGMA busy_timeout = 5000")
            return cls(conn, db_path=resolved, readonly=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A server answers calls from worker threads, so it shares one connection
        # and serialises access itself. The timeout is long because a scan may
        # hold the write lock for a while; readers wait instead of failing.
        conn = sqlite3.connect(
            str(path), isolation_level="DEFERRED", check_same_thread=not threaded, timeout=30
        )
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -65536")
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            conn.execute("PRAGMA mmap_size = 268435456")
        except sqlite3.Error:
            pass
        store = cls(conn, db_path=path.resolve(), readonly=False)
        store._migrate()
        return store

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"library was written by a newer design-kb (schema {version}, "
                f"this build understands {SCHEMA_VERSION})"
            )
        if version == SCHEMA_VERSION:
            # Nothing to do, so nothing is written: opening an up-to-date library
            # while another process is indexing it must not contend for the lock.
            return
        # Additive column migrations MUST run before executescript creates indexes on them
        # (fixes schema v1 libraries crashing on files_claimed_by index creation).
        has_files = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'"
        ).fetchone()
        if has_files:
            present = {row[1] for row in self.conn.execute("PRAGMA table_info(files)")}
            for column, declaration in (("claimed_by", "TEXT"), ("claims_json", "TEXT")):
                if column not in present:
                    self.conn.execute(f"ALTER TABLE files ADD COLUMN {column} {declaration}")
        # Additive v10 columns MUST exist before executescript creates indexes referencing them.
        has_facets = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'design_facets'"
        ).fetchone()
        if has_facets:
            facet_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(design_facets)")}
            if "dimensionless_json" not in facet_cols:
                self.conn.execute(
                    "ALTER TABLE design_facets ADD COLUMN dimensionless_json TEXT NOT NULL DEFAULT '{}'"
                )
        has_wf_feat = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'waveform_features'"
        ).fetchone()
        if has_wf_feat:
            wf_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(waveform_features)")}
            if "n_ports" not in wf_cols:
                self.conn.execute("ALTER TABLE waveform_features ADD COLUMN n_ports INTEGER")
        try:
            self.conn.executescript(_SCHEMA)
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower():
                raise RuntimeError(
                    "this Python's SQLite lacks FTS5, which design-kb needs for search"
                ) from exc
            raise
        made = self.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'assets_fts'").fetchone()
        if made and "porter" not in made[0]:
            self._restem()
        # Defensive check for newly created databases or exotic partial schemas.
        present = {row[1] for row in self.conn.execute("PRAGMA table_info(files)")}
        for column, declaration in (("claimed_by", "TEXT"), ("claims_json", "TEXT")):
            if column not in present:
                self.conn.execute(f"ALTER TABLE files ADD COLUMN {column} {declaration}")
        if version < 3:
            # One pass over the full-text index to learn where its rows are.
            self.conn.execute("DELETE FROM fts_rows")
            self.conn.execute(
                "INSERT OR IGNORE INTO fts_rows (asset_id, rowid) "
                "SELECT asset_id, rowid FROM assets_fts WHERE asset_id IS NOT NULL"
            )
        # Additive columns on design_notes for temporal validity & outcome counters (schema v9).
        has_notes = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'design_notes'"
        ).fetchone()
        if has_notes:
            note_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(design_notes)")}
            for column, declaration in (
                ("valid_from", "TEXT"),
                ("valid_until", "TEXT"),
                ("superseded_by", "TEXT"),
                ("validated_count", "INTEGER NOT NULL DEFAULT 0"),
                ("refuted_count", "INTEGER NOT NULL DEFAULT 0"),
                ("event_time", "TEXT NOT NULL DEFAULT ''"),
                ("fidelity_tier", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in note_cols:
                    self.conn.execute(f"ALTER TABLE design_notes ADD COLUMN {column} {declaration}")
        # Backfill design_facets when upgrading from pre-v8 or when facets are empty while assets exist.
        need_facets = version < 8
        if not need_facets:
            facet_count = self.conn.execute("SELECT COUNT(*) FROM design_facets").fetchone()[0]
            if facet_count == 0:
                marks_q = ",".join("?" * len(FACET_KINDS))
                has_facet_assets = self.conn.execute(
                    f"SELECT 1 FROM assets WHERE kind IN ({marks_q}) LIMIT 1",
                    tuple(sorted(FACET_KINDS)),
                ).fetchone()
                need_facets = has_facet_assets is not None
        if need_facets:
            self.rebuild_design_facets()
        # Best-effort FTS5 vocabulary virtual table (gracefully skipped if unsupported).
        try:
            self.conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts_vocab USING fts5vocab(assets_fts, row)"
            )
        except sqlite3.OperationalError:
            pass
        # Backfill waveform_features.n_ports from waveform_signatures where available (v10).
        if version < 10:
            self.conn.execute(
                "UPDATE waveform_features "
                "SET n_ports = ("
                "    SELECT ws.n_ports FROM waveform_signatures ws "
                "    WHERE ws.asset_id = waveform_features.asset_id"
                ") "
                "WHERE n_ports IS NULL"
            )
        if version < 13:
            try:
                from .em_manifold import rebuild_em_manifold_index

                rebuild_em_manifold_index(self)
            except Exception:
                pass
        if version < 14:
            try:
                from .causal_graph import rebuild_causal_remediation_edges

                rebuild_causal_remediation_edges(self)
            except Exception:
                pass
        if version < 15:
            # agent_episodes and episode_steps are created idempotently by _SCHEMA.
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_episodes_domain_nda ON agent_episodes (domain, nda_clean, mean_prm_score DESC)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_episode_steps_ep ON episode_steps (episode_id, step_index)")
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.conn.commit()

    def _restem(self) -> None:
        """Make the full-text index again with the stemming tokenizer, from the assets table.

        All of it in one transaction: interrupted, nothing has changed and the
        next start makes it again.
        """
        self.conn.execute("BEGIN")
        try:
            self.conn.execute("DROP TABLE assets_fts")
            self.conn.execute(_FTS)
            self.conn.execute("DELETE FROM fts_rows")
            rows = self.conn.execute("SELECT asset_id, title, text, tags_json FROM assets").fetchall()
            for row in rows:
                self.fts_add(
                    row["asset_id"], token_string(row["title"] or ""), token_string(row["text"] or ""),
                    token_string(" ".join(json.loads(row["tags_json"] or "[]"))),
                )
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        if not self.readonly:
            try:
                self.conn.commit()
            except sqlite3.Error:
                pass
        self.conn.close()

    # ------------------------------------------------------------------ roots
    def upsert_root(self, root_id: str, name: str, path: str, nda: bool, options: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO roots (id, name, path, nda, options_json, added_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name, path = excluded.path, nda = excluded.nda,
                options_json = excluded.options_json
            """,
            (root_id, name, path, int(nda), json.dumps(options, ensure_ascii=False), utcnow()),
        )

    def get_root(self, name_or_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM roots WHERE name = ? OR id = ?", (name_or_id, name_or_id)
        ).fetchone()

    def list_roots(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM roots ORDER BY name").fetchall()

    def delete_root(self, name: str) -> int:
        row = self.get_root(name)
        if row is None:
            return 0
        file_ids = [
            r[0] for r in self.conn.execute(
                "SELECT file_id FROM files WHERE root_id = ?", (row["id"],)
            )
        ]
        for file_id in file_ids:
            self._detach(file_id)
        self.conn.execute("DELETE FROM files WHERE root_id = ?", (row["id"],))
        self.conn.execute("DELETE FROM roots WHERE id = ?", (row["id"],))
        return len(file_ids)

    # ------------------------------------------------------------------ files
    def get_file(self, root_id: str, rel_path: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM files WHERE root_id = ? AND rel_path = ?", (root_id, rel_path)
        ).fetchone()

    def get_file_by_id(self, file_id: str | None) -> sqlite3.Row | None:
        if not file_id:
            return None
        return self.conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()

    def claimed_rows(self, owner_file_id: str) -> list[sqlite3.Row]:
        """The files a trigger file claimed, with the size and time they had then."""
        return self.conn.execute(
            "SELECT rel_path, size, mtime_ns FROM files "
            "WHERE claimed_by = ? AND status = 'claimed'",
            (owner_file_id,),
        ).fetchall()

    def missing_files(self, root_id: str) -> list[sqlite3.Row]:
        """Records of files that were indexed once and are gone from disk now."""
        return self.conn.execute(
            "SELECT file_id, rel_path, container FROM files WHERE root_id = ? AND status = ?",
            (root_id, STATUS_MISSING),
        ).fetchall()

    def forget_file(self, file_id: str) -> None:
        self._detach(file_id)
        self.conn.execute("DELETE FROM files WHERE file_id = ?", (file_id,))

    def upsert_file(self, rec: FileRecord) -> str:
        file_id = file_id_for(rec.root_id, rec.rel_path)
        self.conn.execute(
            """
            INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns,
                               content_sha256, container, depth, status, scanned_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            ON CONFLICT(root_id, rel_path) DO UPDATE SET
                size = excluded.size, mtime_ns = excluded.mtime_ns,
                content_sha256 = excluded.content_sha256, container = excluded.container,
                depth = excluded.depth, status = 'pending', error = NULL,
                claimed_by = NULL, claims_json = NULL,
                scanned_at = excluded.scanned_at
            """,
            (file_id, rec.root_id, rec.rel_path, rec.name, rec.ext, rec.size,
             rec.mtime_ns, rec.content_sha256, rec.container, rec.depth, utcnow()),
        )
        return file_id

    def record_claimed(
        self,
        root_id: str,
        rel_path: str,
        name: str,
        ext: str,
        size: int,
        mtime_ns: int,
        container: str | None,
        depth: int,
        owner_file_id: str,
        connector_id: str | None,
        connector_version: str | None,
        level: int,
    ) -> str:
        """A file owned by another file's connector: listed, never read on its own."""
        file_id = file_id_for(root_id, rel_path)
        self.conn.execute(
            """
            INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns,
                               container, depth, connector_id, connector_version, level,
                               status, scanned_at, claimed_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?)
            ON CONFLICT(root_id, rel_path) DO UPDATE SET
                size = excluded.size, mtime_ns = excluded.mtime_ns,
                container = excluded.container, depth = excluded.depth,
                connector_id = excluded.connector_id,
                connector_version = excluded.connector_version, level = excluded.level,
                status = 'claimed', n_assets = 0, error = NULL, content_sha256 = NULL,
                scanned_at = excluded.scanned_at, claimed_by = excluded.claimed_by
            """,
            (file_id, root_id, rel_path, name, ext, size, mtime_ns, container, depth,
             connector_id, connector_version, int(level), utcnow(), owner_file_id),
        )
        return file_id

    def touch_file(self, file_id: str, size: int, mtime_ns: int) -> None:
        self.conn.execute(
            "UPDATE files SET size = ?, mtime_ns = ?, scanned_at = ? WHERE file_id = ?",
            (size, mtime_ns, utcnow(), file_id),
        )

    def contained_file_ids(self, root_id: str, rel_path: str) -> list[str]:
        """Ids of every file that was unpacked from ``rel_path`` at any depth."""
        return [row["file_id"] for row in self.contained(root_id, rel_path)]

    def contained(self, root_id: str, rel_path: str) -> list[sqlite3.Row]:
        """Every file unpacked from ``rel_path`` at any depth, at any nesting."""
        pattern = (
            rel_path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "#%"
        )
        return self.conn.execute(
            "SELECT * FROM files WHERE root_id = ? AND rel_path LIKE ? ESCAPE '\\'",
            (root_id, pattern),
        ).fetchall()

    def finish_file(
        self,
        file_id: str,
        *,
        status: str,
        connector_id: str | None,
        connector_version: str | None,
        level: int,
        n_assets: int = 0,
        error: str | None = None,
        claims: dict | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE files SET status = ?, connector_id = ?, connector_version = ?,
                             level = ?, n_assets = ?, error = ?,
                             extracted_at = COALESCE(?, extracted_at), claims_json = ?
            WHERE file_id = ?
            """,
            (status, connector_id, connector_version, int(level), n_assets,
             error[:2000] if error else None,
             utcnow() if status == STATUS_OK else None,
             json.dumps(claims, ensure_ascii=False) if claims else None, file_id),
        )

    def mark_missing(self, root_id: str, seen_file_ids: Iterable[str]) -> int:
        """Flag files that vanished from disk and drop the assets they owned."""
        self.conn.execute("DROP TABLE IF EXISTS temp.seen")
        self.conn.execute("CREATE TEMP TABLE seen (file_id TEXT PRIMARY KEY)")
        self.conn.executemany(
            "INSERT OR IGNORE INTO seen (file_id) VALUES (?)",
            ((file_id,) for file_id in seen_file_ids),
        )
        gone = [
            r[0] for r in self.conn.execute(
                "SELECT file_id FROM files WHERE root_id = ? AND status != ? "
                "AND file_id NOT IN (SELECT file_id FROM seen)",
                (root_id, STATUS_MISSING),
            )
        ]
        for file_id in gone:
            self._detach(file_id)
            self.conn.execute(
                "UPDATE files SET status = ?, n_assets = 0, error = NULL WHERE file_id = ?",
                (STATUS_MISSING, file_id),
            )
        self.conn.execute("DROP TABLE IF EXISTS temp.seen")
        return len(gone)

    # ---------------------------------------------------------------- assets
    def _detach(self, file_id: str) -> list[str]:
        """Remove one file's links and delete assets nobody else references."""
        old = [
            r[0] for r in self.conn.execute(
                "SELECT asset_id FROM file_assets WHERE file_id = ?", (file_id,)
            )
        ]
        self.conn.execute("DELETE FROM file_assets WHERE file_id = ?", (file_id,))
        for ftbl in ("visual_page_index", "tree_summaries"):
            self.conn.execute(f"DELETE FROM {ftbl} WHERE file_id = ?", (file_id,))
        if not old:
            return []
        still_used: set[str] = set()
        for chunk in _chunks(old):
            marks = ",".join("?" * len(chunk))
            still_used.update(
                r[0] for r in self.conn.execute(
                    f"SELECT DISTINCT asset_id FROM file_assets WHERE asset_id IN ({marks})",
                    chunk,
                )
            )
        orphaned = [asset_id for asset_id in old if asset_id not in still_used]
        self._delete_assets(orphaned)
        return orphaned

    # -------------------------------------------------------------------- index
    def fts_add(self, asset_id: str, title: str, body: str, tags: str) -> None:
        """Index one asset. Its row id in the index is remembered, so that it can be cut out again."""
        self.fts_remove(asset_id)
        cursor = self.conn.execute(
            "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?, ?, ?, ?)",
            (asset_id, title, body, tags),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO fts_rows (asset_id, rowid) VALUES (?, ?)", (asset_id, cursor.lastrowid)
        )

    def fts_remove(self, asset_id: str) -> None:
        """Take one asset out of the full-text index. An asset never indexed is left alone."""
        row = self.conn.execute("SELECT rowid FROM fts_rows WHERE asset_id = ?", (asset_id,)).fetchone()
        if row is None:
            return
        self.conn.execute("DELETE FROM assets_fts WHERE rowid = ?", (row[0],))
        self.conn.execute("DELETE FROM fts_rows WHERE asset_id = ?", (asset_id,))

    def _delete_assets(self, asset_ids: Iterable[str]) -> None:
        ids = list(dict.fromkeys(str(aid) for aid in asset_ids))
        if not ids:
            return
        for asset_id in ids:
            self.fts_remove(asset_id)
        for chunk in _chunks(ids):
            marks = ",".join("?" * len(chunk))
            self.conn.execute(f"DELETE FROM assets WHERE asset_id IN ({marks})", chunk)
            # Reviews are kept: they are the record of what was asked and what came back.
            # So are design notes: whether their evidence is still there is checked when they are read.
            for table in (
                "asset_vectors",
                "asset_sparse_vectors",
                "promotions",
                "design_facets",
                "waveform_signatures",
                "waveform_features",
                "em_manifold_index",
            ):
                self.conn.execute(f"DELETE FROM {table} WHERE asset_id IN ({marks})", chunk)
            # Relations are derived from the assets, so they go with the asset, both ways. So does
            # what stood behind the asset or pointed to it: the copies are found again, not guessed.
            self.conn.execute(
                f"DELETE FROM asset_edges WHERE src_id IN ({marks}) OR dst_id IN ({marks})",
                (*chunk, *chunk),
            )
            self.conn.execute(
                f"DELETE FROM asset_duplicates WHERE asset_id IN ({marks}) OR canonical_id IN ({marks})",
                (*chunk, *chunk),
            )
        self._vec_cache.clear()
        self._edge_generation += 1

    def replace_assets(
        self,
        file_id: str,
        drafts: Iterable[AssetDraft],
        *,
        content_sha256: str,
        connector_id: str,
        connector_version: str,
        prev_content_sha256: str | None = None,
    ) -> list[str]:
        """Swap in a fresh set of assets for a file. Returns the asset ids."""
        now = utcnow()
        written: list[str] = []
        by_locator: dict[str, str] = {}
        drafts = list(drafts)
        ids = [
            asset_id_for(draft, connector_id, connector_version, content_sha256, ordinal)
            for ordinal, draft in enumerate(drafts)
        ]
        new_id_set = set(ids)
        # Snapshot existing file's promoted or note-cited assets before detaching so a connector
        # upgrade (which changes asset_id even for unchanged file content) preserves human marks
        # and design note evidence links.
        if prev_content_sha256 is not None:
            prior_sha = prev_content_sha256
        else:
            prev_file = self.conn.execute(
                "SELECT content_sha256 FROM files WHERE file_id = ?", (file_id,)
            ).fetchone()
            prior_sha = prev_file[0] if prev_file else None
        same_content = bool(prior_sha and prior_sha == content_sha256)
        old_rows = self.conn.execute(
            "SELECT a.asset_id, a.kind, a.locator, a.title FROM file_assets fa "
            "JOIN assets a ON a.asset_id = fa.asset_id WHERE fa.file_id = ?",
            (file_id,),
        ).fetchall()
        old_ids = [r["asset_id"] for r in old_rows]
        old_promo_map: dict[str, tuple[str, str]] = {}
        for chunk in _chunks(old_ids):
            marks_q = ",".join("?" * len(chunk))
            for row in self.conn.execute(
                f"SELECT asset_id, note, at FROM promotions WHERE asset_id IN ({marks_q})", chunk
            ):
                old_promo_map[row[0]] = (row[1], row[2])
        note_cited_ids: set[str] = set()
        for chunk in _chunks(old_ids):
            marks_q = ",".join("?" * len(chunk))
            note_cited_ids.update(
                r[0] for r in self.conn.execute(
                    f"SELECT DISTINCT asset_id FROM design_note_evidence WHERE asset_id IN ({marks_q})",
                    chunk,
                )
            )
        # A mark a person put on a design belongs to the design, not to one scan of it: when the
        # same asset comes back with the next scan, its promotion comes back with it.
        marks: list[tuple[str, str, str]] = []
        for chunk in _chunks(ids):
            marks_q = ",".join("?" * len(chunk))
            marks.extend(
                tuple(row) for row in self.conn.execute(
                    f"SELECT asset_id, note, at FROM promotions WHERE asset_id IN ({marks_q})",
                    chunk,
                )
            )
        self._detach(file_id)
        # Only reassign promotions / note evidence when an old asset was actually deleted
        # (not still referenced by another file sharing identical content).
        still_referenced: set[str] = set()
        for chunk in _chunks(old_ids):
            marks_q = ",".join("?" * len(chunk))
            still_referenced.update(
                r[0] for r in self.conn.execute(
                    f"SELECT DISTINCT asset_id FROM file_assets WHERE asset_id IN ({marks_q})",
                    chunk,
                )
            )
        if marks:
            self.conn.executemany(
                "INSERT OR IGNORE INTO promotions (asset_id, note, at) VALUES (?, ?, ?)", marks
            )
        # Build lookup for migrating promotions / note evidence across asset_id changes.
        by_kl_title: dict[tuple[str, str, str], str] = {}
        by_kl: dict[tuple[str, str], list[str]] = {}
        for draft, asset_id in zip(drafts, ids, strict=True):
            by_locator.setdefault(draft.locator, asset_id)
            by_kl_title.setdefault((draft.kind, draft.locator, draft.title), asset_id)
            by_kl.setdefault((draft.kind, draft.locator), []).append(asset_id)
        migrated_promos: list[tuple[str, str, str]] = []
        for old_row in old_rows:
            old_aid = old_row["asset_id"]
            if old_aid in new_id_set or old_aid in still_referenced:
                continue
            if old_aid not in old_promo_map and old_aid not in note_cited_ids:
                continue
            key_kl = (old_row["kind"], old_row["locator"])
            key_klt = (old_row["kind"], old_row["locator"], old_row["title"])
            target_id: str | None = None
            if same_content:
                cands = by_kl.get(key_kl, [])
                if old_row["locator"] and len(cands) == 1:
                    target_id = cands[0]
                else:
                    target_id = by_kl_title.get(key_klt)
            elif old_row["locator"]:
                target_id = by_kl_title.get(key_klt)
            if target_id is None:
                continue
            if old_aid in old_promo_map:
                note_txt, at_txt = old_promo_map[old_aid]
                migrated_promos.append((target_id, note_txt, at_txt))
            if old_aid in note_cited_ids:
                self.conn.execute(
                    "UPDATE design_note_evidence SET asset_id = ? WHERE asset_id = ?",
                    (target_id, old_aid),
                )
        for ordinal, (draft, asset_id) in enumerate(zip(drafts, ids, strict=True)):
            parent_id = by_locator.get(draft.parent) if draft.parent else None
            self._write_asset(asset_id, draft, now)
            # Virtual tables are not guaranteed to support UPSERT: take the old row out, then add one.
            self.fts_remove(asset_id)
            self.fts_add(
                asset_id, token_string(draft.title), token_string(draft.text),
                token_string(" ".join(draft.tags)),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal, parent_asset_id) "
                "VALUES (?, ?, ?, ?)",
                (file_id, asset_id, ordinal, parent_id),
            )
            written.append(asset_id)
        if migrated_promos:
            self.conn.executemany(
                "INSERT OR IGNORE INTO promotions (asset_id, note, at) VALUES (?, ?, ?)",
                migrated_promos,
            )
        return written

    def _write_asset(self, asset_id: str, draft: AssetDraft, now: str) -> None:
        self.conn.execute(
            """
            INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json,
                                locator, level, method, evidence_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id) DO UPDATE SET
                kind = excluded.kind, title = excluded.title, text = excluded.text,
                fields_json = excluded.fields_json, tags_json = excluded.tags_json,
                locator = excluded.locator, level = excluded.level,
                method = excluded.method, evidence_json = excluded.evidence_json
            """,
            (asset_id, draft.kind, draft.title, draft.text,
             json.dumps(draft.fields, ensure_ascii=False, default=str),
             json.dumps(draft.tags, ensure_ascii=False), draft.locator,
             int(draft.level), draft.method,
             json.dumps(draft.evidence, ensure_ascii=False, default=str), now),
        )
        if draft.kind in FACET_KINDS:
            facet = extract_design_facet(draft.kind, draft.fields)
            if facet is not None:
                self._write_facet(asset_id, facet, now)

    def _write_facet(self, asset_id: str, facet: dict[str, Any], now: str) -> None:
        self.conn.execute(
            """
            INSERT INTO design_facets (
                asset_id, kind, template, run_id, band, substrate, er, h_mm,
                f_min_ghz, f_max_ghz, bw_pct, s11_max_db, s11_min_db,
                s21_min_db, s21_max_db, s21_ripple_db, feasible, cost,
                solver, fidelity_tier, real_solver, status, contract_verified,
                n_ports, params_json, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(asset_id) DO UPDATE SET
                kind = excluded.kind, template = excluded.template, run_id = excluded.run_id,
                band = excluded.band, substrate = excluded.substrate, er = excluded.er,
                h_mm = excluded.h_mm, f_min_ghz = excluded.f_min_ghz, f_max_ghz = excluded.f_max_ghz,
                bw_pct = excluded.bw_pct, s11_max_db = excluded.s11_max_db,
                s11_min_db = excluded.s11_min_db, s21_min_db = excluded.s21_min_db,
                s21_max_db = excluded.s21_max_db, s21_ripple_db = excluded.s21_ripple_db,
                feasible = excluded.feasible, cost = excluded.cost, solver = excluded.solver,
                fidelity_tier = excluded.fidelity_tier, real_solver = excluded.real_solver,
                status = excluded.status, contract_verified = excluded.contract_verified,
                n_ports = excluded.n_ports, params_json = excluded.params_json,
                updated_at = excluded.updated_at
            """,
            (
                asset_id, facet["kind"], facet["template"], facet["run_id"],
                facet["band"], facet["substrate"], facet["er"], facet["h_mm"],
                facet["f_min_ghz"], facet["f_max_ghz"], facet["bw_pct"],
                facet["s11_max_db"], facet["s11_min_db"], facet["s21_min_db"],
                facet["s21_max_db"], facet["s21_ripple_db"], facet["feasible"],
                facet["cost"], facet["solver"], facet["fidelity_tier"],
                facet["real_solver"], facet["status"], facet["contract_verified"],
                facet["n_ports"], facet["params_json"], now,
            ),
        )

    def rebuild_design_facets(self) -> int:
        """Rebuild ``design_facets`` from all facet-eligible rows in ``assets``."""
        now = utcnow()
        self.conn.execute("DELETE FROM design_facets")
        marks_q = ",".join("?" * len(FACET_KINDS))
        rows = self.conn.execute(
            f"SELECT asset_id, kind, fields_json FROM assets WHERE kind IN ({marks_q})",
            tuple(sorted(FACET_KINDS)),
        )
        batch: list[tuple[Any, ...]] = []
        written = 0
        sql = """
            INSERT OR REPLACE INTO design_facets (
                asset_id, kind, template, run_id, band, substrate, er, h_mm,
                f_min_ghz, f_max_ghz, bw_pct, s11_max_db, s11_min_db,
                s21_min_db, s21_max_db, s21_ripple_db, feasible, cost,
                solver, fidelity_tier, real_solver, status, contract_verified,
                n_ports, params_json, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
        """
        for row in rows:
            try:
                fields = json.loads(row["fields_json"] or "{}")
            except Exception:
                continue
            facet = extract_design_facet(row["kind"], fields)
            if facet is None:
                continue
            batch.append((
                row["asset_id"], facet["kind"], facet["template"], facet["run_id"],
                facet["band"], facet["substrate"], facet["er"], facet["h_mm"],
                facet["f_min_ghz"], facet["f_max_ghz"], facet["bw_pct"],
                facet["s11_max_db"], facet["s11_min_db"], facet["s21_min_db"],
                facet["s21_max_db"], facet["s21_ripple_db"], facet["feasible"],
                facet["cost"], facet["solver"], facet["fidelity_tier"],
                facet["real_solver"], facet["status"], facet["contract_verified"],
                facet["n_ports"], facet["params_json"], now,
            ))
            if len(batch) >= 500:
                self.conn.executemany(sql, batch)
                written += len(batch)
                batch.clear()
        if batch:
            self.conn.executemany(sql, batch)
            written += len(batch)
        self.propagate_run_facets()
        return written

    def propagate_run_facets(self) -> int:
        """Inherit missing template/band/substrate/real_solver for s_param and eval_point facets.

        Sources are sibling ``design_run`` facets sharing the same ``run_id``, or
        (when ``run_id`` is empty or has no matching run facet) sharing the same
        parent folder via ``file_assets`` + ``files``.
        """
        by_run: dict[str, tuple[str, str, str, float | None, float | None, int | None]] = {}
        for row in self.conn.execute(
            "SELECT run_id, template, band, substrate, er, h_mm, real_solver "
            "FROM design_facets WHERE kind = 'design_run' AND run_id != ''"
        ):
            by_run[row["run_id"]] = (
                row["template"] or "",
                row["band"] or "",
                row["substrate"] or "",
                row["er"],
                row["h_mm"],
                row["real_solver"],
            )

        by_folder: dict[tuple[str, str], tuple[str, str, str, float | None, float | None, int | None]] = {}
        for row in self.conn.execute(
            "SELECT f.root_id, f.rel_path, df.template, df.band, df.substrate, "
            "df.er, df.h_mm, df.real_solver "
            "FROM design_facets df "
            "JOIN file_assets fa ON fa.asset_id = df.asset_id "
            "JOIN files f ON f.file_id = fa.file_id "
            "WHERE df.kind = 'design_run'"
        ):
            rel = (row["rel_path"] or "").replace("\\", "/")
            folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
            by_folder.setdefault(
                (row["root_id"], folder),
                (
                    row["template"] or "",
                    row["band"] or "",
                    row["substrate"] or "",
                    row["er"],
                    row["h_mm"],
                    row["real_solver"],
                ),
            )

        if not by_run and not by_folder:
            return 0

        targets = self.conn.execute(
            "SELECT df.asset_id, df.run_id, df.template, df.band, df.substrate, "
            "df.er, df.h_mm, df.real_solver "
            "FROM design_facets df "
            "WHERE df.kind IN ('s_param', 'eval_point') "
            "AND (df.template = '' OR df.band = '' OR df.substrate = '' OR df.real_solver IS NULL)"
        ).fetchall()

        folder_map: dict[str, list[tuple[str, str]]] = {}
        missing_run = [row["asset_id"] for row in targets if not row["run_id"] or row["run_id"] not in by_run]
        if missing_run and by_folder:
            for chunk in _chunks(missing_run):
                marks_q = ",".join("?" * len(chunk))
                for frow in self.conn.execute(
                    f"SELECT fa.asset_id, f.root_id, f.rel_path "
                    f"FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                    f"WHERE fa.asset_id IN ({marks_q})",
                    chunk,
                ):
                    rel = (frow["rel_path"] or "").replace("\\", "/")
                    folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
                    folder_map.setdefault(frow["asset_id"], []).append((frow["root_id"], folder))

        updates: list[tuple[str, str, str, float | None, float | None, int | None, str]] = []
        for row in targets:
            donor = by_run.get(row["run_id"]) if row["run_id"] else None
            if donor is None:
                for key in folder_map.get(row["asset_id"], ()):
                    donor = by_folder.get(key)
                    if donor is not None:
                        break
            if donor is None:
                continue
            d_tpl, d_band, d_sub, d_er, d_h, d_real = donor
            n_tpl = row["template"] or d_tpl
            n_band = row["band"] or d_band
            n_sub = row["substrate"] or d_sub
            n_er = row["er"] if row["er"] is not None else (d_er if not row["substrate"] else None)
            n_h = row["h_mm"] if row["h_mm"] is not None else (d_h if not row["substrate"] else None)
            n_real = row["real_solver"] if row["real_solver"] is not None else d_real
            if (
                n_tpl != row["template"]
                or n_band != row["band"]
                or n_sub != row["substrate"]
                or n_er != row["er"]
                or n_h != row["h_mm"]
                or n_real != row["real_solver"]
            ):
                updates.append((n_tpl, n_band, n_sub, n_er, n_h, n_real, row["asset_id"]))
        if updates:
            self.conn.executemany(
                "UPDATE design_facets SET template = ?, band = ?, substrate = ?, "
                "er = ?, h_mm = ?, real_solver = ? WHERE asset_id = ?",
                updates,
            )
        return len(updates)

    def query_facets(
        self,
        *,
        kinds: Sequence[str] | None = None,
        template: str | None = None,
        template_match: str = "exact",
        band: str | None = None,
        substrate: str | None = None,
        f_min_ghz: float | None = None,
        f_max_ghz: float | None = None,
        feasible: bool | None = None,
        require_verified: bool = False,
        exclude_unverified: bool = False,
        real_solver_only: bool = False,
        exclude_nda: bool = True,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Indexed SQL lookup over ``design_facets``.

        ``template_match`` supports ``"exact"`` (default) and ``"family"``
        (normalized prefix matching so ``wilkinson`` matches ``wilkinson_power_divider``
        and vice versa).
        """
        if template_match not in ("exact", "family"):
            raise ValueError(f"template_match must be 'exact' or 'family', got {template_match!r}")
        clauses: list[str] = []
        params: list[Any] = []
        if kinds:
            marks_q = ",".join("?" * len(kinds))
            clauses.append(f"kind IN ({marks_q})")
            params.extend(kinds)
        if template:
            if template_match == "family":
                norm = _norm_template_family(template)
                if norm:
                    col = "LOWER(REPLACE(REPLACE(REPLACE(template, '_', ''), '-', ''), ' ', ''))"
                    clauses.append(
                        f"({col} = ? OR (LENGTH({col}) >= 3 AND LENGTH(?) >= 3 "
                        f"AND (SUBSTR({col}, 1, LENGTH(?)) = ? OR SUBSTR(?, 1, LENGTH({col})) = {col})))"
                    )
                    params.extend((norm, norm, norm, norm, norm))
                else:
                    clauses.append("template = ?")
                    params.append(template)
            else:
                clauses.append("template = ?")
                params.append(template)
        if band:
            clauses.append("band = ?")
            params.append(band)
        if substrate:
            clauses.append("substrate = ?")
            params.append(substrate)
        if f_min_ghz is not None:
            clauses.append("(f_max_ghz IS NULL OR f_max_ghz >= ?)")
            params.append(float(f_min_ghz))
        if f_max_ghz is not None:
            clauses.append("(f_min_ghz IS NULL OR f_min_ghz <= ?)")
            params.append(float(f_max_ghz))
        if feasible is not None:
            clauses.append("feasible = ?")
            params.append(int(feasible))
        if require_verified:
            clauses.append("contract_verified = 1")
        elif exclude_unverified:
            clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
        if real_solver_only:
            clauses.append("real_solver = 1")
        if exclude_nda:
            clauses.append(
                "NOT EXISTS ("
                "SELECT 1 FROM file_assets fa "
                "JOIN files f ON f.file_id = fa.file_id "
                "JOIN roots r ON r.id = f.root_id "
                "WHERE fa.asset_id = design_facets.asset_id AND r.nda = 1"
                ")"
            )
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM design_facets{where} ORDER BY cost IS NULL, cost ASC, asset_id LIMIT ?"
        params.append(int(limit))
        out: list[dict[str, Any]] = []
        for row in self.conn.execute(sql, params):
            item = dict(row)
            item["params"] = json.loads(item.pop("params_json") or "{}")
            out.append(item)
        return out

    def add_asset(
        self, file_id: str, draft: AssetDraft, *, connector_id: str, connector_version: str,
        content_sha256: str, parent_id: str | None = None,
    ) -> str:
        """Put one more asset on a file and leave the file's other assets as they are.

        For what is added after a scan: an approved description, an extraction.
        """
        asset_id = asset_id_for(draft, connector_id, connector_version, content_sha256)
        self._write_asset(asset_id, draft, utcnow())
        self.fts_remove(asset_id)
        self.fts_add(asset_id, token_string(draft.title), token_string(draft.text),
                     token_string(" ".join(draft.tags)))
        ordinal = self.conn.execute(
            "SELECT COALESCE(MAX(ordinal) + 1, 0) FROM file_assets WHERE file_id = ?", (file_id,)
        ).fetchone()[0]
        self.conn.execute(
            "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal, parent_asset_id) VALUES (?, ?, ?, ?)",
            (file_id, asset_id, ordinal, parent_id),
        )
        self.conn.execute(
            "UPDATE files SET n_assets = (SELECT COUNT(*) FROM file_assets WHERE file_id = ?) WHERE file_id = ?",
            (file_id, file_id),
        )
        return asset_id

    # ------------------------------------------------------------- annotations
    def promote(self, asset_id: str, note: str = "") -> bool:
        """Mark a design as good. A person's judgement, recorded as theirs; the library makes none."""
        if self.conn.execute("SELECT 1 FROM assets WHERE asset_id = ?", (asset_id,)).fetchone() is None:
            return False
        self.conn.execute(
            "INSERT INTO promotions (asset_id, note, at) VALUES (?, ?, ?) "
            "ON CONFLICT(asset_id) DO UPDATE SET note = excluded.note, at = excluded.at",
            (asset_id, note, utcnow()),
        )
        return True

    def unpromote(self, asset_id: str) -> None:
        self.conn.execute("DELETE FROM promotions WHERE asset_id = ?", (asset_id,))

    def promotions(self) -> dict[str, dict[str, str]]:
        return {row["asset_id"]: {"note": row["note"], "at": row["at"]}
                for row in self.conn.execute("SELECT asset_id, note, at FROM promotions")}

    def add_review(
        self, kind: str, asset_id: str, model: str, content: dict[str, Any], evidence: dict[str, Any],
        *, status: str = "pending", reason: str = "",
    ) -> str:
        stamp = utcnow()
        nonce = 0
        payload = json.dumps(content, sort_keys=True)
        while True:
            seed = utcnow_precise() if nonce == 0 else f"{utcnow_precise()}#{nonce}"
            review_id = short_id("review", kind, asset_id, model, payload, seed)
            if self.conn.execute("SELECT 1 FROM reviews WHERE id = ?", (review_id,)).fetchone() is None:
                break
            nonce += 1
        self.conn.execute(
            "INSERT INTO reviews (id, kind, asset_id, model, content, evidence, status, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (review_id, kind, asset_id, model, json.dumps(content, ensure_ascii=False),
             json.dumps(evidence, ensure_ascii=False), status, reason, stamp),
        )
        return review_id

    def get_review(self, review_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return _review(row) if row else None

    def list_reviews(self, status: str | None = None) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM reviews" + (" WHERE status = ?" if status else "") + " ORDER BY created_at, rowid",
            (status,) if status else (),
        ).fetchall()
        return [_review(row) for row in rows]

    def set_review_status(self, review_id: str, status: str, reason: str = "") -> bool:
        cursor = self.conn.execute("UPDATE reviews SET status = ?, reason = ? WHERE id = ?",
                                   (status, reason, review_id))
        return cursor.rowcount > 0

    # -------------------------------------------------------------------- edges
    def set_edges(self, edges: Iterable[Sequence[Any]]) -> int:
        """Write relations: ``(src_id, dst_id, rel, weight, source_method)``. An existing one is updated."""
        rows = [(str(src), str(dst), str(rel), float(weight), str(method), utcnow())
                for src, dst, rel, weight, method in edges]
        if rows:
            self.conn.executemany(
                "INSERT INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(src_id, dst_id, rel) DO UPDATE SET weight = excluded.weight, "
                "source_method = excluded.source_method, updated_at = excluded.updated_at",
                rows,
            )
            self._edge_generation += 1
        return len(rows)

    def clear_edges(self, src_ids: Sequence[str], *, rel: str | None = None) -> int:
        """Forget the relations that start at these ids, optionally only of one kind."""
        removed = 0
        for chunk in _chunks(src_ids):
            marks = ",".join("?" * len(chunk))
            cursor = self.conn.execute(
                f"DELETE FROM asset_edges WHERE src_id IN ({marks})" + (" AND rel = ?" if rel else ""),
                (*chunk, rel) if rel else chunk,
            )
            removed += cursor.rowcount
        if removed:
            self._edge_generation += 1
        return removed

    def delete_edges(self, ids: Sequence[str]) -> int:
        """Forget every relation that touches these ids, in either direction."""
        removed = 0
        for chunk in _chunks(ids):
            marks = ",".join("?" * len(chunk))
            cursor = self.conn.execute(
                f"DELETE FROM asset_edges WHERE src_id IN ({marks}) OR dst_id IN ({marks})",
                (*chunk, *chunk),
            )
            removed += cursor.rowcount
        if removed:
            self._edge_generation += 1
        return removed

    def delete_edges_of(self, rel: str) -> int:
        """Forget every relation of one kind, whatever it connects."""
        removed = self.conn.execute("DELETE FROM asset_edges WHERE rel = ?", (rel,)).rowcount
        if removed:
            self._edge_generation += 1
        return removed

    def edges_from(self, src_ids: Sequence[str], *, rel: str | None = None) -> list[sqlite3.Row]:
        """Relations that start at these ids."""
        return _edges(self.conn, "src_id", src_ids, rel)

    def edges_to(self, dst_ids: Sequence[str], *, rel: str | None = None) -> list[sqlite3.Row]:
        """Relations that end at these ids."""
        return _edges(self.conn, "dst_id", dst_ids, rel)

    def edge_stats(self) -> dict[str, Any]:
        """How many relations there are, by kind, and how many ids they connect."""
        by_rel = {
            row["rel"]: row["n"] for row in self.conn.execute(
                "SELECT rel, COUNT(*) AS n FROM asset_edges GROUP BY rel ORDER BY n DESC, rel"
            )
        }
        nodes = self.conn.execute(
            "SELECT COUNT(*) FROM (SELECT src_id AS id FROM asset_edges "
            "UNION SELECT dst_id FROM asset_edges)"
        ).fetchone()[0]
        return {"edges": sum(by_rel.values()), "by_rel": by_rel, "nodes": nodes}

    # --------------------------------------------------------------- duplicates
    def replace_duplicates(self, rows: Iterable[Sequence[Any]], *, only_kinds: Sequence[str] | None = None
                           ) -> dict[str, int]:
        """Write which assets are copies of which: ``(asset_id, canonical_id, similarity, method)``.

        The mapping is replaced in one transaction, because the clusters are found over the whole
        library at once. With ``only_kinds`` just the copies of those asset kinds are replaced and
        the marks of other kinds stay (a pass limited to some kinds must not unmark the rest).
        Returns how many copies there are and in how many clusters.
        """
        if only_kinds:
            marks_q = ",".join("?" * len(only_kinds))
            self.conn.execute(
                f"DELETE FROM asset_duplicates WHERE asset_id IN (SELECT asset_id FROM assets WHERE kind IN ({marks_q}))",
                list(only_kinds),
            )
        else:
            self.conn.execute("DELETE FROM asset_duplicates")
        marks = [(str(a), str(c), float(s), str(m), utcnow()) for a, c, s, m in rows]
        for start in range(0, len(marks), 400):
            self.conn.executemany(
                "INSERT OR REPLACE INTO asset_duplicates "
                "(asset_id, canonical_id, similarity, method, updated_at) VALUES (?, ?, ?, ?, ?)",
                marks[start : start + 400],
            )
        # Counted from the table, not from what this call wrote: with ``only_kinds`` other kinds' marks remain.
        copies = self.conn.execute("SELECT COUNT(*) FROM asset_duplicates").fetchone()[0]
        clusters = self.conn.execute("SELECT COUNT(DISTINCT canonical_id) FROM asset_duplicates").fetchone()[0]
        return {"copies": int(copies), "clusters": int(clusters)}

    def canonical_map(self, asset_ids: Sequence[str]) -> dict[str, str]:
        """``{copy: the asset it stands behind}`` for those of these ids that are copies."""
        found: dict[str, str] = {}
        for chunk in _chunks(asset_ids):
            marks = ",".join("?" * len(chunk))
            found.update({row[0]: row[1] for row in self.conn.execute(
                f"SELECT asset_id, canonical_id FROM asset_duplicates WHERE asset_id IN ({marks})", chunk
            )})
        return found

    def duplicates_of(self, canonical_ids: Sequence[str]) -> dict[str, list[str]]:
        """``{asset: the copies standing behind it}``; an asset without copies is left out."""
        found: dict[str, list[str]] = {}
        for chunk in _chunks(canonical_ids):
            marks = ",".join("?" * len(chunk))
            for canonical, copy in self.conn.execute(
                f"SELECT canonical_id, asset_id FROM asset_duplicates WHERE canonical_id IN ({marks}) "
                "ORDER BY canonical_id, asset_id", chunk
            ):
                found.setdefault(canonical, []).append(copy)
        return found

    def duplicate_rows(self, *, limit: int | None = None) -> list[sqlite3.Row]:
        """Every copy with what it stands behind, how alike they are and how that was judged."""
        sql = "SELECT asset_id, canonical_id, similarity, method, updated_at FROM asset_duplicates ORDER BY canonical_id, asset_id"
        return self.conn.execute(sql + (f" LIMIT {int(limit)}" if limit else "")).fetchall()

    def duplicate_stats(self) -> dict[str, Any]:
        """How many copies stand behind how many assets, by the way they were judged."""
        return {
            "copies": self.conn.execute("SELECT COUNT(*) FROM asset_duplicates").fetchone()[0],
            "assets_with_copies": self.conn.execute(
                "SELECT COUNT(DISTINCT canonical_id) FROM asset_duplicates"
            ).fetchone()[0],
            "by_method": {
                row["method"]: row["n"] for row in self.conn.execute(
                    "SELECT method, COUNT(*) AS n FROM asset_duplicates GROUP BY method ORDER BY n DESC, method"
                )
            },
            "largest_clusters": [
                {"canonical_id": row[0], "copies": row[1]} for row in self.conn.execute(
                    "SELECT canonical_id, COUNT(*) AS n FROM asset_duplicates "
                    "GROUP BY canonical_id ORDER BY n DESC, canonical_id LIMIT 5"
                )
            ],
        }

    # ------------------------------------------------------- outcome receipts
    def record_outcome_receipt(
        self,
        source_asset_id: str,
        target_asset_id: str,
        outcome: str,
        *,
        run_id: str = "",
        notes: str = "",
        receipt_id: str | None = None,
    ) -> str:
        """Persist a validation/refutation receipt durably so it survives graph rebuilds."""
        src = str(source_asset_id).strip()
        dst = str(target_asset_id).strip()
        out = str(outcome).strip()
        if not src or not dst or not out:
            raise ValueError("outcome receipt requires source_asset_id, target_asset_id, and outcome")
        rid = str(receipt_id).strip() if receipt_id else short_id("receipt", src, dst, out, str(run_id or ""))
        self.conn.execute(
            "INSERT INTO outcome_receipts "
            "(receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(receipt_id) DO UPDATE SET "
            "outcome = excluded.outcome, run_id = excluded.run_id, notes = excluded.notes",
            (rid, src, dst, out, str(run_id or ""), str(notes or ""), utcnow()),
        )
        return rid

    def list_outcome_receipts(
        self,
        *,
        source_asset_id: str | None = None,
        target_asset_id: str | None = None,
        outcome: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """List persisted outcome receipts, oldest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if source_asset_id:
            clauses.append("source_asset_id = ?")
            params.append(source_asset_id)
        if target_asset_id:
            clauses.append("target_asset_id = ?")
            params.append(target_asset_id)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at "
            f"FROM outcome_receipts{where} ORDER BY created_at, rowid LIMIT ?",
            (*params, int(limit)),
        ).fetchall()
        return [dict(row) for row in rows]

    # -------------------------------------------------------- inference cache
    def get_cached_inference(self, cache_key: str) -> bytes | None:
        """Retrieve a cached inference blob by key, or ``None`` if absent."""
        row = self.conn.execute(
            "SELECT value_blob FROM inference_cache WHERE cache_key = ?",
            (str(cache_key),),
        ).fetchone()
        return bytes(row[0]) if row is not None else None

    def set_cached_inference(
        self, cache_key: str, kind: str, model_id: str, value_blob: bytes
    ) -> None:
        """Store or overwrite an inference output blob in ``inference_cache``."""
        self.conn.execute(
            "INSERT INTO inference_cache (cache_key, kind, model_id, value_blob, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "kind = excluded.kind, model_id = excluded.model_id, "
            "value_blob = excluded.value_blob, updated_at = excluded.updated_at",
            (str(cache_key), str(kind), str(model_id), bytes(value_blob), utcnow()),
        )

    # --------------------------------------------------------- sparse vectors
    def upsert_sparse_vector(
        self, asset_id: str, encoder: str, weights: dict[str, float]
    ) -> None:
        """Insert or update sparse lexical weights for ``(asset_id, encoder)``."""
        cleaned = {str(k): float(v) for k, v in weights.items()}
        self.conn.execute(
            "INSERT INTO asset_sparse_vectors (asset_id, encoder, weights_json, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(asset_id, encoder) DO UPDATE SET "
            "weights_json = excluded.weights_json, updated_at = excluded.updated_at",
            (str(asset_id), str(encoder), json.dumps(cleaned, ensure_ascii=False, sort_keys=True), utcnow()),
        )

    def sparse_vectors(
        self, encoder: str, asset_ids: Sequence[str] | None = None
    ) -> list[tuple[str, dict[str, float]]]:
        """Return ``(asset_id, weights)`` pairs stored for ``encoder``."""
        if asset_ids is None:
            rows = self.conn.execute(
                "SELECT asset_id, weights_json FROM asset_sparse_vectors "
                "WHERE encoder = ? ORDER BY asset_id",
                (str(encoder),),
            ).fetchall()
            return [(str(r["asset_id"]), _decode_json(r["weights_json"], {})) for r in rows]
        if not asset_ids:
            return []
        out: list[tuple[str, dict[str, float]]] = []
        for chunk in _chunks(asset_ids):
            marks = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT asset_id, weights_json FROM asset_sparse_vectors "
                f"WHERE encoder = ? AND asset_id IN ({marks}) ORDER BY asset_id",
                (str(encoder), *chunk),
            ).fetchall()
            out.extend((str(r["asset_id"]), _decode_json(r["weights_json"], {})) for r in rows)
        return out

    # ------------------------------------------------------ visual page index
    def upsert_visual_page(
        self,
        page_id: str,
        file_id: str,
        page_no: int,
        encoder: str,
        patches_blob: bytes,
        *,
        width: int | None = None,
        height: int | None = None,
        n_patches: int = 0,
        patch_dim: int = 0,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """Insert or update a multi-patch visual page embedding record."""
        self.conn.execute(
            "INSERT INTO visual_page_index ("
            "page_id, file_id, page_no, encoder, width, height, "
            "n_patches, patch_dim, patches_blob, meta_json, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(page_id) DO UPDATE SET "
            "file_id = excluded.file_id, page_no = excluded.page_no, "
            "encoder = excluded.encoder, width = excluded.width, height = excluded.height, "
            "n_patches = excluded.n_patches, patch_dim = excluded.patch_dim, "
            "patches_blob = excluded.patches_blob, meta_json = excluded.meta_json, "
            "updated_at = excluded.updated_at",
            (
                str(page_id),
                str(file_id),
                int(page_no),
                str(encoder),
                int(width) if width is not None else None,
                int(height) if height is not None else None,
                int(n_patches),
                int(patch_dim),
                bytes(patches_blob),
                json.dumps(meta or {}, ensure_ascii=False, sort_keys=True),
                utcnow(),
            ),
        )

    def visual_pages(
        self, encoder: str | None = None, file_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Query stored visual page embedding records filtered by ``encoder`` and/or ``file_id``."""
        clauses: list[str] = []
        params: list[Any] = []
        if encoder is not None:
            clauses.append("encoder = ?")
            params.append(str(encoder))
        if file_id is not None:
            clauses.append("file_id = ?")
            params.append(str(file_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT page_id, file_id, page_no, encoder, width, height, "
            f"n_patches, patch_dim, patches_blob, meta_json, updated_at "
            f"FROM visual_page_index{where} ORDER BY file_id, page_no, page_id",
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["patches_blob"] = bytes(item["patches_blob"])
            item["meta"] = _decode_json(item.pop("meta_json", "{}"), {})
            out.append(item)
        return out

    # --------------------------------------------------------- tree summaries
    def upsert_tree_summary(
        self,
        node_id: str,
        file_id: str,
        *,
        parent_node_id: str = "",
        level: int = 0,
        title: str = "",
        summary: str = "",
        child_asset_ids: Sequence[str] = (),
        metrics: dict[str, Any] | None = None,
        model: str = "",
    ) -> None:
        """Insert or update a hierarchical summary tree node for a file."""
        self.conn.execute(
            "INSERT INTO tree_summaries ("
            "node_id, file_id, parent_node_id, level, title, summary, "
            "child_asset_ids_json, metrics_json, model, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(node_id) DO UPDATE SET "
            "file_id = excluded.file_id, parent_node_id = excluded.parent_node_id, "
            "level = excluded.level, title = excluded.title, summary = excluded.summary, "
            "child_asset_ids_json = excluded.child_asset_ids_json, "
            "metrics_json = excluded.metrics_json, model = excluded.model, "
            "updated_at = excluded.updated_at",
            (
                str(node_id),
                str(file_id),
                str(parent_node_id),
                int(level),
                str(title),
                str(summary),
                json.dumps([str(aid) for aid in child_asset_ids], ensure_ascii=False),
                json.dumps(metrics or {}, ensure_ascii=False, sort_keys=True),
                str(model),
                utcnow(),
            ),
        )

    def tree_summaries_for_file(self, file_id: str) -> list[dict[str, Any]]:
        """Return all tree summary nodes for ``file_id``, ordered by level and node id."""
        rows = self.conn.execute(
            "SELECT node_id, file_id, parent_node_id, level, title, summary, "
            "child_asset_ids_json, metrics_json, model, updated_at "
            "FROM tree_summaries WHERE file_id = ? ORDER BY level ASC, node_id ASC",
            (str(file_id),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["child_asset_ids"] = _decode_json(item.pop("child_asset_ids_json", "[]"), [])
            item["metrics"] = _decode_json(item.pop("metrics_json", "{}"), {})
            out.append(item)
        return out

    # ------------------------------------------------------------- hyperedges
    def upsert_hyperedge(self, row: dict[str, Any]) -> None:
        """Insert or update a co-occurrence hyperedge record."""
        edge_id = _clean_text(row.get("edge_id"))
        if not edge_id:
            raise ValueError("hyperedge requires non-empty edge_id")

        def _encode_json(json_key: str, raw_key: str, default: Any) -> str:
            if json_key in row and row[json_key] is not None:
                val = row[json_key]
                return val if isinstance(val, str) else json.dumps(
                    val, ensure_ascii=False, sort_keys=isinstance(val, dict)
                )
            val = row.get(raw_key, default)
            return val if isinstance(val, str) else json.dumps(
                val, ensure_ascii=False, sort_keys=isinstance(val, dict)
            )

        self.conn.execute(
            "INSERT INTO hyperedges ("
            "edge_id, template, substrate, band_bucket, solver, fidelity_tier, "
            "verdict, failure_cluster, rules_json, notes_json, asset_ids_json, "
            "metrics_json, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(edge_id) DO UPDATE SET "
            "template = excluded.template, substrate = excluded.substrate, "
            "band_bucket = excluded.band_bucket, solver = excluded.solver, "
            "fidelity_tier = excluded.fidelity_tier, verdict = excluded.verdict, "
            "failure_cluster = excluded.failure_cluster, rules_json = excluded.rules_json, "
            "notes_json = excluded.notes_json, asset_ids_json = excluded.asset_ids_json, "
            "metrics_json = excluded.metrics_json, updated_at = excluded.updated_at",
            (
                edge_id,
                _clean_text(row.get("template")),
                _clean_text(row.get("substrate")),
                _clean_text(row.get("band_bucket")),
                _clean_text(row.get("solver")),
                _clean_text(row.get("fidelity_tier")),
                _clean_text(row.get("verdict")),
                _clean_text(row.get("failure_cluster")),
                _encode_json("rules_json", "rules", []),
                _encode_json("notes_json", "notes", []),
                _encode_json("asset_ids_json", "asset_ids", []),
                _encode_json("metrics_json", "metrics", {}),
                _clean_text(row.get("updated_at")) or utcnow(),
            ),
        )

    def clear_hyperedges(self) -> int:
        """Delete all hyperedge rows and return how many were removed."""
        return int(self.conn.execute("DELETE FROM hyperedges").rowcount)

    def query_hyperedges(
        self,
        *,
        template: str | None = None,
        substrate: str | None = None,
        band_bucket: str | None = None,
        solver: str | None = None,
        fidelity_tier: str | None = None,
        verdict: str | None = None,
        exclude_fake: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Filter hyperedges by structured facet columns."""
        clauses: list[str] = []
        params: list[Any] = []
        for col, val in (
            ("template", template),
            ("substrate", substrate),
            ("band_bucket", band_bucket),
            ("solver", solver),
            ("fidelity_tier", fidelity_tier),
            ("verdict", verdict),
        ):
            if val:
                clauses.append(f"{col} = ?")
                params.append(str(val))
        if exclude_fake:
            clauses.append("LOWER(fidelity_tier) != 'fake' AND LOWER(solver) != 'fake'")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            f"SELECT * FROM hyperedges{where} "
            "ORDER BY updated_at DESC, edge_id ASC LIMIT ?"
        )
        params.append(int(limit))
        out: list[dict[str, Any]] = []
        for row in self.conn.execute(sql, params):
            item = dict(row)
            item["rules"] = _decode_json(item.pop("rules_json", "[]"), [])
            item["notes"] = _decode_json(item.pop("notes_json", "[]"), [])
            item["asset_ids"] = _decode_json(item.pop("asset_ids_json", "[]"), [])
            item["metrics"] = _decode_json(item.pop("metrics_json", "{}"), {})
            out.append(item)
        return out

    # ------------------------------------------------------- fts vocabulary
    def fts_term_df(self, terms: Sequence[str]) -> dict[str, int]:
        """Look up document frequencies from ``assets_fts_vocab`` in chunks of 400."""
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in terms:
            term = str(raw).replace('"', "").replace("'", "").strip().lower()
            if term and term not in seen:
                seen.add(term)
                cleaned.append(term)
        if not cleaned:
            return {}
        out: dict[str, int] = {}
        try:
            for chunk in _chunks(cleaned, 400):
                marks = ",".join("?" * len(chunk))
                for row in self.conn.execute(
                    f"SELECT term, doc FROM assets_fts_vocab WHERE term IN ({marks})",
                    chunk,
                ):
                    out[str(row[0])] = int(row[1])
        except sqlite3.OperationalError:
            return {}
        return out

    def optimize(self) -> None:
        """Run SQLite query planner maintenance."""
        self.conn.execute("PRAGMA optimize")

    # ------------------------------------------------------------- design notes
    def add_note(
        self, claim: str, evidence: Sequence[Sequence[str]], *, scope_template: str = "",
        scope_band: str = "", origin: str = "person", model: str = "", status: str | None = None,
        valid_at: str | None = None, reason: str = "",
    ) -> str:
        """Record what was learned, with the evidence for it as ``(asset_id, quote)`` pairs.

        A person's note stands as approved. A model's waits for a person (``pending_review``)
        unless a status is given.
        """
        if not str(claim).strip():
            raise ValueError("a note needs a claim")
        if not evidence:
            raise ValueError("a note needs evidence")
        now = utcnow()
        pairs = [(str(asset_id), str(quote)) for asset_id, quote in evidence]
        pairs_json = json.dumps(pairs, ensure_ascii=False)
        nonce = 0
        while True:
            seed = utcnow_precise() if nonce == 0 else f"{utcnow_precise()}#{nonce}"
            note_id = short_id("note", claim, pairs_json, seed)
            if self.conn.execute("SELECT 1 FROM design_notes WHERE note_id = ?", (note_id,)).fetchone() is None:
                break
            nonce += 1
        state = status or ("approved" if origin == "person" else "pending_review")
        self.conn.execute(
            "INSERT INTO design_notes (note_id, scope_template, scope_band, claim, status, origin, model, "
            "valid_at, reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (note_id, scope_template, scope_band, claim.strip(), state, origin, model,
             valid_at or now, reason, now, now),
        )
        self.conn.executemany(
            "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) VALUES (?, ?, ?, ?)",
            [(note_id, ordinal, asset_id, quote) for ordinal, (asset_id, quote) in enumerate(pairs)],
        )
        return note_id

    def get_note(self, note_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM design_notes WHERE note_id = ?", (note_id,)).fetchone()
        return self._note(row) if row else None

    def list_notes(
        self, *, status: str | None = None, scope_template: str | None = None, retired: bool = False,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Notes, oldest first. Unless ``retired``, only those that still take part: not superseded."""
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if scope_template:
            clauses.append("scope_template = ?")
            params.append(scope_template)
        if not retired:
            clauses.append("invalid_at IS NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM design_notes{where} ORDER BY created_at, rowid LIMIT ?", (*params, int(limit))
        ).fetchall()
        return [self._note(row) for row in rows]

    def set_note_status(self, note_id: str, status: str, reason: str = "") -> bool:
        cursor = self.conn.execute(
            "UPDATE design_notes SET status = ?, reason = ?, updated_at = ? WHERE note_id = ?",
            (status, reason, utcnow(), note_id),
        )
        return cursor.rowcount > 0

    def supersede_note(self, note_id: str, by_note_id: str, reason: str = "") -> bool:
        """Retire a note in favour of a later one. It stays on record and stops taking part."""
        if self.get_note(by_note_id) is None:
            return False
        now = utcnow()
        cursor = self.conn.execute(
            "UPDATE design_notes SET status = 'superseded', superseded_by = ?, invalid_at = ?, reason = ?, "
            "updated_at = ? WHERE note_id = ?",
            (by_note_id, now, reason, now, note_id),
        )
        return cursor.rowcount > 0

    def _note(self, row: sqlite3.Row) -> dict[str, Any]:
        note = dict(row)
        held = self.conn.execute(
            "SELECT asset_id, quote FROM design_note_evidence WHERE note_id = ? ORDER BY ordinal",
            (note["note_id"],),
        ).fetchall()
        present: set[str] = set()
        for chunk in _chunks([item["asset_id"] for item in held]):
            marks = ",".join("?" * len(chunk))
            present.update(r[0] for r in self.conn.execute(
                f"SELECT asset_id FROM assets WHERE asset_id IN ({marks})", chunk
            ))
        note["evidence"] = [
            {"asset_id": item["asset_id"], "quote": item["quote"], "in_library": item["asset_id"] in present}
            for item in held
        ]
        note["evidence_missing"] = [item["asset_id"] for item in held if item["asset_id"] not in present]
        return note

    # ----------------------------------------------------------------- vectors
    def set_vector(self, asset_id: str, encoder: str, vector: list[float]) -> None:
        blob = array("f", vector).tobytes()
        self.conn.execute(
            "INSERT INTO asset_vectors (asset_id, encoder, dim, vector) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(asset_id, encoder) DO UPDATE SET dim = excluded.dim, vector = excluded.vector",
            (asset_id, encoder, len(vector), blob),
        )
        self._vec_cache.pop(encoder, None)

    def vector_count(self, encoder: str) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM asset_vectors WHERE encoder = ?", (encoder,),
        ).fetchone()[0])

    @staticmethod
    def _is_json_blob(buf: bytes, dim: int) -> bool:
        if len(buf) == dim * 4:
            if not (buf.startswith(b"[") and buf.endswith(b"]")):
                return False
            try:
                parsed = json.loads(buf)
                return isinstance(parsed, list) and len(parsed) == dim
            except Exception:
                return False
        return buf.startswith(b"[")

    @classmethod
    def _decode_vector(cls, raw: bytes | memoryview, dim: int | None = None) -> list[float]:
        buf = bytes(raw)
        if (dim is None and buf.startswith(b"[") and buf.endswith(b"]")) or (
            dim is not None and cls._is_json_blob(buf, dim)
        ):
            return [float(x) for x in json.loads(buf)]
        arr = array("f")
        arr.frombytes(buf)
        return list(arr)

    def vectors(self, encoder: str) -> list[tuple[str, list[float]]]:
        rows = self.conn.execute(
            "SELECT v.asset_id, v.dim, v.vector FROM asset_vectors v JOIN assets a ON a.asset_id = v.asset_id "
            "WHERE v.encoder = ? ORDER BY v.rowid", (encoder,),
        ).fetchall()
        return [(row["asset_id"], self._decode_vector(row["vector"], int(row["dim"]))) for row in rows]

    def vector_matrix(self, encoder: str) -> tuple[list[str], Any] | None:
        """Return ``(asset_ids, float32 ndarray)`` when numpy is installed; cached per store."""
        cached = self._vec_cache.get(encoder)
        if cached is not None:
            return cached
        try:
            import numpy as np
        except ImportError:
            return None
        rows = self.conn.execute(
            "SELECT v.asset_id, v.dim, v.vector FROM asset_vectors v JOIN assets a ON a.asset_id = v.asset_id "
            "WHERE v.encoder = ? ORDER BY v.rowid", (encoder,),
        ).fetchall()
        if not rows:
            empty = ([], np.empty((0, 0), dtype=np.float32))
            self._vec_cache[encoder] = empty
            return empty
        ids: list[str] = []
        vecs = []
        for row in rows:
            buf = bytes(row["vector"])
            dim = int(row["dim"])
            if self._is_json_blob(buf, dim):
                vec = np.asarray(json.loads(buf), dtype=np.float32)
            else:
                vec = np.frombuffer(buf, dtype=np.float32)
            ids.append(row["asset_id"])
            vecs.append(vec)
        matrix = np.vstack(vecs)
        self._vec_cache[encoder] = (ids, matrix)
        return ids, matrix

    def assets_without_vector(
        self,
        encoder: str,
        kinds: Iterable[str],
        limit: int = 500,
        *,
        roots: Sequence[str] | None = None,
        exclude_exts: Sequence[str] | None = None,
        max_file_assets: int | None = None,
        skip_copies: bool = False,
    ) -> list[tuple[str, str]]:
        """(asset_id, embed_text) of assets of these kinds that have no vector for this encoder yet.

        With ``skip_copies`` the assets marked as copies of another are left out: the asset
        standing for them is the one given a vector, and search reaches the copies through it.
        """
        kinds = list(kinds)
        if not kinds:
            return []
        marks = ", ".join("?" * len(kinds))
        params: list[Any] = [*kinds, encoder]
        root_sql = ""
        if roots:
            root_marks = ", ".join("?" * len(roots))
            root_sql = (
                " AND EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                f"JOIN roots r ON r.id = f.root_id WHERE fa.asset_id = a.asset_id "
                f"AND f.status != 'missing' AND r.name IN ({root_marks}))"
            )
            params.extend(roots)
        ext_sql = ""
        cleaned_exts = [e.lstrip(".").lower() for e in (exclude_exts or []) if e]
        if cleaned_exts:
            ext_marks = ", ".join("?" * len(cleaned_exts))
            ext_sql = (
                " AND NOT EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                f"WHERE fa.asset_id = a.asset_id AND f.status != 'missing' AND f.ext IN ({ext_marks}))"
            )
            params.extend(cleaned_exts)
        size_sql = ""
        if max_file_assets is not None and max_file_assets > 0:
            size_sql = (
                " AND EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                "WHERE fa.asset_id = a.asset_id AND f.status != 'missing' AND f.n_assets <= ?)"
            )
            params.append(int(max_file_assets))
        copy_sql = (
            " AND NOT EXISTS (SELECT 1 FROM asset_duplicates d WHERE d.asset_id = a.asset_id)" if skip_copies else ""
        )
        params.append(limit)
        rows = self.conn.execute(
            f"SELECT a.asset_id, a.title, a.text FROM assets a WHERE a.kind IN ({marks}) AND a.text != '' "
            "AND NOT EXISTS (SELECT 1 FROM asset_vectors v WHERE v.asset_id = a.asset_id AND v.encoder = ?)"
            f"{root_sql}{ext_sql}{size_sql}{copy_sql} ORDER BY a.created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [(row["asset_id"], embed_text(row["title"] or "", row["text"] or "")) for row in rows]

    def count_copies_without_vector(self, encoder: str, kinds: Iterable[str]) -> int:
        """Marked copies of these kinds, with text, that have no vector for this encoder."""
        kinds = list(kinds)
        if not kinds:
            return 0
        marks = ", ".join("?" * len(kinds))
        return int(self.conn.execute(
            f"SELECT COUNT(*) FROM assets a JOIN asset_duplicates d ON d.asset_id = a.asset_id "
            f"WHERE a.kind IN ({marks}) AND a.text != '' "
            "AND NOT EXISTS (SELECT 1 FROM asset_vectors v WHERE v.asset_id = a.asset_id AND v.encoder = ?)",
            [*kinds, encoder],
        ).fetchone()[0])

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM assets WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        if row is None:
            return None
        asset = dict(row)
        asset["fields"] = json.loads(asset.pop("fields_json") or "{}")
        asset["tags"] = json.loads(asset.pop("tags_json") or "[]")
        asset["evidence"] = json.loads(asset.pop("evidence_json") or "{}")
        asset["files"] = self.asset_files([asset_id]).get(asset_id, [])
        return asset

    def asset_files(self, asset_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        ids = list(asset_ids)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.conn.execute(
                "SELECT fa.asset_id, f.root_id, r.name AS root_name, f.rel_path, f.name "
                "FROM file_assets fa "
                "JOIN files f ON f.file_id = fa.file_id "
                "JOIN roots r ON r.id = f.root_id "
                f"WHERE fa.asset_id IN ({marks}) AND f.status != ? "
                "ORDER BY f.rel_path",
                (*chunk, STATUS_MISSING),
            ):
                out.setdefault(row["asset_id"], []).append(
                    {
                        "root": row["root_name"],
                        "rel_path": row["rel_path"],
                        "name": row["name"],
                    }
                )
        return out

    # ------------------------------------------------------------ aggregates
    def status(self, *, exclude_nda: bool = False) -> dict[str, Any]:
        one = lambda sql, *p: self.conn.execute(sql, p).fetchone()[0]  # noqa: E731
        all_roots = [dict(r) for r in self.list_roots()]
        if not exclude_nda:
            by_status = {
                r["status"]: r["n"] for r in self.conn.execute(
                    "SELECT status, COUNT(*) AS n FROM files GROUP BY status"
                )
            }
            by_kind = {
                r["kind"]: r["n"] for r in self.conn.execute(
                    "SELECT kind, COUNT(*) AS n FROM assets GROUP BY kind ORDER BY n DESC"
                )
            }
            by_level = {
                r["level"]: r["n"] for r in self.conn.execute(
                    "SELECT level, COUNT(*) AS n FROM files WHERE status = ? GROUP BY level",
                    (STATUS_OK,),
                )
            }
            notes_by_status = {
                r["status"]: r["n"] for r in self.conn.execute(
                    "SELECT status, COUNT(*) AS n FROM design_notes GROUP BY status"
                )
            }
            return {
                "roots": all_roots,
                "files": one("SELECT COUNT(*) FROM files"),
                "files_by_status": by_status,
                "files_by_level": {str(k): v for k, v in sorted(by_level.items())},
                "assets": one("SELECT COUNT(*) FROM assets"),
                "assets_by_kind": by_kind,
                "design_facets": one("SELECT COUNT(*) FROM design_facets"),
                "waveform_signatures": one("SELECT COUNT(*) FROM waveform_signatures"),
                "edges": self.edge_stats(),
                "duplicates": self.duplicate_stats(),
                "design_notes": notes_by_status,
            }

        from .causal_graph import nda_asset_ids, nda_file_ids

        visible_roots = [r for r in all_roots if not r.get("nda")]
        nda_roots_excluded = len(all_roots) - len(visible_roots)
        blocked_files = nda_file_ids(self)
        blocked_assets = nda_asset_ids(self)

        by_status = {}
        by_level = {}
        files_total = 0
        for r in self.conn.execute("SELECT file_id, status, level FROM files"):
            if str(r["file_id"]) in blocked_files:
                continue
            files_total += 1
            st = r["status"]
            by_status[st] = by_status.get(st, 0) + 1
            if st == STATUS_OK:
                lv = r["level"]
                by_level[lv] = by_level.get(lv, 0) + 1

        by_kind = {}
        assets_total = 0
        for r in self.conn.execute("SELECT asset_id, kind FROM assets"):
            if str(r["asset_id"]) in blocked_assets:
                continue
            assets_total += 1
            k = r["kind"]
            by_kind[k] = by_kind.get(k, 0) + 1
        by_kind = dict(sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0])))

        design_facets_total = sum(
            1
            for r in self.conn.execute("SELECT asset_id FROM design_facets")
            if str(r[0]) not in blocked_assets
        )
        wave_sigs_total = sum(
            1
            for r in self.conn.execute("SELECT asset_id FROM waveform_signatures")
            if str(r[0]) not in blocked_assets
        )

        edge_by_rel: dict[str, int] = {}
        edge_nodes: set[str] = set()
        for r in self.conn.execute("SELECT src_id, dst_id, rel FROM asset_edges"):
            s_id, d_id = str(r["src_id"]), str(r["dst_id"])
            if s_id in blocked_assets or d_id in blocked_assets:
                continue
            rel = r["rel"]
            edge_by_rel[rel] = edge_by_rel.get(rel, 0) + 1
            edge_nodes.add(s_id)
            edge_nodes.add(d_id)
        edges_info = {
            "edges": sum(edge_by_rel.values()),
            "by_rel": dict(sorted(edge_by_rel.items(), key=lambda kv: (-kv[1], kv[0]))),
            "nodes": len(edge_nodes),
        }

        dup_copies = 0
        dup_canon: dict[str, int] = {}
        dup_by_method: dict[str, int] = {}
        for r in self.conn.execute("SELECT canonical_id, asset_id, method FROM asset_duplicates"):
            c_id, d_id = str(r["canonical_id"]), str(r["asset_id"])
            if c_id in blocked_assets or d_id in blocked_assets:
                continue
            dup_copies += 1
            dup_canon[c_id] = dup_canon.get(c_id, 0) + 1
            m = r["method"]
            dup_by_method[m] = dup_by_method.get(m, 0) + 1
        largest = [
            {"canonical_id": cid, "copies": cnt}
            for cid, cnt in sorted(dup_canon.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ]
        dups_info = {
            "copies": dup_copies,
            "assets_with_copies": len(dup_canon),
            "by_method": dict(sorted(dup_by_method.items(), key=lambda kv: (-kv[1], kv[0]))),
            "largest_clusters": largest,
        }

        nda_note_ids = set()
        if blocked_assets:
            for r in self.conn.execute("SELECT note_id, asset_id FROM design_note_evidence"):
                if str(r["asset_id"]) in blocked_assets:
                    nda_note_ids.add(str(r["note_id"]))
        notes_by_status = {}
        for r in self.conn.execute("SELECT note_id, status FROM design_notes"):
            if str(r["note_id"]) in nda_note_ids:
                continue
            st = r["status"]
            notes_by_status[st] = notes_by_status.get(st, 0) + 1

        return {
            "roots": visible_roots,
            "nda_roots_excluded": nda_roots_excluded,
            "files": files_total,
            "files_by_status": by_status,
            "files_by_level": {str(k): v for k, v in sorted(by_level.items())},
            "assets": assets_total,
            "assets_by_kind": by_kind,
            "design_facets": design_facets_total,
            "waveform_signatures": wave_sigs_total,
            "edges": edges_info,
            "duplicates": dups_info,
            "design_notes": notes_by_status,
        }

    def coverage(self, root_id: str | None = None) -> dict[str, Any]:
        where, params = ("WHERE root_id = ?", [root_id]) if root_id else ("", [])
        ext_rows = self.conn.execute(
            f"SELECT ext, level, status, COUNT(*) AS n FROM files {where} "
            "GROUP BY ext, level, status",
            params,
        ).fetchall()
        per_ext: dict[str, dict[str, Any]] = {}
        for row in ext_rows:
            entry = per_ext.setdefault(
                row["ext"] or "(none)",
                {"ext": row["ext"] or "(none)", "count": 0, "max_level": 0,
                 "by_status": {}, "by_level": {}},
            )
            entry["count"] += row["n"]
            entry["max_level"] = max(entry["max_level"], row["level"])
            entry["by_status"][row["status"]] = (
                entry["by_status"].get(row["status"], 0) + row["n"]
            )
            entry["by_level"][str(row["level"])] = (
                entry["by_level"].get(str(row["level"]), 0) + row["n"]
            )
        return {"per_ext": per_ext}


def _chunks(ids: Iterable[str], size: int = 500) -> Iterable[list[str]]:
    """Id lists short enough for SQLite's limit on the variables in one statement."""
    chunk: list[str] = []
    for asset_id in ids:
        chunk.append(str(asset_id))
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _edges(conn: sqlite3.Connection, column: str, ids: Iterable[str], rel: str | None) -> list[sqlite3.Row]:
    out: list[sqlite3.Row] = []
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        out.extend(conn.execute(
            f"SELECT * FROM asset_edges WHERE {column} IN ({marks})" + (" AND rel = ?" if rel else "")
            + f" ORDER BY rel, {column}",
            (*chunk, rel) if rel else chunk,
        ).fetchall())
    return out


def _decode_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _review(row: sqlite3.Row) -> dict[str, Any]:
    review = dict(row)
    review["content"] = json.loads(review.pop("content") or "{}")
    review["evidence"] = json.loads(review.pop("evidence") or "{}")
    return review
