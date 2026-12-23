"""Wave W11 contract tests for rfauto-kb 1.9.0 (Contract C-190KB-1).

Covers:
1. Closed-interval arithmetic (`Interval`, `parse_interval_predicate`,
   `check_interval_predicate_drc`): Moore arithmetic (`+`, `-`, `*`, `/`,
   intersection, union), `disjoint_contradiction` / `partial_overlap_tightening`
   / `consistent_subset` classification, non-destructive read-only store scan,
   and hard `roots.nda = 1` exclusion.
2. Local patent prior-art element audit (`audit_patent_prior_art_elements`):
   per-element matched `asset_id`s, verbatim excerpts, `element_coverage_ratio`,
   mandatory `is_legal_opinion=False` + exact disclaimer, and zero NDA leakage.
3. Opt-in VLM propose-and-verify bridge (`VisualVlmBridge`,
   `propose_and_verify_visual_asset`): graceful offline fallback with zero
   network calls when `vlm_proposer=None`, verified proposal multi-vector
   enhancement alongside `VisualPageEncoder`, and strict rejection of
   hallucinated / non-finite / out-of-range / OCR-conflicting values.
4. Version 1.9.0, SCHEMA_VERSION 14, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (56 == 56 == 56), zero-optional-dep import isolation.
"""

from __future__ import annotations

import math
import sys
import tomllib
from pathlib import Path

import pytest

from design_kb import __version__, bitemporal, mcp_content, orchestrator
from design_kb import visual_vlm_bridge as vvb
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store, utcnow
from design_kb.visual_index import DeterministicVisualPatchEncoder, maxsim_score

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_asset(
    store: Store,
    *,
    root_name: str,
    rel_path: str,
    nda: bool,
    asset_id: str,
    title: str,
    text: str,
) -> None:
    root_row = store.conn.execute("SELECT id FROM roots WHERE name = ?", (root_name,)).fetchone()
    if root_row is None:
        root_id = f"root_{root_name}"
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, '{}', ?)",
            (root_id, root_name, f"/synthetic/{root_name}", 1 if nda else 0, utcnow()),
        )
    else:
        root_id = str(root_row[0])
    file_id = f"file_{asset_id}"
    now = utcnow()
    store.conn.execute(
        """
        INSERT INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns,
            status, n_assets, scanned_at
        ) VALUES (?, ?, ?, ?, '.md', ?, 0, 'ok', 1, ?)
        """,
        (file_id, root_id, rel_path, rel_path, len(text), now),
    )
    store.conn.execute(
        """
        INSERT INTO assets (
            asset_id, kind, title, text, fields_json, tags_json, locator,
            level, method, evidence_json, created_at
        ) VALUES (?, 'document', ?, ?, '{}', '[]', '', 1, 'synthetic', '{}', ?)
        """,
        (asset_id, title, text, now),
    )
    store.conn.execute(
        "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (file_id, asset_id),
    )
    store.conn.commit()


def _seed_note(
    store: Store,
    *,
    note_id: str,
    claim: str,
    scope_template: str = "wilkinson",
    scope_band: str = "2.3-2.5 GHz",
    evidence_asset_id: str | None = None,
) -> None:
    now = utcnow()
    store.conn.execute(
        """
        INSERT INTO design_notes (
            note_id, scope_template, scope_band, claim, status, origin,
            model, valid_at, reason, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'approved', 'human', '', ?, '', ?, ?)
        """,
        (note_id, scope_template, scope_band, claim, now, now, now),
    )
    if evidence_asset_id is not None:
        store.conn.execute(
            "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) VALUES (?, 0, ?, 'quote')",
            (note_id, evidence_asset_id),
        )
    store.conn.commit()


def test_w11_version_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w11_interval_arithmetic_and_drc(tmp_path: Path) -> None:
    # Closed interval arithmetic sanity checks.
    a = bitemporal.Interval(1.0, 2.0, unit="mm")
    b = bitemporal.Interval(1.5, 3.0, unit="mm")
    assert (a + b) == bitemporal.Interval(2.5, 5.0, unit="mm")
    assert (a - b) == bitemporal.Interval(-2.0, 0.5, unit="mm")
    assert (bitemporal.Interval(-2.0, 3.0) * bitemporal.Interval(-1.0, 4.0)) == bitemporal.Interval(-8.0, 12.0)
    assert (bitemporal.Interval(2.0, 6.0) / bitemporal.Interval(1.0, 2.0)) == bitemporal.Interval(1.0, 6.0)
    assert a.intersect(b) == bitemporal.Interval(1.5, 2.0, unit="mm")
    assert a.union(b) == [bitemporal.Interval(1.0, 3.0, unit="mm")]
    with pytest.raises(ZeroDivisionError):
        _ = a / bitemporal.Interval(-1.0, 1.0)
    with pytest.raises(ValueError, match="incompatible interval units"):
        _ = a.intersect(bitemporal.Interval(1.0, 2.0, unit="ghz"))

    # Predicate parsing checks.
    p_tol = bitemporal.parse_interval_predicate("gap_mm: 1.10 +/- 0.05 mm")
    assert p_tol is not None and p_tol["param"] == "gap_mm"
    assert abs(p_tol["interval"].lo - 1.05) < 1e-9
    assert abs(p_tol["interval"].hi - 1.15) < 1e-9
    assert p_tol["interval"].unit == "mm"

    p_ineq = bitemporal.parse_interval_predicate("s11_max_db <= -20 dB")
    assert p_ineq is not None and p_ineq["param"] == "s11_max_db"
    assert p_ineq["interval"].lo == -math.inf and p_ineq["interval"].hi == -20.0

    # DRC over store notes + explicit predicates with hard NDA exclusion.
    store = Store.open(tmp_path / "drc.sqlite3")
    _seed_asset(
        store,
        root_name="pub",
        rel_path="pub.md",
        nda=False,
        asset_id="asset_pub",
        title="Public spec",
        text="width_mm: [1.0, 1.2] mm",
    )
    _seed_asset(
        store,
        root_name="secret",
        rel_path="secret.md",
        nda=True,
        asset_id="asset_nda",
        title="Secret spec",
        text="width_mm: [9.0, 10.0] mm",
    )
    _seed_note(store, note_id="n1", claim="width_mm: [1.00, 1.20] mm", evidence_asset_id="asset_pub")
    _seed_note(store, note_id="n2", claim="width_mm: [1.10, 1.30] mm", evidence_asset_id="asset_pub")
    _seed_note(store, note_id="n3", claim="width_mm: [1.50, 1.70] mm", evidence_asset_id="asset_pub")
    _seed_note(store, note_id="n4", claim="width_mm: [1.05, 1.15] mm", evidence_asset_id="asset_pub")
    # NDA-backed note MUST be excluded completely!
    _seed_note(store, note_id="n_nda", claim="width_mm: [9.00, 10.00] mm", evidence_asset_id="asset_nda")

    rep = bitemporal.check_interval_predicate_drc(
        store,
        predicates=[{"id": "ext_nda", "param": "width_mm", "expr": "[8.0, 8.5] mm", "nda": True}],
    )
    statuses = {f["status"] for f in rep["findings"]}
    assert "disjoint_contradiction" in statuses
    assert "partial_overlap_tightening" in statuses
    assert "consistent_subset" in statuses
    assert rep["n_nda_excluded"] == 2
    assert rep["n_disjoint"] >= 1
    assert rep["n_partial_overlap"] >= 1
    assert rep["n_consistent_subset"] >= 1
    for f in rep["findings"]:
        assert "n_nda" not in f["source_a"] and "n_nda" not in f["source_b"]
        assert "ext_nda" not in f["source_a"] and "ext_nda" not in f["source_b"]
    # Store remains untouched (non-destructive).
    assert store.conn.execute("SELECT COUNT(*) FROM design_notes").fetchone()[0] == 5
    assert rep["derived"] is True and rep["not_a_solver_result"] is True and rep["is_health_verdict"] is False
    store.close()


def test_w11_patent_prior_art_audit_disclaimer_and_nda_isolation(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "patent.sqlite3")
    _seed_asset(
        store,
        root_name="public_papers",
        rel_path="paper_a.md",
        nda=False,
        asset_id="asset_pub_1",
        title="Folded Cross-Coupled Waveguide Filter",
        text="A folded quadruplet cavity resonator structure achieves two finite transmission zeros near the passband.",
    )
    _seed_asset(
        store,
        root_name="secret_nda",
        rel_path="secret_claim.md",
        nda=True,
        asset_id="asset_secret_nda",
        title="Superconducting Quantum Flux Coupler",
        text="Superconducting flux coupler with tunable Josephson junction array and cryogenic shield.",
    )

    claims = [
        "folded quadruplet cavity resonator with transmission zeros",
        "superconducting flux coupler with tunable Josephson junction",
        "nonexistent plasma propulsion magnetic nozzle coil",
    ]
    rep = bitemporal.audit_patent_prior_art_elements(store, claims)

    assert rep["is_legal_opinion"] is False
    assert (
        rep["disclaimer"]
        == "Local prior-art retrieval aid only; not a legal opinion, patentability ruling, or FTO clearance."
    )
    assert rep["derived"] is True and rep["not_a_solver_result"] is True and rep["is_health_verdict"] is False
    assert rep["n_nda_excluded_assets"] == 1
    assert rep["n_assets_scanned"] == 1
    assert rep["n_elements"] == 3
    assert rep["n_elements_covered"] == 1
    assert abs(rep["element_coverage_ratio"] - (1.0 / 3.0)) < 1e-5

    # First element hits public asset with verbatim excerpt.
    el0 = rep["elements"][0]
    assert el0["covered"] is True
    assert el0["matches"][0]["asset_id"] == "asset_pub_1"
    assert "resonator" in el0["matches"][0]["excerpt"].lower()

    # Second element matches ONLY the NDA asset -> MUST report NOT covered with zero leak!
    el1 = rep["elements"][1]
    assert el1["covered"] is False and el1["matches"] == []
    assert "asset_secret_nda" not in str(rep)
    assert "cryogenic" not in str(rep).lower()
    store.close()


def test_w11_visual_vlm_bridge_offline_verified_and_hallucination_rejected() -> None:
    fake_img = b"\x89PNG\r\n\x1a\nsynthetic_plot_bytes_for_w11"
    encoder = DeterministicVisualPatchEncoder(grid=2, patch_dim=16)

    # 1. Default vlm_proposer=None -> graceful offline fallback, zero network calls.
    offline_res = vvb.propose_and_verify_visual_asset(fake_img, encoder=encoder)
    assert offline_res["mode"] == "offline_fallback"
    assert offline_res["status"] == "offline_no_proposer"
    assert offline_res["vlm_called"] is False
    assert offline_res["verified"] is False
    assert offline_res["index_safe_fields"] == {}
    assert offline_res["n_patches"] == 4  # 2x2 grid
    assert offline_res["derived"] is True and offline_res["not_a_solver_result"] is True
    assert offline_res["is_health_verdict"] is False

    # 2. Verified VLM proposal enhances multi-vector patches so semantic queries match!
    ocr_ok = "Plot S11 S21 2.0 GHz to 6.0 GHz Rogers RO4350B er=3.48 min S11 = -24.5 dB max S21 = -0.8 dB"

    def good_proposer(_img: bytes) -> dict[str, object]:
        return {
            "chart_type": "s_parameter",
            "f_min_ghz": 2.0,
            "f_max_ghz": 6.0,
            "y_min_db": -40.0,
            "y_max_db": 0.0,
            "curve_labels": ["S11", "S21"],
            "substrate": "RO4350B",
            "er": 3.48,
            "s11_min_db": -24.5,
            "s21_max_db": -0.8,
            "semantic_tags": ["bandpass", "microstrip"],
        }

    ok_res = vvb.propose_and_verify_visual_asset(
        fake_img,
        encoder=encoder,
        vlm_proposer=good_proposer,
        ocr_text=ocr_ok,
    )
    assert ok_res["verified"] is True
    assert ok_res["status"] == "verified"
    assert ok_res["vlm_called"] is True
    assert ok_res["rejection_reasons"] == []
    assert ok_res["index_safe_fields"]["er"] == 3.48
    assert ok_res["n_patches"] > 4  # semantic cue patches appended

    q_vecs = encoder.encode_query("bandpass microstrip ro4350b")
    sim_enriched = maxsim_score(q_vecs, ok_res["patches"])
    sim_base = maxsim_score(q_vecs, offline_res["patches"])
    assert sim_enriched > sim_base

    # 3. Hallucinated / unphysical / OCR-conflicting VLM proposal MUST be rejected!
    def bad_proposer(_img: bytes) -> dict[str, object]:
        return {
            "f_min_ghz": 8.0,   # inverted freq bounds + OCR mismatch
            "f_max_ghz": 2.0,
            "er": 5000.0,       # out of physical range
            "s11_min_db": 3.5,  # passive S11 > 0 dB!
            "s21_max_db": float("nan"),
            "curve_labels": ["S11", "S43"],  # S43 not in OCR
            "semantic_tags": ["hallucinated_tag"],
        }

    bad_res = vvb.propose_and_verify_visual_asset(
        fake_img,
        encoder=encoder,
        vlm_proposer=bad_proposer,
        ocr_text=ocr_ok,
    )
    assert bad_res["verified"] is False
    assert bad_res["status"] == "rejected_unverified"
    assert bad_res["index_safe_fields"] == {}
    assert bad_res["verified_tags"] == []
    assert bad_res["n_patches"] == 4  # NO hallucinated semantic cues written
    reasons = set(bad_res["rejection_reasons"])
    assert "invalid_freq_bounds" in reasons
    assert "er_out_of_physical_range" in reasons
    assert "passive_s11_above_zero_db" in reasons
    assert "non_finite:s21_max_db" in reasons
    assert "unsupported_curve_label:s43" in reasons


def test_w11_zero_optional_deps_import_isolation() -> None:
    for mod in ("design_kb.bitemporal", "design_kb.visual_vlm_bridge"):
        __import__(mod)
    assert "rfauto" not in sys.modules
