"""Regression and metamorphic tests for v3.4 physical credibility fixes & Gold-5 provenance."""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import zipfile
from pathlib import Path
from typing import Any

import pytest

from design_kb.analyzers.dimensionless import compute_buckingham_pi_vector
from design_kb.analyzers.failure_radar import build_failure_radar, check_candidate_risk
from design_kb.analyzers.plot_digitizer import digitize_svg_plot, export_digitized_touchstone
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.family_exchange import (
    build_solver_hints,
    build_spec_targets,
    export_rfpack,
    import_rfpack,
)
from design_kb.finder import _extract_s11_db, _extract_s21_db, find_by_spec
from design_kb.pipeline import Ingestor
from design_kb.priors import (
    build_prior_spec,
    build_survey_and_schematic_seed,
    derive_prior_bounds,
    enrich_pack_metrics,
)
from design_kb.service import prior_pack
from design_kb.store import Store, file_id_for
from design_kb.watcher import LibraryWatcher
from design_kb.waveforms import extract_waveform_signature, search_by_mask, store_signature


def _add_design_asset(
    store: Store,
    root_dir: Path,
    aid: str,
    fields: dict[str, Any],
    *,
    kind: str = "design_run",
    title: str | None = None,
    mtime_ns: int = 1,
) -> str:
    fid = file_id_for("pub", f"{aid}.json")
    store.upsert_file(
        FileRecord(
            path=None,
            rel_path=f"{aid}.json",
            name=f"{aid}.json",
            ext="json",
            size=10,
            mtime_ns=mtime_ns,
            content_sha256=f"sha_{aid}",
            root_id="pub",
            root_path=root_dir,
        )
    )
    ids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind=kind,
                title=title or aid,
                locator=aid,
                text=f"{aid} {fields.get('template_family', '')}",
                fields=fields,
                level=Level.PARSED,
                method="test_v34",
            )
        ],
        content_sha256=f"sha_{aid}",
        connector_id="test_v34",
        connector_version="1",
    )
    return ids[0]


def _make_rfpack_bundle(
    dest: Path,
    ts_bytes: bytes,
    *,
    ts_name: str = "nominal.s2p",
    template: str = "wr90_waveguide",
    measured_mask: list[list[bool]] | None = None,
    extra_manifest: dict[str, Any] | None = None,
    kb_provenance: dict[str, Any] | None = None,
    contract_report: dict[str, Any] | None = None,
    s11_max_db: float | None = None,
) -> str:
    ts_sha = hashlib.sha256(ts_bytes).hexdigest()
    files_map: dict[str, str] = {}
    payloads: dict[str, bytes] = {ts_name: ts_bytes}
    cert: dict[str, Any] = {"case": template}
    if s11_max_db is not None:
        cert["s11_max_db"] = s11_max_db
    files_map["accuracy_certificate"] = "accuracy_certificate.json"
    payloads["accuracy_certificate.json"] = json.dumps(cert).encode("utf-8")
    if kb_provenance is not None:
        files_map["kb_provenance"] = "kb_provenance.json"
        payloads["kb_provenance.json"] = json.dumps(kb_provenance).encode("utf-8")
    if contract_report is not None:
        files_map["contract_report"] = "contract_report.json"
        payloads["contract_report.json"] = json.dumps(contract_report).encode("utf-8")
    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": ts_name,
        "touchstone_sha256": ts_sha,
        "files": files_map,
    }
    if measured_mask is not None:
        manifest["measured_mask"] = measured_mask
    if extra_manifest:
        manifest.update(extra_manifest)
    payloads["manifest.json"] = json.dumps(manifest).encode("utf-8")
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(payloads.items()):
            zf.writestr(name, data)
    return ts_sha


_SAMPLE_S2P = (
    b"! Synthetic 2-port WR90 sample\n"
    b"# GHz S DB R 50\n"
    b"8.2 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
    b"10.0 -25.0 -10.0 -0.15 -5.0 -0.15 -5.0 -25.0 -10.0\n"
    b"12.4 -18.0 -20.0 -0.3 -10.0 -0.3 -10.0 -18.0 -20.0\n"
)


# ---------------------------------------------------------------------------
# K1 (RF-011): Recall vs Full-Band Spec Satisfaction Separation
# ---------------------------------------------------------------------------


def test_k1_waveform_narrow_notch_and_recall_only_flags(tmp_path: Path) -> None:
    st = Store.open(tmp_path / "k1_wf.sqlite3")
    try:
        n_pts = 1001
        f_hz = [1.0e9 + (1.0e9 * i / (n_pts - 1)) for i in range(n_pts)]
        s11 = [-25.0] * n_pts
        s21 = [-30.0 if abs((f / 1.0e9) - 1.5) <= 0.002 else -0.1 for f in f_hz]
        sig = extract_waveform_signature(f_hz, s11_db=s11, s21_db=s21, n_ports=2)
        assert sig is not None
        assert sig["meta"]["s21_min_db"] == -30.0
        assert sig["meta"]["s11_max_db"] == -25.0
        store_signature(st, "notch", sig)

        # Legacy signature missing meta.s21_min_db with n_points > n_bins must fail closed.
        sig_no_meta = dict(sig)
        sig_no_meta["meta"] = {"derived": True}
        store_signature(st, "notch_nometa", sig_no_meta)

        hits = search_by_mask(st, f_min_ghz=1.0, f_max_ghz=2.0, s21_min_db=-3.0)
        by_id = {h["asset_id"]: h for h in hits}
        assert by_id["notch"]["satisfied"] is False
        assert by_id["notch"]["violation_db"] == pytest.approx(27.0, abs=0.05)
        assert by_id["notch"]["recall_only"] is True
        assert by_id["notch"]["verified_full_band"] is False
        assert by_id["notch"]["aliasing_risk"] is True
        assert by_id["notch_nometa"]["satisfied"] is False
        assert by_id["notch_nometa"]["recall_only"] is True
    finally:
        st.close()


def test_k1_finder_s21_worst_case_and_no_cross_band_fallback(tmp_path: Path) -> None:
    assert _extract_s21_db({"s21_min_db": -24.0, "s21_max_db": -0.1}) == -24.0
    assert _extract_s21_db({"outcome": {"s21_max_db": -0.1}}) is None
    assert _extract_s11_db({"outcome": {"s11_db_max@1-2": -25.0}}, target_band=(6.0, 8.0)) is None
    assert _extract_s11_db({"outcome": {"s11_db_max@1-2": -25.0}}, target_band=(1.0, 2.0)) == -25.0
    assert (
        _extract_s11_db(
            {"outcome": {"s11_db_max@1-2": -25.0}, "s11_max_db": -22.0},
            target_band=(6.0, 8.0),
        )
        is None
    )

    st = Store.open(tmp_path / "k1_find.sqlite3")
    try:
        st.upsert_root("pub", "pub", "pub", False, {})
        _add_design_asset(
            st,
            tmp_path,
            "s21_bad",
            {
                "template_family": "bpf_k1",
                "band_ghz": [6.0, 8.0],
                "s21_min_db": -24.0,
                "s21_max_db": -0.1,
                "s11_max_db": -15.0,
            },
        )
        _add_design_asset(
            st,
            tmp_path,
            "s11_wrong_band",
            {
                "template_family": "bpf_k1",
                "band_ghz": [1.0, 9.0],
                "outcome": {"s11_db_max@1-2": -25.0},
            },
        )
        st.commit()

        assert find_by_spec(st, band_ghz=[6.0, 8.0], s21_min_db=-1.0)["hits"] == []
        assert find_by_spec(st, band_ghz=[6.0, 8.0], s11_max_db=-20.0)["hits"] == []
    finally:
        st.close()


# ---------------------------------------------------------------------------
# K2: Unified outcome & metrics holdout filtering
# ---------------------------------------------------------------------------


def test_k2_priors_unified_outcome_and_metrics_holdout_exclusion(tmp_path: Path) -> None:
    st = Store.open(tmp_path / "k2.sqlite3")
    try:
        st.upsert_root("pub", "pub", "pub", False, {})
        for idx, (w_val, val, cost, field_name) in enumerate(
            [
                (1.0, -12.0, 5.0, "outcome"),
                (1.1, -14.0, 3.0, "metrics"),
                (2.5, -30.0, 0.0, "outcome"),
                (2.8, -28.0, 0.1, "metrics"),
            ]
        ):
            _add_design_asset(
                st,
                tmp_path,
                f"k2_r{idx}",
                {
                    "template_family": "k2_tpl",
                    "params": {"w": w_val},
                    "cost": cost,
                    field_name: {"s11_db_max_in_band": val},
                    "fidelity_tier": "helm",
                },
                mtime_ns=idx + 1,
            )
        st.commit()

        pack = prior_pack(st, "k2_tpl")
        enriched = enrich_pack_metrics(st, pack)
        derived = derive_prior_bounds(
            enriched, exclude_target_le=-20.0, metric_key="s11_db_max_in_band"
        )
        assert derived["stats"]["excluded_leakage"] == 2
        assert derived["bounds"]["w"]["high"] < 1.5
    finally:
        st.close()


# ---------------------------------------------------------------------------
# K3: Watcher transient read-error retry (added + modified)
# ---------------------------------------------------------------------------


def test_k3_watcher_retries_transient_errors_for_added_and_modified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "k3_home"
    root_dir = tmp_path / "k3_root"
    home.mkdir()
    root_dir.mkdir()
    note = root_dir / "note.md"
    note.write_text("# v1\nInitial content.\n", encoding="utf-8")

    cfg = LibraryConfig(home=home, roots=[RootConfig(name="docs", path=root_dir)])
    cfg.save()
    watcher = LibraryWatcher(cfg, use_watchdog=False, refresh_waveforms=False)

    orig_read = Ingestor.read_one
    calls = {"n": 0, "fail_once": True}

    def _flaky(self: Any, root: Any, rel_path: str, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["fail_once"]:
            calls["fail_once"] = False
            raise PermissionError("locked")
        return orig_read(self, root, rel_path, *args, **kwargs)

    monkeypatch.setattr(Ingestor, "read_one", _flaky)

    # Added file fails once, succeeds on next poll without mtime/size change.
    ev1 = watcher.run_once()
    assert len(ev1) == 1 and ev1[0]["status"] == "error"
    ev2 = watcher.run_once()
    assert calls["n"] == 2 and any(e["status"] != "error" for e in ev2)

    # Modified file fails once, succeeds on next poll without mtime/size change.
    note.write_text("# v2\nUpdated content with different length.\n", encoding="utf-8")
    calls["fail_once"] = True
    ev3 = watcher.run_once()
    assert len(ev3) == 1 and ev3[0]["status"] == "error"
    ev4 = watcher.run_once()
    assert calls["n"] == 4 and any(e["status"] != "error" for e in ev4)


# ---------------------------------------------------------------------------
# X3 (RF-015B): Lossless .rfpack.zip Touchstone roundtrip (disk + :memory:)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("in_memory", [False, True])
def test_x3_rfpack_lossless_touchstone_and_provenance_roundtrip(
    tmp_path: Path, in_memory: bool
) -> None:
    mask = [[True, False], [True, False]]
    orig_pack = tmp_path / "orig.rfpack.zip"
    orig_sha = _make_rfpack_bundle(
        orig_pack,
        _SAMPLE_S2P,
        ts_name="wr90.s2p",
        measured_mask=mask,
        kb_provenance={"design_id": "dsn_wr90", "solve_receipt_id": "rcpt_001"},
    )

    st = Store.open(":memory:" if in_memory else tmp_path / "x3.sqlite3")
    try:
        imp = import_rfpack(st, orig_pack)
        assert imp["ok"] is True
        assert imp["asset_id"] == imp["asset_ids"][0]
        assert imp["touchstone_persisted"] is True
        assert imp["touchstone_sha256"] == orig_sha
        stored = st.get_asset(str(imp["asset_id"]))
        assert stored is not None
        if in_memory:
            assert "embedded_touchstone_blob_rel" not in stored["fields"]
            assert not (Path.cwd() / ".rfpack_blobs").exists()
        else:
            assert "embedded_touchstone_blob_rel" in stored["fields"]

        reexp = tmp_path / f"reexp_{'mem' if in_memory else 'disk'}.rfpack.zip"
        exp = export_rfpack(st, str(imp["asset_id"]), reexp)
        assert exp["touchstone"] == "wr90.s2p"
        assert exp["touchstone_sha256"] == orig_sha

        with zipfile.ZipFile(reexp, "r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["touchstone_sha256"] == orig_sha
            assert manifest["measured_mask"] == mask
            assert zf.read(manifest["touchstone"]) == _SAMPLE_S2P
            prov = json.loads(zf.read("kb_provenance.json").decode("utf-8"))
            assert prov["design_id"] == "dsn_wr90"
            assert prov["observation_id"] == "rcpt_001"
            assert prov["reexport_of"] is not None
    finally:
        st.close()


# ---------------------------------------------------------------------------
# Gold-5 (RF-012): Independent observation provenance & deduplication
# ---------------------------------------------------------------------------


def test_gold5_observation_dedup_in_spec_targets_and_priors(tmp_path: Path) -> None:
    st = Store.open(tmp_path / "gold5.sqlite3")
    try:
        st.upsert_root("pub", "pub", "pub", False, {})
        runs = [
            ("run_A", "obs_A", -12.0, 1.0, 10.0, None),
            ("run_B", "obs_B", -16.0, 1.2, 6.0, None),
            ("run_C_orig", "obs_C", -28.0, 1.4, 1.0, None),
            *[
                (f"run_C_copy_{i}", "obs_C", -28.0, 1.4, 1.0, "run_C_orig")
                for i in range(5)
            ],
        ]
        for idx, (rid, obs_id, s11_val, w_val, cost, reexp) in enumerate(runs):
            _add_design_asset(
                st,
                tmp_path,
                rid,
                {
                    "template_family": "gold5_bpf",
                    "run_id": rid,
                    "observation_id": obs_id,
                    "artifact_id": f"art_{rid}",
                    "reexport_of": reexp,
                    "params": {"w": w_val},
                    "cost": cost,
                    "band_ghz": [2.0, 3.0],
                    "freq_range_ghz": [1.0, 5.0],
                    "s11_max_db": s11_val,
                    "physics_verified": True,
                },
                mtime_ns=idx + 1,
            )
        st.commit()

        targets = build_spec_targets(st, "gold5_bpf")
        assert targets["n_artifacts"] == 8
        assert targets["n_independent_observations"] == 3
        assert targets["s11_max_db_p50"] == pytest.approx(-16.0, abs=1e-4)
        assert targets["target_passband_ghz"] == [2.0, 3.0]
        assert targets["sweep_band_ghz"] == [1.0, 5.0]

        # Re-importing the exact same Touchstone bytes under a different zip name must stay 1 obs.
        p1 = tmp_path / "copy1.rfpack.zip"
        p2 = tmp_path / "copy2.rfpack.zip"
        _make_rfpack_bundle(p1, _SAMPLE_S2P, template="rfpack_obs_tpl")
        _make_rfpack_bundle(p2, _SAMPLE_S2P, template="rfpack_obs_tpl", extra_manifest={"created_at": "2026-12-29T00:00:00Z"})
        import_rfpack(st, p1)
        import_rfpack(st, p2)
        rt = build_spec_targets(st, "rfpack_obs_tpl", include_unverified=True)
        assert rt["n_artifacts"] == 2
        assert rt["n_independent_observations"] == 1
        assert "unverified record included" in rt.get("warnings", [])

        # derive_prior_bounds also reports deduplicated counts.
        ps = build_prior_spec(st, "gold5_bpf")
        assert ps["stats"]["n_independent_observations"] == 3
    finally:
        st.close()


# ---------------------------------------------------------------------------
# §3.3 & §4.3 Mechanism Fixes
# ---------------------------------------------------------------------------


def test_mechanism_fixes_schematic_seed_dimensionless_radar_digitizer_and_hints(
    tmp_path: Path,
) -> None:
    st = Store.open(tmp_path / "mech.sqlite3")
    try:
        st.upsert_root("pub", "pub", "pub", False, {})
        # Incompatible low-freq FR4 LNA/MCU PCB must be excluded from 7 GHz RO4350B BPF seed.
        _add_design_asset(
            st,
            tmp_path,
            "bad_fr4_lna",
            {
                "template_family": "lna_mcu",
                "substrate": "FR4",
                "band_ghz": [0.1, 0.2],
                "impedance_constraints": [{"net": "CLK", "target_ohm": 50.0}],
                "components": [{"ref": "U1", "part": "MCU_X", "package": "QFN"}],
            },
            kind="pcb_stackup",
            title="FR4 MCU board",
        )
        # Compatible RO4350B stackup must populate substrate_candidates & stackup_candidates.
        _add_design_asset(
            st,
            tmp_path,
            "good_ro4350b",
            {
                "template_family": "bpf",
                "substrate": {"name": "RO4350B", "er": 3.66, "h_mm": 0.508},
                "band_ghz": [6.5, 7.5],
                "layers": [{"name": "L1", "thickness_mm": 0.035}],
                "impedance_constraints": [{"net": "RF_IN", "target_ohm": 50.0}],
            },
            kind="pcb_stackup",
            title="RO4350B 7GHz BPF stackup",
        )
        st.commit()

        seed = build_survey_and_schematic_seed(
            st, "bpf", band_ghz=[6.5, 7.5], substrate="RO4350B"
        )
        assert seed["advisory_only"] is True
        assert any(s["name"] == "RO4350B" for s in seed["substrate_candidates"])
        assert len(seed["stackup_candidates"]) == 1
        assert all(imp["net"] == "RF_IN" for imp in seed["impedance_constraints"])
        assert seed["component_bom_hints"] == []

        # build_solver_hints: empty evidence must NOT fabricate recommended_plugins.
        empty_hints = build_solver_hints(st, "nonexistent_family_xyz")
        assert empty_hints["source_asset_ids"] == []
        assert empty_hints["recommended_plugins"] == []
        assert empty_hints["fallback_default"] is True

        # dimensionless: strict dict key-order metamorphic invariance.
        base_items = [("w_mm", 1.2), ("gap_mm", 0.2), ("feed_w", 0.8), ("l_mm", 8.0)]
        ref_pi = compute_buckingham_pi_vector(
            dict(base_items), f0_ghz=5.0, er=3.66, h_mm=0.508
        )
        assert ref_pi["w_mm"] == 1.2
        for perm in itertools.permutations(base_items):
            got = compute_buckingham_pi_vector(
                dict(perm), f0_ghz=5.0, er=3.66, h_mm=0.508
            )
            assert got == ref_pi

        # failure_radar: partial 1/4 match must NOT inflate param_overlap to 1.0.
        st.conn.execute(
            "INSERT INTO design_facets "
            "(asset_id, kind, template, run_id, band, substrate, s11_max_db, feasible, solver, fidelity_tier, status, params_json, dimensionless_json, updated_at) "
            "VALUES (?, 'design_run', 'test_tpl', 'r1', '', '', -4.0, 0, 'helm', 'helm', 'done', ?, '{}', '2026-12-29')",
            ("fail_1", json.dumps({"p1": 1.0, "p2": 2.0, "p3": 3.0, "p4": 4.0})),
        )
        st.commit()
        radar = build_failure_radar(st, template="test_tpl")
        assert radar["advisory_only"] is True
        risk = check_candidate_risk(
            st,
            template="test_tpl",
            params={"p1": 1.0, "p2": 99.0, "p3": 99.0, "p4": 99.0},
        )
        assert risk["advisory_only"] is True
        if risk["warnings"]:
            # 0.55 * (1/4) = 0.1375 < 0.15 threshold, so inflated warning is suppressed.
            assert risk["warnings"][0]["risk_score"] < 0.3

        # plot_digitizer: explicit magnitude-only & non-signoff metadata.
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
            '<rect x="10" y="10" width="80" height="80" fill="none" stroke="black"/>'
            '<polyline points="10,20 50,80 90,20" fill="none" stroke="blue"/>'
            "</svg>"
        )
        dig = digitize_svg_plot(
            svg, f_min_ghz=1.0, f_max_ghz=5.0, y_min_db=-40.0, y_max_db=0.0, allow_path=False
        )
        assert dig["reconstructed_magnitude_only"] is True
        assert dig["phase_reconstructed"] is False
        assert dig["signoff_eligible"] is False
        out_s1p = tmp_path / "dig.s1p"
        exp_ts = export_digitized_touchstone(dig, out_s1p, check_hygiene=False)
        assert exp_ts["reconstructed_magnitude_only"] is True
        assert exp_ts["phase_reconstructed"] is False
        assert exp_ts["signoff_eligible"] is False
        hdr = out_s1p.read_text(encoding="utf-8")
        assert "! reconstructed_magnitude_only=True" in hdr
        assert "! phase_reconstructed=False" in hdr
        assert "! signoff_eligible=False" in hdr
        assert math.isfinite(dig["values_db"][0])
    finally:
        st.close()


# ---------------------------------------------------------------------------
# Red-team audit regressions (#80: 5 P0 + 2 P1)
# ---------------------------------------------------------------------------


def test_auditor_regressions_all_7_defects(tmp_path: Path) -> None:
    # 1. P0 K1 sub-band aliasing bypass (per-bin conservative envelope + legacy fail-closed)
    st1 = Store.open(tmp_path / "aud1.sqlite3")
    try:
        n_pts = 1001
        f_hz = [0.5e9 + (2.5e9 * i / (n_pts - 1)) for i in range(n_pts)]
        s11 = [-25.0] * n_pts
        s21 = [-30.0 if abs((f / 1.0e9) - 1.5) <= 0.002 else -0.1 for f in f_hz]
        sig = extract_waveform_signature(f_hz, s11_db=s11, s21_db=s21, n_ports=2)
        assert sig is not None
        assert "s21_min_bins_db" in sig["meta"]
        store_signature(st1, "subband_notch", sig)

        legacy = dict(sig)
        legacy["meta"] = {"s21_min_db": -30.0, "s21_max_db": -0.1, "derived": True}
        store_signature(st1, "subband_legacy", legacy)

        sub_hits = {
            h["asset_id"]: h
            for h in search_by_mask(st1, f_min_ghz=1.0, f_max_ghz=2.0, s21_min_db=-3.0)
        }
        assert sub_hits["subband_notch"]["satisfied"] is False
        assert sub_hits["subband_notch"]["violation_db"] == pytest.approx(27.0, abs=0.05)
        assert sub_hits["subband_legacy"]["satisfied"] is False

        # Disjoint clean sub-band [2.0, 2.5] GHz with no notch remains satisfied.
        clean_hits = {
            h["asset_id"]: h
            for h in search_by_mask(st1, f_min_ghz=2.0, f_max_ghz=2.5, s21_min_db=-3.0)
        }
        assert clean_hits["subband_notch"]["satisfied"] is True
        assert clean_hits["subband_legacy"]["satisfied"] is False
    finally:
        st1.close()

    # 2. P0 K1 finder cross-container band leak & s21 min beating mean across containers
    assert (
        _extract_s11_db(
            {"outcome": {"s11_db_max@1-2": -25.0}, "metrics": {"s11_max_db": -25.0}},
            target_band=(6.0, 8.0),
        )
        is None
    )
    assert (
        _extract_s21_db({"outcome": {"s21_db_mean_in_band": -0.5}, "s21_min_db": -24.0}) == -24.0
    )
    assert (
        _extract_s21_db(
            {"outcome": {"s21_db_mean_in_band": -0.5}, "metrics": {"s21_min_db": -22.0}}
        )
        == -22.0
    )

    # 3. P0 X3 read-only Store export of >512 KB Touchstone from .rfpack_blobs/
    big_rows = [f"{1.0 + i * 0.001:.6f} -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n" for i in range(15000)]
    big_s2p = ("! Big synthetic s2p\n# GHz S DB R 50\n" + "".join(big_rows)).encode("utf-8")
    assert len(big_s2p) > 512 * 1024
    big_zip = tmp_path / "big.rfpack.zip"
    big_sha = _make_rfpack_bundle(big_zip, big_s2p, ts_name="big.s2p")
    db_big = tmp_path / "big_ro.sqlite3"
    stw = Store.open(db_big)
    try:
        imp_big = import_rfpack(stw, big_zip)
        aid_big = str(imp_big["asset_id"])
    finally:
        stw.close()
    str_ro = Store.open(db_big, readonly=True)
    try:
        re_big = tmp_path / "big_reexp.rfpack.zip"
        exp_big = export_rfpack(str_ro, aid_big, re_big)
        assert exp_big["touchstone"] == "big.s2p"
        assert exp_big["touchstone_sha256"] == big_sha
    finally:
        str_ro.close()

    # 4. P0 Gold-5 cross-source observation_id normalization (obs_sha256_/sha & obs:/rcpt:)
    st4 = Store.open(tmp_path / "aud4.sqlite3")
    try:
        st4.upsert_root("pub", "pub", "pub", False, {})
        ts_sha = "a" * 64
        _add_design_asset(
            st4,
            tmp_path,
            "run_sha",
            {
                "template_family": "g5_xsrc",
                "touchstone_sha256": ts_sha,
                "params": {"w": 1.0},
                "cost": 1.0,
                "s11_max_db": -28.0,
                "physics_verified": True,
            },
            mtime_ns=1,
        )
        _add_design_asset(
            st4,
            tmp_path,
            "rfpack_obs_sha",
            {
                "template_family": "g5_xsrc",
                "observation_id": f"obs_sha256_{ts_sha}",
                "params": {"w": 1.1},
                "cost": 1.0,
                "s11_max_db": -28.0,
                "physics_verified": True,
            },
            mtime_ns=2,
        )
        _add_design_asset(
            st4,
            tmp_path,
            "run_rcpt_a",
            {
                "template_family": "g5_rcpt",
                "solve_receipt_id": "rcpt_C",
                "params": {"w": 1.0},
                "cost": 1.0,
                "s11_max_db": -20.0,
                "outcome": {"s11_db_max_in_band": -20.0},
                "fidelity_tier": "helm",
            },
            mtime_ns=3,
        )
        _add_design_asset(
            st4,
            tmp_path,
            "run_rcpt_b",
            {
                "template_family": "g5_rcpt",
                "observation_id": "rcpt_C",
                "params": {"w": 1.1},
                "cost": 1.0,
                "s11_max_db": -20.0,
                "outcome": {"s11_db_max_in_band": -20.0},
                "fidelity_tier": "helm",
            },
            mtime_ns=4,
        )
        st4.commit()

        t_sha = build_spec_targets(st4, "g5_xsrc")
        assert t_sha["n_artifacts"] == 2 and t_sha["n_independent_observations"] == 1
        d_sha = derive_prior_bounds(enrich_pack_metrics(st4, prior_pack(st4, "g5_xsrc")))
        assert d_sha["stats"]["n_artifacts"] == 2 and d_sha["stats"]["n_independent_observations"] == 1
        d_rcpt = derive_prior_bounds(enrich_pack_metrics(st4, prior_pack(st4, "g5_rcpt")))
        assert d_rcpt["stats"]["n_artifacts"] == 2 and d_rcpt["stats"]["n_independent_observations"] == 1
    finally:
        st4.close()

    # 5. P0 §3.3 kind="substrate" compat filter + NDA SQL LIMIT masking
    st5 = Store.open(tmp_path / "aud5.sqlite3")
    try:
        st5.upsert_root("pub", "pub", "pub", False, {})
        st5.upsert_root("nda", "nda", "nda", True, {})
        _add_design_asset(
            st5,
            tmp_path,
            "sub_ro",
            {"name": "RO4350B", "er": 3.66},
            kind="substrate",
            title="RO4350B",
        )
        _add_design_asset(
            st5,
            tmp_path,
            "sub_fr4",
            {"name": "FR4", "template_family": "bpf"},
            kind="substrate",
            title="FR4",
        )
        _add_design_asset(
            st5,
            tmp_path,
            "pub_stk",
            {
                "template_family": "bpf",
                "substrate": {"name": "RO4350B", "er": 3.66},
                "band_ghz": [6.5, 7.5],
                "layers": [{"name": "L1", "thickness_mm": 0.035}],
            },
            kind="pcb_stackup",
            title="Public RO4350B stackup",
        )
        # Insert 65 newer NDA stackup rows that would have masked pub_stk with SQL LIMIT 50.
        for i in range(65):
            fid = file_id_for("nda", f"nda_stk_{i}.json")
            st5.upsert_file(
                FileRecord(
                    path=None,
                    rel_path=f"nda_stk_{i}.json",
                    name=f"nda_stk_{i}.json",
                    ext="json",
                    size=10,
                    mtime_ns=1000 + i,
                    content_sha256=f"nda_sha_{i}",
                    root_id="nda",
                    root_path=tmp_path,
                )
            )
            st5.replace_assets(
                fid,
                [
                    AssetDraft(
                        kind="pcb_stackup",
                        title=f"NDA stackup {i}",
                        locator=f"nda_{i}",
                        text=f"nda_{i}",
                        fields={
                            "template_family": "bpf",
                            "substrate": {"name": f"NDA_MAT_{i}", "er": 9.9},
                            "band_ghz": [6.5, 7.5],
                            "layers": [{"name": "L1", "thickness_mm": 0.035}],
                        },
                        level=Level.PARSED,
                        method="test_v34",
                    )
                ],
                content_sha256=f"nda_sha_{i}",
                connector_id="test_v34",
                connector_version="1",
            )
        st5.commit()

        seed5 = build_survey_and_schematic_seed(
            st5, "bpf", band_ghz=[6.5, 7.5], substrate="RO4350B"
        )
        sub_names = [s["name"] for s in seed5["substrate_candidates"]]
        assert sub_names == ["RO4350B"]
        assert len(seed5["stackup_candidates"]) == 1
        assert seed5["stackup_candidates"][0]["title"] == "Public RO4350B stackup"
    finally:
        st5.close()

    # 6. P1 dimensionless case-collision key-order invariance
    pi_a = compute_buckingham_pi_vector({"w_mm": 1.2, "W_MM": 2.4}, f0_ghz=5.0, er=3.66, h_mm=0.508)
    pi_b = compute_buckingham_pi_vector({"W_MM": 2.4, "w_mm": 1.2}, f0_ghz=5.0, er=3.66, h_mm=0.508)
    assert pi_a == pi_b

    # 7. P1 digitize_image_multitrace top-level flags (check source contract without requiring Pillow)
    import inspect

    from design_kb.analyzers import plot_digitizer as pd_mod

    mt_src = inspect.getsource(pd_mod.digitize_image_multitrace)
    assert '"reconstructed_magnitude_only": True' in mt_src
    assert '"phase_reconstructed": False' in mt_src
    assert '"signoff_eligible": False' in mt_src


# ---------------------------------------------------------------------------
# Wave 4B Finding A2 (P1): .rfpack.zip credibility_states seven-state fidelity
# ---------------------------------------------------------------------------


def test_wave4b_rfpack_credibility_states_seven_state_fidelity(tmp_path: Path) -> None:
    from design_kb.connectors.rfauto_helm import _parse_rfpack_archive
    from design_kb.family_exchange import inspect_rfpack

    # 1. Counterexample: forensics_clean=True MUST NOT override credibility_states.physics_verified=False.
    partial_pack = tmp_path / "partial_mask.rfpack.zip"
    _make_rfpack_bundle(
        partial_pack,
        _SAMPLE_S2P,
        template="wilkinson_partial",
        contract_report={
            "overall_status": "PASS",
            "forensics_clean": True,
            "metadata": {
                "credibility_states": {
                    "physics_verified": False,
                    "evidence_complete": False,
                    "spec_satisfied": None,
                    "signoff_eligible": False,
                    "blocking_reasons": ["partial_measured_mask"],
                }
            },
        },
    )
    info = inspect_rfpack(partial_pack)
    assert info["physics_verified"] is False
    assert info["evidence_complete"] is False
    assert info["spec_satisfied"] is None
    assert info["signoff_eligible"] is False
    assert info["overall_status"] == "PASS"
    assert info["blocking_reasons"] == ["partial_measured_mask"]

    with zipfile.ZipFile(partial_pack, "r") as zf:
        summary, drafts = _parse_rfpack_archive(zf, partial_pack.name)
    assert summary["physics_verified"] is False
    audit = drafts[0].fields["contract_audit"]
    assert audit["physics_verified"] is False
    assert audit["evidence_complete"] is False
    assert audit["spec_satisfied"] is None
    assert audit["signoff_eligible"] is False
    assert audit["overall_status"] == "PASS"
    assert audit["blocking_reasons"] == ["partial_measured_mask"]

    # 2. Physics-verified spec-FAIL case preserves seven-state separation.
    spec_fail_pack = tmp_path / "spec_fail.rfpack.zip"
    _make_rfpack_bundle(
        spec_fail_pack,
        _SAMPLE_S2P,
        template="coupled_filter_spec_fail",
        contract_report={
            "overall_status": "FAIL",
            "exit_code": 1,
            "forensics_clean": True,
            "metadata": {
                "credibility_states": {
                    "schema_version": "1.0",
                    "execution_success": True,
                    "evidence_complete": True,
                    "physics_verified": True,
                    "spec_satisfied": False,
                    "eligible_for_ranking": True,
                    "signoff_eligible": False,
                    "blocking_reasons": ["spec_failed"],
                }
            },
        },
    )
    sf_info = inspect_rfpack(spec_fail_pack)
    assert sf_info["physics_verified"] is True
    assert sf_info["spec_satisfied"] is False
    assert sf_info["evidence_complete"] is True
    assert sf_info["signoff_eligible"] is False
    assert sf_info["overall_status"] == "FAIL"
    assert sf_info["blocking_reasons"] == ["spec_failed"]
    with zipfile.ZipFile(spec_fail_pack, "r") as zf:
        _, sf_drafts = _parse_rfpack_archive(zf, spec_fail_pack.name)
    sf_audit = sf_drafts[0].fields["contract_audit"]
    assert sf_audit["physics_verified"] is True
    assert sf_audit["spec_satisfied"] is False
    assert sf_audit["evidence_complete"] is True
    assert sf_audit["signoff_eligible"] is False
    assert sf_audit["overall_status"] == "FAIL"
    assert sf_audit["blocking_reasons"] == ["spec_failed"]

    # 3. Absent credibility_states with overall_status=OUT_OF_SCOPE must NOT fall back to forensics_clean.
    oos_pack = tmp_path / "oos_overall.rfpack.zip"
    _make_rfpack_bundle(
        oos_pack,
        _SAMPLE_S2P,
        contract_report={"overall_status": "OUT_OF_SCOPE", "forensics_clean": True},
    )
    oos_info = inspect_rfpack(oos_pack)
    assert oos_info["physics_verified"] is None
    assert oos_info["overall_status"] == "OUT_OF_SCOPE"

    # 4. Absent credibility_states with core forensics passivity/reciprocity OUT_OF_SCOPE must NOT fall back.
    core_oos_pack = tmp_path / "core_oos.rfpack.zip"
    _make_rfpack_bundle(
        core_oos_pack,
        _SAMPLE_S2P,
        contract_report={
            "overall_status": "PASS",
            "forensics_clean": True,
            "results": [
                {"rule_id": "checks.forensics.passivity", "status": "OUT_OF_SCOPE"},
            ],
        },
    )
    assert inspect_rfpack(core_oos_pack)["physics_verified"] is None

    # 5. Absent credibility_states with only intergrid_passivity OUT_OF_SCOPE stays backward-compatible.
    ig_oos_pack = tmp_path / "intergrid_oos.rfpack.zip"
    _make_rfpack_bundle(
        ig_oos_pack,
        _SAMPLE_S2P,
        contract_report={
            "overall_status": "PASS",
            "forensics_clean": True,
            "results": [
                {"rule_id": "checks.forensics.passivity", "status": "PASS"},
                {"rule_id": "checks.forensics.intergrid_passivity", "status": "OUT_OF_SCOPE"},
            ],
        },
    )
    assert inspect_rfpack(ig_oos_pack)["physics_verified"] is True

    # 6. Present credibility_states without boolean physics_verified must NOT fall back to forensics_clean.
    cred_partial_pack = tmp_path / "cred_missing_pv.rfpack.zip"
    _make_rfpack_bundle(
        cred_partial_pack,
        _SAMPLE_S2P,
        contract_report={
            "overall_status": "PASS",
            "forensics_clean": True,
            "metadata": {
                "credibility_states": {
                    "evidence_complete": False,
                    "signoff_eligible": False,
                    "blocking_reasons": ["missing_evidence"],
                }
            },
        },
    )
    cp_info = inspect_rfpack(cred_partial_pack)
    assert cp_info["physics_verified"] is None
    assert cp_info["evidence_complete"] is False
    assert cp_info["signoff_eligible"] is False
    assert cp_info["blocking_reasons"] == ["missing_evidence"]

    # 7. Legacy report without credibility_states or OUT_OF_SCOPE stays backward-compatible.
    legacy_pack = tmp_path / "legacy.rfpack.zip"
    _make_rfpack_bundle(
        legacy_pack,
        _SAMPLE_S2P,
        contract_report={"overall_status": "PASS", "forensics_clean": True, "root_causes": []},
    )
    leg_info = inspect_rfpack(legacy_pack)
    assert leg_info["physics_verified"] is True
    assert leg_info["spec_satisfied"] is None
    assert leg_info["evidence_complete"] is None
    assert leg_info["signoff_eligible"] is None
    assert leg_info["overall_status"] == "PASS"
    assert leg_info["blocking_reasons"] == []

    # 8. Downstream import_rfpack persists contract_verified=0 (not 1) for partial-mask bundle.
    st = Store.open(":memory:")
    try:
        imp = import_rfpack(st, partial_pack)
        row = st.conn.execute(
            "SELECT contract_verified FROM design_facets WHERE asset_id = ?",
            (str(imp["asset_id"]),),
        ).fetchone()
        assert row is not None and row[0] == 0
    finally:
        st.close()


def test_wave4b_audit_4b_malformed_cred_legacy_details_and_contract_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import design_kb.contract_bridge as bridge
    from design_kb.family_exchange import inspect_rfpack

    # Bug 1a: malformed non-dict metadata.credibility_states must NOT fall back to forensics_clean=True.
    for idx, bad_cred in enumerate((["not", "a", "dict"], "bad", 123)):
        pack = tmp_path / f"malformed_cred_{idx}.rfpack.zip"
        _make_rfpack_bundle(
            pack,
            _SAMPLE_S2P,
            template=f"bad_cred_{idx}",
            contract_report={
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": bad_cred},
            },
        )
        info = inspect_rfpack(pack)
        assert info["physics_verified"] is None
        st = Store.open(":memory:")
        try:
            imp = import_rfpack(st, pack)
            row = st.conn.execute(
                "SELECT contract_verified FROM design_facets WHERE asset_id = ?",
                (str(imp["asset_id"]),),
            ).fetchone()
            assert row is not None and row[0] is None
        finally:
            st.close()

    # Bug 1b: legacy report without credibility_states whose details signal partial/ignored mask.
    for idx, details in enumerate(
        (
            {"partial_necessary_condition_only": True},
            {"full_passivity_proven": False},
            {"measured_mask_ignored": "expected 2D mask"},
        )
    ):
        pack = tmp_path / f"legacy_partial_{idx}.rfpack.zip"
        _make_rfpack_bundle(
            pack,
            _SAMPLE_S2P,
            template=f"legacy_partial_{idx}",
            contract_report={
                "overall_status": "PASS",
                "forensics_clean": True,
                "results": [
                    {
                        "rule_id": "checks.forensics.passivity",
                        "status": "PASS",
                        "details": details,
                    }
                ],
            },
        )
        info = inspect_rfpack(pack)
        assert info["physics_verified"] is None
        st = Store.open(":memory:")
        try:
            imp = import_rfpack(st, pack)
            row = st.conn.execute(
                "SELECT contract_verified FROM design_facets WHERE asset_id = ?",
                (str(imp["asset_id"]),),
            ).fetchone()
            assert row is not None and row[0] is None
        finally:
            st.close()

    # Bug 2a: contract_bridge._extract_summary honors credibility_states and OUT_OF_SCOPE.
    partial_rep = {
        "overall_status": "OUT_OF_SCOPE",
        "forensics_clean": True,
        "metadata": {
            "credibility_states": {
                "physics_verified": False,
                "evidence_complete": False,
                "spec_satisfied": None,
                "signoff_eligible": False,
                "blocking_reasons": ["partial_measured_mask"],
            }
        },
        "results": [
            {
                "rule_id": "checks.forensics.passivity",
                "status": "PASS",
                "details": {"partial_necessary_condition_only": True, "full_passivity_proven": False},
            }
        ],
    }
    s_partial = bridge._extract_summary(partial_rep)
    assert s_partial["physics_verified"] is False
    assert s_partial["evidence_complete"] is False
    assert s_partial["spec_satisfied"] is None
    assert s_partial["signoff_eligible"] is False
    assert s_partial["overall_status"] == "OUT_OF_SCOPE"
    assert s_partial["blocking_reasons"] == ["partial_measured_mask"]

    s_oos = bridge._extract_summary({"overall_status": "OUT_OF_SCOPE", "forensics_clean": True})
    assert s_oos["physics_verified"] is None
    assert s_oos["overall_status"] == "OUT_OF_SCOPE"

    s_bad_cred = bridge._extract_summary(
        {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": "oops"}}
    )
    assert s_bad_cred["physics_verified"] is None

    # Bug 2b: audit_rfpack honors credibility_states and blocks stale payload physics_verified.
    fake_pack = tmp_path / "cli_audit.rfpack.zip"
    _make_rfpack_bundle(fake_pack, _SAMPLE_S2P)
    monkeypatch.setattr(
        bridge,
        "_run_contract_cli_json",
        lambda *a, **kw: {
            "available": True,
            "exit_code": 1,
            "payload": {
                "ok": True,
                "physics_verified": True,
                "overall_status": "PASS",
                "contract_report": partial_rep,
            },
        },
    )
    res = bridge.audit_rfpack(fake_pack)
    assert res["physics_verified"] is False
    assert res["evidence_complete"] is False
    assert res["spec_satisfied"] is None
    assert res["signoff_eligible"] is False
    assert res["overall_status"] == "OUT_OF_SCOPE"
    assert res["blocking_reasons"] == ["partial_measured_mask"]

    monkeypatch.setattr(
        bridge,
        "_run_contract_cli_json",
        lambda *a, **kw: {
            "available": True,
            "exit_code": 0,
            "payload": {
                "ok": True,
                "physics_verified": True,
                "overall_status": "PASS",
                "contract_report": {
                    "overall_status": "PASS",
                    "forensics_clean": True,
                    "metadata": {"credibility_states": ["bad"]},
                },
            },
        },
    )
    assert bridge.audit_rfpack(fake_pack)["physics_verified"] is None
