"""Wave 22C tests for evidence-locked auto-dossier and multimodal bench co-diagnosis."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from design_kb.bench_diag import bench_diagnose
from design_kb.contracts import AssetDraft
from design_kb.dossier import _safe_write_files, build_auto_dossier, escape_latex
from design_kb.memory import add_note
from design_kb.store import Store
from design_kb.waveform_features import upsert_waveform_features
from design_kb.waveforms import extract_waveform_signature, store_signature


def _insert_drafts(store: Store, drafts: list[AssetDraft], *, file_id: str = "f1") -> list[str]:
    ids: list[str] = []
    for idx, draft in enumerate(drafts):
        aid = store.add_asset(
            file_id,
            draft,
            connector_id="test",
            connector_version="1.0",
            content_sha256=f"sha-{idx}-{draft.locator}",
        )
        ids.append(aid)
    store.rebuild_design_facets()
    store.commit()
    return ids


def _seed_dossier_store(tmp_path: Path) -> tuple[Store, dict[str, str]]:
    store = Store.open(tmp_path / "dossier.sqlite3")
    drafts = [
        AssetDraft(
            kind="design_run",
            title="wilkinson_run_100%_ok & #1",
            locator="run1",
            text="Real HFSS Wilkinson run 1 passed matching target at 2.4 GHz.",
            fields={
                "run_id": "run_real_1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "cost": 0.25,
                "metrics": {"s11_db_max_in_band": -24.5, "s21_db_min_in_band": -3.12},
                "params": {"arm_len_mm": 18.8, "w_mm": 1.12},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="real_pt_a",
            locator="pt_a",
            text="Real point A balanced S11 and S21.",
            fields={
                "run_id": "run_real_1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "cost": 0.30,
                "metrics": {"s11_db_max_in_band": -28.0, "s21_db_min_in_band": -3.35},
                "params": {"arm_len_mm": 18.9, "w_mm": 1.10},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="fake_pt_should_hide",
            locator="pt_fake",
            text="Synthetic fake eval point that must be excluded by default.",
            fields={
                "run_id": "run_fake_1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "fidelity_tier": "fake",
                "real_solver": False,
                "cost": 0.01,
                "metrics": {"s11_db_max_in_band": -40.0, "s21_db_min_in_band": -3.01},
                "params": {"arm_len_mm": 10.0, "w_mm": 2.5},
            },
        ),
        AssetDraft(
            kind="s_param",
            title="wilkinson_real_s2p",
            locator="sp1",
            text="Touchstone 2-port measurement sweep 1.0 to 4.0 GHz.",
            fields={
                "run_id": "run_real_1",
                "template_family": "wilkinson_power_divider",
                "fidelity_tier": "hfss",
                "n_ports": 2,
            },
        ),
        AssetDraft(
            kind="sensitivity_ranking",
            title="wilkinson sensitivity",
            locator="sens1",
            text="Quarter-wave arm length dominates resonance shift.",
            fields={
                "template": "wilkinson_power_divider",
                "method": "spearman",
                "target_quantity": "s11_max_db",
                "ranking": [
                    {"param": "arm_len_mm", "elasticity": 0.85},
                    {"param": "r_iso_ohm", "elasticity": -0.42},
                ],
            },
        ),
        AssetDraft(
            kind="rule",
            title="Quarter-wave arm resonance shift",
            locator="rule_qw",
            text="If resonance is low, shorten the quarter-wave arm length.",
            fields={
                "id": "R-QW-01",
                "category": "tuning",
                "description": "Shorten quarter-wave arm length to shift f_res upward.",
                "formula": "L = c / (4 * f0 * sqrt(eps_eff))",
                "applicable_models": ["wilkinson_power_divider"],
            },
        ),
    ]
    ids = _insert_drafts(store, drafts)
    aid_map = {
        "run": ids[0],
        "pt_a": ids[1],
        "pt_fake": ids[2],
        "sparam": ids[3],
        "sens": ids[4],
        "rule": ids[5],
    }

    # Link waveform signature & features to sparam asset and connect via edge to run.
    freqs_hz = [1e9 + i * (3e9 / 31) for i in range(32)]
    s11_db = [-3.0 - 22.0 * math.exp(-((f / 1e9 - 2.4) / 0.25) ** 2) for f in freqs_hz]
    s21_db = [-3.1 - 0.15 * abs(f / 1e9 - 2.4) for f in freqs_hz]
    sig = extract_waveform_signature(freqs_hz, s11_db=s11_db, s21_db=s21_db, n_ports=2, n_bins=32)
    assert sig is not None
    store_signature(store, aid_map["sparam"], sig, kind="s_param")
    upsert_waveform_features(
        store,
        aid_map["sparam"],
        {
            "f_res_ghz": 2.402,
            "s11_min_db": -25.1,
            "fbw_10db_pct": 14.2,
            "q_loaded": 7.05,
            "s21_min_db": -3.35,
            "s21_ripple_db": 0.25,
            "tdr_peaks": [],
            "tdr_res_ps": 166.7,
        },
    )
    store.set_edges([(aid_map["run"], aid_map["sparam"], "has_sparam", 1.0, "test")])
    add_note(
        store,
        "Shortening arm_len_mm shifts Wilkinson center frequency upward.",
        [{"asset_id": aid_map["sens"], "quote": "Quarter-wave arm length dominates resonance shift."}],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5 GHz",
        origin="person",
    )
    store.commit()
    return store, aid_map


def test_escape_latex_single_pass():
    raw = r"a\b_c%d&e#f$g{h}i~j^k"
    escaped = escape_latex(raw)
    assert escaped == (
        r"a\textbackslash{}b\_c\%d\&e\#f\$g\{h\}i\textasciitilde{}j\textasciicircum{}k"
    )
    # Ensure backslash braces were not double-escaped.
    assert r"\textbackslash\{\}" not in escaped


def test_build_auto_dossier_full_and_writes_lf(tmp_path: Path):
    store, ids = _seed_dossier_store(tmp_path)
    out_dir = tmp_path / "dossier_out"
    try:
        res = build_auto_dossier(
            store,
            "wilkinson_power_divider",
            out_dir=out_dir,
            include_latex=True,
            include_svg=True,
            allow_fake=False,
        )
    finally:
        store.close()

    assert res["derived"] is True
    assert res["not_a_solver_result"] is True
    assert res["n_points"] == 2  # fake point excluded
    assert res["n_rules"] == 1
    assert res["n_notes"] == 1

    # Citation certificate checks out verbatim against the store.
    cert = res["citation_certificate"]
    assert cert["total"] >= 4
    assert cert["verified"] == cert["total"]
    assert cert["failed"] == 0
    assert cert["all_ok"] is True

    # Markdown sections and [cite: ...] tags
    md = res["markdown"]
    for heading in (
        "## Summary",
        "## Best Operating Points",
        "## Waveform Features",
        "## Sensitivity Ranking",
        "## Active Design Notes",
        "## Troubleshooting Rules",
        "## Provenance / Citations",
    ):
        assert heading in md
    assert f"[cite: {ids['run']}]" in md
    assert f"[cite: {ids['sparam']}]" in md
    assert f"[cite: {ids['sens']}]" in md
    assert f"[cite: {ids['rule']}]" in md
    assert ids["pt_fake"] not in md

    # LaTeX tables properly escaped
    tex = res["latex_tables"]
    assert r"\begin{tabular}" in tex
    assert r"wilkinson\_power\_divider" in tex
    assert r"run\_real\_1" in tex
    assert ids["pt_fake"] not in tex

    # Standalone zero-CDN SVG valid XML, no script or external links
    svg = res["svg_summary"]
    assert svg is not None
    assert "<script" not in svg.lower()
    assert "href=" not in svg.lower()
    assert "@import" not in svg.lower()
    assert "S11 (dB)" in svg
    assert "S21 (dB)" in svg
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")

    # Written files exist and use LF-only line endings
    assert len(res["written_files"]) == 4
    for expected_name in ("dossier.md", "tables.tex", "summary.svg", "certificate.json"):
        fp = out_dir / expected_name
        assert fp.is_file()
        raw_bytes = fp.read_bytes()
        assert b"\r" not in raw_bytes
    cert_disk = json.loads((out_dir / "certificate.json").read_text(encoding="utf-8"))
    assert cert_disk["all_ok"] is True


def test_build_auto_dossier_allow_fake_and_run_filter(tmp_path: Path):
    store, ids = _seed_dossier_store(tmp_path)
    try:
        res_with_fake = build_auto_dossier(
            store,
            "wilkinson_power_divider",
            include_latex=False,
            include_svg=False,
            allow_fake=True,
        )
        res_run = build_auto_dossier(
            store,
            "wilkinson_power_divider",
            run_id="run_real_1",
            include_latex=False,
            include_svg=False,
            allow_fake=True,
        )
    finally:
        store.close()

    assert res_with_fake["n_points"] == 3
    assert ids["pt_fake"] in res_with_fake["markdown"]
    assert res_with_fake["latex_tables"] == ""
    assert res_with_fake["svg_summary"] is None
    assert res_run["n_points"] == 2
    assert ids["pt_fake"] not in res_run["markdown"]
    assert res_run["citation_certificate"]["all_ok"] is True


def test_safe_write_files_rejects_traversal_and_symlink(tmp_path: Path):
    out_dir = tmp_path / "safe_out"
    with pytest.raises(ValueError, match="unsafe output filename"):
        _safe_write_files(out_dir, {"../escape.md": "bad"})

    outside = tmp_path / "outside.md"
    outside.write_text("orig", encoding="utf-8")
    out_dir.mkdir(parents=True, exist_ok=True)
    link_path = out_dir / "dossier.md"
    try:
        link_path.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not permitted on this filesystem")

    with pytest.raises(ValueError, match="symlink"):
        _safe_write_files(out_dir, {"dossier.md": "overwrite"})
    assert outside.read_text(encoding="utf-8") == "orig"


def _write_synthetic_s2p(path: Path) -> None:
    """Create a 2-port Touchstone file with shallow S11 and a phase delay (TDR peak)."""
    lines = [
        "! Synthetic measured S2P with mismatch and reflection peak",
        "# GHZ S RI R 50",
    ]
    n_pts = 41
    tau_s = 120e-12  # 120 ps delay -> clear TDR peak
    for i in range(n_pts):
        f_ghz = 1.0 + i * (4.0 / (n_pts - 1))
        f_hz = f_ghz * 1e9
        # Shallow S11 (~ -6 dB baseline -> gamma ~ 0.5) modulated by delay
        gamma = 0.45
        ang = -2.0 * math.pi * f_hz * tau_s
        s11 = gamma * complex(math.cos(ang), math.sin(ang))
        # S21 with ~2.2 dB ripple
        s21_db = -1.5 - 2.2 * (0.5 + 0.5 * math.sin(2.0 * math.pi * f_ghz))
        s21_mag = 10.0 ** (s21_db / 20.0)
        s21 = s21_mag * complex(math.cos(-0.5 * ang), math.sin(-0.5 * ang))
        s12 = s21
        s22 = s11
        lines.append(
            f"{f_ghz:.4f} {s11.real:.6f} {s11.imag:.6f} {s21.real:.6f} {s21.imag:.6f} "
            f"{s12.real:.6f} {s12.imag:.6f} {s22.real:.6f} {s22.imag:.6f}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _write_synthetic_s1p(path: Path) -> None:
    lines = [
        "! Synthetic 1-port Touchstone with resonance at 2.45 GHz",
        "# GHZ S DB R 50",
    ]
    for i in range(31):
        f_ghz = 2.0 + i * (1.0 / 30)
        s11_db = -2.0 - 14.0 * math.exp(-((f_ghz - 2.45) / 0.08) ** 2)
        lines.append(f"{f_ghz:.4f} {s11_db:.4f} -45.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _write_synthetic_vna_svg(path: Path) -> None:
    # Frame: x in [50, 450], y in [20, 220] representing 1..5 GHz and -40..0 dB
    pts = []
    for i in range(21):
        frac = i / 20
        f_ghz = 1.0 + frac * 4.0
        # Dip around 2.6 GHz down to -8 dB (shallow return loss)
        db = -1.5 - 6.5 * math.exp(-((f_ghz - 2.6) / 0.35) ** 2)
        x = 50.0 + frac * 400.0
        y = 20.0 + ((0.0 - db) / 40.0) * 200.0
        pts.append(f"{x:.2f},{y:.2f}")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 500 260" width="500" height="260">\n'
        '  <rect x="50" y="20" width="400" height="200" fill="none" stroke="#000"/>\n'
        f'  <polyline fill="none" stroke="#00f" stroke-width="2" points="{" ".join(pts)}"/>\n'
        "</svg>\n"
    )
    path.write_text(svg, encoding="utf-8", newline="\n")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_bench_diagnose_multimodal_offline_and_vlm(tmp_path: Path):
    store, _ids = _seed_dossier_store(tmp_path)
    s2p = tmp_path / "bench_meas.s2p"
    s1p = tmp_path / "antenna_dip.s1p"
    vna_svg = tmp_path / "vna_screen_cal.svg"
    photo = tmp_path / "sma_solder_warp.bin"
    _write_synthetic_s2p(s2p)
    _write_synthetic_s1p(s1p)
    _write_synthetic_vna_svg(vna_svg)
    photo.write_bytes(b"FAKEIMAGEDATA" * 4)

    before_hashes = {p: _sha256(p) for p in (s2p, s1p, vna_svg, photo)}

    try:
        # 1. Offline mode (no vision_fn): metadata fallback + S2P TDR + SVG VNA digitization
        res_offline = bench_diagnose(
            store,
            template="wilkinson_power_divider",
            symptom="frequency shift and poor return loss",
            photo_path=photo,
            vna_image_path=vna_svg,
            touchstone_path=s2p,
            plot_bounds={"f_min_ghz": 1.0, "f_max_ghz": 5.0, "y_min_db": -40.0, "y_max_db": 0.0},
        )
        # 2. VLM mode with mocked vision_fn + S1P file
        calls: list[tuple[int, str]] = []

        def fake_vlm(img_bytes: bytes, prompt: str) -> str:
            calls.append((len(img_bytes), prompt))
            return "Cold solder fillet at SMA connector; slight substrate warp near cal plane."

        res_vlm = bench_diagnose(
            store,
            template="wilkinson_power_divider",
            photo_path=photo,
            touchstone_path=s1p,
            vision_fn=fake_vlm,
        )
    finally:
        store.close()

    # Source files strictly untouched
    for p, digest in before_hashes.items():
        assert _sha256(p) == digest

    # Offline result checks
    assert res_offline["derived"] is True
    assert res_offline["not_a_solver_result"] is True
    ts_ev = res_offline["evidence"]["touchstone"]
    assert ts_ev["n_ports"] == 2
    assert ts_ev["s11_min_db"] > -10.0
    assert ts_ev["tdr_peaks"]
    assert abs(ts_ev["tdr_peaks"][0]["delay_ps"] - 120.0) < 25.0

    vna_ev = res_offline["evidence"]["vna_plot"]
    assert vna_ev["source"] == "plot_digitized"
    assert vna_ev["f_res_ghz"] is not None
    assert abs(vna_ev["f_res_ghz"] - 2.6) < 0.25
    assert vna_ev["s11_min_db"] > -10.0

    photo_ev = res_offline["evidence"]["photo"]
    assert photo_ev["source"] == "offline_metadata"
    assert any("SMA" in cue for cue in photo_ev["filename_cues"])
    assert any("solder" in cue.lower() for cue in photo_ev["filename_cues"])
    assert any("warp" in cue.lower() for cue in photo_ev["filename_cues"])

    sources = {item["source"] for item in res_offline["checklist"]}
    assert "touchstone" in sources
    assert "vna_plot" in sources
    assert "photo_metadata" in sources
    assert "kb_rule" in sources
    assert res_offline["checklist"][0]["priority"] == "high"

    # VLM result checks
    assert len(calls) == 1
    assert res_vlm["derived"] is True
    assert res_vlm["not_a_solver_result"] is True
    assert res_vlm["evidence"]["touchstone"]["n_ports"] == 1
    assert abs(res_vlm["evidence"]["touchstone"]["f_res_ghz"] - 2.45) < 0.05
    vis = res_vlm["evidence"]["photo"]["vision"]
    assert vis["source"] == "vision_fn"
    assert "solder fillet inspection" in vis["cues"]
    assert "SMA connector seating" in vis["cues"]
    assert "substrate warpage" in vis["cues"]
    assert any(item["source"] == "photo_vision" for item in res_vlm["checklist"])


def test_bench_diagnose_missing_file_raises(tmp_path: Path):
    store = Store.open(tmp_path / "empty.sqlite3")
    try:
        missing = tmp_path / "does_not_exist.s2p"
        with pytest.raises(FileNotFoundError, match="touchstone"):
            bench_diagnose(store, touchstone_path=missing)
        with pytest.raises(FileNotFoundError, match="photo"):
            bench_diagnose(store, photo_path=tmp_path / "no_photo.png")
        with pytest.raises(FileNotFoundError, match="vna_image"):
            bench_diagnose(store, vna_image_path=tmp_path / "no_vna.svg")
    finally:
        store.close()


def test_pure_core_no_top_level_optional_imports():
    forbidden = {"PIL", "numpy", "scipy", "pandas", "cv2", "torch", "rfauto", "failure_radar"}
    src_root = Path(__file__).resolve().parents[1] / "src" / "design_kb"
    for filename in ("dossier.py", "bench_diag.py"):
        tree = ast.parse((src_root / filename).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top not in forbidden, f"{filename} imports {alias.name} at top level"
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".", 1)[0]
                assert mod not in forbidden, f"{filename} imports from {node.module} at top level"
