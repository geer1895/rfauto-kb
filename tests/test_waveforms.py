from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

from design_kb import waveforms
from design_kb.contracts import AssetDraft
from design_kb.store import Store
from design_kb.waveforms import (
    DEFAULT_BINS,
    decode_f32,
    encode_f32,
    extract_waveform_signature,
    index_waveform_from_touchstone,
    search_by_curve,
    search_by_mask,
    store_signature,
)


def _add_asset(store: Store, file_id: str, kind: str, title: str, text: str = "") -> str:
    ids = store.replace_assets(
        file_id,
        [AssetDraft(kind=kind, title=title, text=text or title)],
        content_sha256=f"sha-{file_id}",
        connector_id="test",
        connector_version="1",
    )
    return ids[0]


def test_encode_decode_f32_roundtrip() -> None:
    vals = [-35.25, -10.5, 0.0, 1.234567, -0.000125]
    blob = encode_f32(vals)
    assert blob is not None
    assert len(blob) == len(vals) * 4
    decoded = decode_f32(blob)
    assert decoded is not None
    for orig, got in zip(vals, decoded, strict=True):
        assert math.isclose(orig, got, rel_tol=1e-6, abs_tol=1e-6)

    assert encode_f32(None) is None
    assert encode_f32([]) is None
    assert decode_f32(None) is None
    assert decode_f32(b"") is None
    assert decode_f32(b"123") is None


def test_extract_signature_resampling_and_meta() -> None:
    freqs_hz = [1e9, 2e9, 3e9, 4e9, 5e9]
    s11_db = [-4.0, -12.0, -24.0, -12.0, -4.0]
    s21_db = [-8.0, -2.0, -0.5, -2.0, -8.0]
    phase = [0.0, -0.5, -1.0, -1.5, -2.0]

    sig = extract_waveform_signature(
        freqs_hz,
        s11_db=s11_db,
        s21_db=s21_db,
        s11_phase_rad=phase,
        n_ports=2,
        n_bins=9,
    )
    assert sig is not None
    assert sig["n_ports"] == 2
    assert math.isclose(sig["f_min_ghz"], 1.0)
    assert math.isclose(sig["f_max_ghz"], 5.0)
    assert sig["n_points"] == 5
    assert sig["n_bins"] == 9
    assert len(sig["s11_db"]) == 9
    assert len(sig["s21_db"]) == 9
    assert len(sig["s11_phase_rad"]) == 9
    # Midpoint at 3 GHz (index 4) hits the exact notch/peak.
    assert math.isclose(sig["s11_db"][4], -24.0, abs_tol=1e-6)
    assert math.isclose(sig["s21_db"][4], -0.5, abs_tol=1e-6)
    # Half-step at 1.5 GHz (index 1) linearly interpolates in complex (re, im) domain.
    m0, p0 = 10.0 ** (-4.0 / 20.0), 0.0
    m1, p1 = 10.0 ** (-12.0 / 20.0), -0.5
    re_mid = 0.5 * (m0 * math.cos(p0) + m1 * math.cos(p1))
    im_mid = 0.5 * (m0 * math.sin(p0) + m1 * math.sin(p1))
    expected_s11_mid = 20.0 * math.log10(math.hypot(re_mid, im_mid))
    assert math.isclose(sig["s11_db"][1], expected_s11_mid, abs_tol=1e-5)

    meta = sig["meta"]
    assert meta["s11_min_db"] == -24.0
    assert meta["s11_min_freq_ghz"] == 3.0
    # Crossings of -10 dB: 1.75 GHz to 4.25 GHz -> 2.5 GHz bandwidth.
    assert math.isclose(meta["s11_bw_10db_ghz"], 2.5, abs_tol=1e-5)
    assert meta["s21_max_db"] == -0.5
    assert meta["s21_min_db"] == -8.0
    assert meta["derived"] is True
    assert meta["derived_method"] == "linear_resample_float32"


def test_extract_signature_robustness() -> None:
    # Unsorted frequencies and duplicate frequency points are sorted and averaged.
    sig = extract_waveform_signature(
        [3e9, 1e9, 2e9, 2e9],
        s11_db=[-5.0, -5.0, -18.0, -22.0],
        n_bins=5,
    )
    assert sig is not None
    assert sig["f_min_ghz"] == 1.0
    assert sig["f_max_ghz"] == 3.0
    assert sig["n_points"] == 3
    expected_dup_db = 10.0 * math.log10(0.5 * (10.0 ** (-18.0 / 10.0) + 10.0 ** (-22.0 / 10.0)))
    assert math.isclose(sig["s11_db"][2], expected_dup_db, abs_tol=1e-5)

    # NaN / Inf values are skipped cleanly when enough finite points remain.
    sig_nan = extract_waveform_signature(
        [1e9, math.nan, 2e9, 3e9],
        s11_db=[-5.0, -10.0, math.inf, -15.0],
        n_bins=3,
    )
    assert sig_nan is not None
    assert sig_nan["n_points"] == 2
    expected_nan_mid = 10.0 * math.log10(0.5 * (10.0 ** (-5.0 / 10.0) + 10.0 ** (-15.0 / 10.0)))
    assert math.isclose(sig_nan["s11_db"][1], expected_nan_mid, abs_tol=1e-5)

    # Too few points, all non-finite, flat frequency, or mismatched lengths -> None.
    assert extract_waveform_signature([1e9], s11_db=[-10.0]) is None
    assert extract_waveform_signature([1e9, 2e9], s11_db=[math.nan, math.inf]) is None
    assert extract_waveform_signature([2e9, 2e9], s11_db=[-10.0, -12.0]) is None
    assert extract_waveform_signature([1e9, 2e9], s11_db=[-10.0]) is None
    assert extract_waveform_signature([1e9, 2e9]) is None
    assert extract_waveform_signature([1e9, 2e9], s11_db=[-10.0, -12.0], n_bins=1) is None


def test_store_signature_and_search_by_mask(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    freqs = [1e9, 2e9, 3e9, 4e9, 5e9]

    # Strong match: S11 <= -18 dB, S21 >= -1 dB in 2..4 GHz
    sig_great = extract_waveform_signature(
        freqs,
        s11_db=[-10.0, -18.0, -25.0, -18.0, -10.0],
        s21_db=[-3.0, -1.0, -0.4, -1.0, -3.0],
        n_ports=2,
        n_bins=DEFAULT_BINS,
    )
    # Tight pass: S11 <= -11 dB, S21 >= -1.8 dB in 2..4 GHz
    sig_ok = extract_waveform_signature(
        freqs,
        s11_db=[-6.0, -11.0, -14.0, -11.0, -6.0],
        s21_db=[-4.0, -1.8, -1.2, -1.8, -4.0],
        n_ports=2,
    )
    # Violates S11 mask by 4 dB (worst -6 vs -10)
    sig_bad_small = extract_waveform_signature(
        freqs,
        s11_db=[-3.0, -6.0, -12.0, -6.0, -3.0],
        s21_db=[-4.0, -1.5, -1.0, -1.5, -4.0],
        n_ports=2,
    )
    # Violates S11 mask by 7 dB (worst -3 vs -10)
    sig_bad_big = extract_waveform_signature(
        freqs,
        s11_db=[-2.0, -3.0, -5.0, -3.0, -2.0],
        s21_db=[-5.0, -3.0, -2.0, -3.0, -5.0],
        n_ports=2,
    )
    # 1-port curve (should be excluded by n_ports=2 filter)
    sig_1p = extract_waveform_signature(
        freqs,
        s11_db=[-20.0, -25.0, -30.0, -25.0, -20.0],
        n_ports=1,
    )
    # Non-overlapping band
    sig_far = extract_waveform_signature(
        [10e9, 12e9, 14e9],
        s11_db=[-20.0, -30.0, -20.0],
        s21_db=[-0.5, -0.2, -0.5],
        n_ports=2,
    )

    assert all(s is not None for s in (sig_great, sig_ok, sig_bad_small, sig_bad_big, sig_1p, sig_far))
    store_signature(store, "great", sig_great)
    store_signature(store, "ok", sig_ok)
    store_signature(store, "bad_small", sig_bad_small)
    store_signature(store, "bad_big", sig_bad_big)
    store_signature(store, "one_port", sig_1p)
    store_signature(store, "far", sig_far)

    hits = search_by_mask(
        store,
        f_min_ghz=2.0,
        f_max_ghz=4.0,
        s11_max_db=-10.0,
        s21_min_db=-2.0,
        n_ports=2,
    )
    assert [h["asset_id"] for h in hits] == ["great", "ok", "bad_small", "bad_big"]
    assert hits[0]["satisfied"] is True
    assert hits[0]["violation_db"] == 0.0
    assert hits[0]["margin_db"] > hits[1]["margin_db"] > 0.0
    assert hits[2]["satisfied"] is False
    assert math.isclose(hits[2]["violation_db"], 4.0, abs_tol=0.05)
    assert hits[3]["violation_db"] > hits[2]["violation_db"]
    assert all(h["derived"] is True for h in hits)

    # Updating existing signature overwrites cleanly.
    store_signature(store, "bad_big", sig_great)
    hits_updated = search_by_mask(
        store, f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-10.0, n_ports=2
    )
    by_id = {h["asset_id"]: h for h in hits_updated}
    assert by_id["bad_big"]["satisfied"] is True

    # Port filter isolates 1-port curves.
    hits_1p = search_by_mask(
        store, f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-10.0, n_ports=1
    )
    assert [h["asset_id"] for h in hits_1p] == ["one_port"]


def test_search_by_curve_similar_and_diagnose(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    freqs = [1e9, 2e9, 3e9, 4e9, 5e9]

    # Empty library returns [].
    assert search_by_curve(store, freqs, s11_db=[-5.0, -10.0, -20.0, -10.0, -5.0]) == []

    sp_exact = _add_asset(store, "f-exact", "s_param", "exact curve")
    sp_close = _add_asset(store, "f-close", "s_param", "close curve")
    sp_far = _add_asset(store, "f-far", "s_param", "far curve")
    run_id = _add_asset(store, "f-run", "design_run", "run fixed notch shift")
    rule_id = _add_asset(store, "f-rule", "rule", "widen coupling gap")
    em_id = _add_asset(store, "f-em", "em_project", "patch_v2.aedt")
    note_id = store.add_note(
        "Shifting feed inset by +0.3 mm restored -20 dB return loss",
        [(run_id, "restored -20 dB")],
        origin="person",
    )

    store.set_edges([
        (sp_exact, run_id, "derived_from", 1.0, "test"),
        (run_id, rule_id, "triggered_rule", 1.0, "test"),
        (run_id, em_id, "measured_by", 1.0, "test"),
        (f"note:{note_id}", run_id, "supported_by", 1.0, "test"),
    ])

    q_s11 = [-4.0, -12.0, -24.0, -12.0, -4.0]
    q_s21 = [-6.0, -1.5, -0.5, -1.5, -6.0]
    store_signature(
        store,
        sp_exact,
        extract_waveform_signature(freqs, s11_db=q_s11, s21_db=q_s21, n_ports=2),
    )
    store_signature(
        store,
        sp_close,
        extract_waveform_signature(
            freqs,
            s11_db=[v + 2.0 for v in q_s11],
            s21_db=[v - 0.5 for v in q_s21],
            n_ports=2,
        ),
    )
    store_signature(
        store,
        sp_far,
        extract_waveform_signature(
            freqs,
            s11_db=[-1.0, -1.5, -2.0, -1.5, -1.0],
            s21_db=[-20.0, -25.0, -30.0, -25.0, -20.0],
            n_ports=2,
        ),
    )

    similar = search_by_curve(store, freqs, s11_db=q_s11, s21_db=q_s21, kind="similar")
    assert [h["asset_id"] for h in similar] == [sp_exact, sp_close, sp_far]
    assert math.isclose(similar[0]["score"], 1.0, abs_tol=1e-4)
    assert math.isclose(similar[0]["rmse_db"], 0.0, abs_tol=1e-3)
    assert similar[0]["score"] > similar[1]["score"] > similar[2]["score"]
    assert "related_hints" not in similar[0]

    diagnosed = search_by_curve(store, freqs, s11_db=q_s11, s21_db=q_s21, kind="diagnose")
    assert diagnosed[0]["asset_id"] == sp_exact
    hint_kinds = {h["kind"] for h in diagnosed[0]["related_hints"]}
    assert {"design_run", "rule", "em_project", "design_note"}.issubset(hint_kinds)
    hint_ids = {h["id"] for h in diagnosed[0]["related_hints"]}
    assert run_id in hint_ids
    assert rule_id in hint_ids
    assert em_id in hint_ids
    assert f"note:{note_id}" in hint_ids

    # Non-overlapping query band returns [].
    no_overlap = search_by_curve(store, [20e9, 25e9, 30e9], s11_db=[-5.0, -10.0, -5.0])
    assert no_overlap == []

    with pytest.raises(ValueError, match="unsupported search kind"):
        search_by_curve(store, freqs, s11_db=q_s11, kind="bogus")


def test_index_waveform_from_touchstone_formats(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")

    # 2-port Touchstone 1.0 DB format
    s2p_db = tmp_path / "filter_db.s2p"
    s2p_db.write_text(
        "! synthetic 2-port DB\n"
        "# GHz S DB R 50\n"
        "1.0  -5.0 10.0   -8.0 -20.0   -8.0 -20.0   -5.0 10.0\n"
        "2.0 -20.0 -5.0   -0.5 -60.0   -0.5 -60.0  -20.0 -5.0\n"
        "3.0  -6.0 -30.0  -7.0 -100.0  -7.0 -100.0  -6.0 -30.0\n",
        encoding="utf-8",
    )
    assert index_waveform_from_touchstone(store, "ts-db", s2p_db, n_bins=5) is True

    # 2-port Touchstone 1.0 MA format
    s2p_ma = tmp_path / "filter_ma.s2p"
    s2p_ma.write_text(
        "# MHz S MA R 50\n"
        "1000 0.5 0  0.5 0  0.5 0  0.5 0\n"
        "2000 0.1 -45  0.9 -90  0.9 -90  0.1 -45\n"
        "3000 0.5 -90  0.5 -180  0.5 -180  0.5 -90\n",
        encoding="utf-8",
    )
    assert index_waveform_from_touchstone(store, "ts-ma", s2p_ma, n_bins=5) is True

    # 1-port Touchstone 1.0 RI format
    s1p_ri = tmp_path / "ant.s1p"
    s1p_ri.write_text(
        "# GHz S RI R 50\n"
        "2.0 0.5 0.0\n"
        "2.4 0.1 0.0\n"
        "2.8 0.0 0.5\n",
        encoding="utf-8",
    )
    assert index_waveform_from_touchstone(store, "ts-ri", s1p_ri, n_bins=5) is True

    # 2-port Touchstone 2.0 DB format
    s2p_v2 = tmp_path / "v2.s2p"
    s2p_v2.write_text(
        "[Version] 2.0\n"
        "# GHz S DB R 50\n"
        "[Number of Ports] 2\n"
        "[Network Data]\n"
        "1.0  -4.0 0.0  -6.0 0.0  -6.0 0.0  -4.0 0.0\n"
        "2.0 -18.0 0.0  -0.6 0.0  -0.6 0.0 -18.0 0.0\n"
        "3.0  -4.0 0.0  -6.0 0.0  -6.0 0.0  -4.0 0.0\n",
        encoding="utf-8",
    )
    assert index_waveform_from_touchstone(store, "ts-v2", s2p_v2, n_bins=5) is True

    # Non-S-parameter file is rejected cleanly.
    z2p = tmp_path / "imp.s2p"
    z2p.write_text(
        "# GHz Z RI R 50\n"
        "1.0 50 0 0 0 0 0 50 0\n"
        "2.0 50 0 0 0 0 0 50 0\n",
        encoding="utf-8",
    )
    assert index_waveform_from_touchstone(store, "ts-z", z2p) is False
    assert index_waveform_from_touchstone(store, "missing", tmp_path / "nope.s2p") is False

    hits = search_by_mask(store, f_min_ghz=1.5, f_max_ghz=2.5, s11_max_db=-10.0, n_ports=2)
    assert {h["asset_id"] for h in hits} == {"ts-db", "ts-ma", "ts-v2"}
    hits_1p = search_by_mask(store, f_min_ghz=2.2, f_max_ghz=2.6, s11_max_db=-10.0, n_ports=1)
    assert [h["asset_id"] for h in hits_1p] == ["ts-ri"]


def test_pure_stdlib_without_numpy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    assert waveforms._get_numpy() is None

    freqs = [1e9, 2e9, 3e9, 4e9]
    s11 = [-5.0, -15.0, -25.0, -5.0]
    s21 = [-4.0, -1.0, -0.5, -4.0]
    sig = extract_waveform_signature(freqs, s11_db=s11, s21_db=s21, n_bins=7)
    assert sig is not None
    assert len(sig["s11_db"]) == 7

    store = Store.open(tmp_path / "stdlib.sqlite3")
    store_signature(store, "w1", sig)

    mask_hits = search_by_mask(store, f_min_ghz=2.0, f_max_ghz=3.0, s11_max_db=-10.0, s21_min_db=-2.0)
    assert len(mask_hits) == 1
    assert mask_hits[0]["satisfied"] is True

    curve_hits = search_by_curve(store, freqs, s11_db=s11, s21_db=s21, kind="similar")
    assert len(curve_hits) == 1
    assert math.isclose(curve_hits[0]["score"], 1.0, abs_tol=1e-4)


def test_wave8b_unwrap_complex_dedup_no_extrap_coverage_and_run_bundle(tmp_path: Path) -> None:
    # 1. Pure-Python unwrap_phase removes 2*pi wrap discontinuity.
    wrapped = [2.8, 3.0, -3.0, -2.8]
    unwrapped = waveforms.unwrap_phase(wrapped)
    assert all(b > a for a, b in zip(unwrapped, unwrapped[1:], strict=False))
    assert math.isclose(unwrapped[2] - unwrapped[1], 2.0 * math.pi - 6.0, abs_tol=1e-9)

    # 2. Complex duplicate averaging cancels opposite-phase equal-magnitude samples.
    sig_cancel = extract_waveform_signature(
        [1e9, 2e9, 2e9, 3e9],
        s11_db=[-6.0, 0.0, 0.0, -6.0],
        s11_phase_rad=[0.0, 0.0, math.pi, 0.0],
        n_bins=5,
    )
    assert sig_cancel is not None
    assert sig_cancel["s11_db"][2] < -100.0

    # 3. Phase resampling never interpolates across wrapped [-pi, pi] jump.
    sig_ph = extract_waveform_signature(
        [1e9, 2e9],
        s11_db=[-10.0, -10.0],
        s11_phase_rad=[3.0, -3.0],
        n_bins=3,
    )
    assert sig_ph is not None
    assert math.isclose(sig_ph["s11_phase_rad"][1], 3.0 + 0.5 * (2.0 * math.pi - 6.0), abs_tol=1e-5)

    # 4. Non-overlapping s11 and s21 ranges stay NaN outside their own band (no edge clamping).
    sig_disjoint = extract_waveform_signature(
        [1e9, 2e9, 3e9, 4e9],
        s11_db=[-20.0, -20.0, math.nan, math.nan],
        s21_db=[math.nan, math.nan, -1.0, -1.0],
        n_bins=4,
    )
    assert sig_disjoint is not None
    assert math.isfinite(sig_disjoint["s11_db"][0]) and math.isnan(sig_disjoint["s11_db"][-1])
    assert math.isnan(sig_disjoint["s21_db"][0]) and math.isfinite(sig_disjoint["s21_db"][-1])

    # 5. search_by_mask enforces coverage_ratio >= min_coverage.
    store = Store.open(tmp_path / "cov.sqlite3")
    store_signature(store, "partial", sig_disjoint)
    hits_strict = search_by_mask(
        store, f_min_ghz=1.0, f_max_ghz=4.0, s11_max_db=-10.0, min_coverage=0.8
    )
    assert len(hits_strict) == 1
    assert hits_strict[0]["coverage_ratio"] < 0.8
    assert hits_strict[0]["satisfied"] is False
    hits_loose = search_by_mask(
        store, f_min_ghz=1.0, f_max_ghz=4.0, s11_max_db=-10.0, min_coverage=0.3
    )
    assert hits_loose[0]["satisfied"] is True

    # 6. rebuild_waveform_signatures recovers rfauto_run meta.json s_param assets and blocks traversal.
    root = tmp_path / "runs"
    (root / "r1" / "results").mkdir(parents=True)
    ts_file = root / "r1" / "results" / "params.s2p"
    ts_file.write_text(
        "! HFSS 2025.1 export\n"
        "! Date: 2026-01-01\n"
        "# GHz S MA R 50.000000\n"
        "2.0 0.1 0 0.9 -45 0.9 -45 0.1 0\n"
        "3.0 0.1 0 0.9 -90 0.9 -90 0.1 0\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside.s2p"
    outside.write_text(
        "# GHz S DB R 50\n1.0 -20 0 -1 0 -1 0 -20 0\n2.0 -20 0 -1 0 -1 0 -20 0\n",
        encoding="utf-8",
    )
    from design_kb.contracts import FileRecord

    store.upsert_root("runs", "runs", str(root), False, {})
    meta_path = root / "r1" / "meta.json"
    meta_path.write_text("{}", encoding="utf-8")
    stat = meta_path.stat()
    fid = store.upsert_file(
        FileRecord(
            path=meta_path,
            rel_path="r1/meta.json",
            name="meta.json",
            ext="json",
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            content_sha256="a" * 64,
            root_id="runs",
            root_path=root,
        )
    )
    store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="s_param",
                title="bundled s2p",
                locator="s_param:results/params.s2p",
                fields={"file": "results/params.s2p"},
            ),
            AssetDraft(
                kind="s_param",
                title="escape attempt",
                locator="s_param:../../outside.s2p",
                fields={"file": "../../outside.s2p"},
            ),
        ],
        content_sha256="a" * 64,
        connector_id="test",
        connector_version="1",
    )
    # 7. Partial-port CSV (re_S12/im_S12) and array CSV (dB(S(1,1))) parse cleanly.
    p_s12 = tmp_path / "partial_s12.csv"
    p_s12.write_text(
        "freq_hz,re_S12,im_S12\n1e9,0.7,0.1\n2e9,0.8,0.0\n", encoding="utf-8"
    )
    assert waveforms.index_waveform_from_csv(store, "csv-s12", p_s12, n_bins=4) is True
    p_arr = tmp_path / "array_hfss.csv"
    p_arr.write_text(
        "Freq [GHz],dB(S(1,1)),dB(S(2,1))\n2.0,-15.0,-1.0\n3.0,-22.0,-0.8\n", encoding="utf-8"
    )
    assert waveforms.index_waveform_from_csv(store, "csv-arr", p_arr, n_bins=4) is True
    stats = waveforms.rebuild_waveform_signatures(store, n_bins=8)
    assert stats["scanned"] == 2
    assert stats["indexed"] == 1
    assert stats["skipped"] == 1

    # Verify waveform_features was populated best-effort via Touchstone, CSV, and rebuild paths.
    from design_kb.waveform_features import get_waveform_features

    feat_csv = get_waveform_features(store, "csv-arr")
    assert feat_csv is not None
    assert feat_csv["derived"] is True
    assert feat_csv["not_a_solver_result"] is True
    assert feat_csv["f_res_ghz"] == pytest.approx(3.0, abs=1e-5)
    feat_cnt = store.conn.execute("SELECT COUNT(*) FROM waveform_features").fetchone()[0]
    assert feat_cnt >= 3
    store.close()
