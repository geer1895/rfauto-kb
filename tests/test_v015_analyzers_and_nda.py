"""Wave 4.2 regression suite: design_kb.analyzers plugin slot, 6 RF analyzers, and NDA isolation."""

from __future__ import annotations

import json
import math
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.analyzers import (
    BUILTIN_ANALYZERS,
    ENTRY_POINT_GROUP,
    AnalyzerPlugin,
    AnalyzerRegistry,
    analyzer_registry,
    build_analyzer_registry,
    build_failure_radar,
    build_fidelity_bias_profile,
    build_worked_case,
    check_candidate_risk,
    compare_parts,
    digitize_smith_points,
    digitize_svg_plot,
    distill_run_logs,
    export_digitized_touchstone,
    search_buckingham_pi_analogs,
    search_dimensionless_analogs,
)
from design_kb.analyzers.registry import load_entry_points
from design_kb.cli import app
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parents[1]
_NOW = "2026-12-28T00:00:00+00:00"
_NDA_TOKEN = "SUPERSECRET_NDA_9941"
_NDA_FILENAME = "secret_project_nda9941.md"
_NDA_SVG_NAME = "secret_curve_nda9941.svg"
_BANNED_FLAT_FILES = (
    "datasheet_compare.py",
    "dimensionless.py",
    "failure_radar.py",
    "fidelity_bias.py",
    "plot_digitizer.py",
    "rational_fingerprint.py",
    "worked_case.py",
)

_SYNTH_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100" width="200" height="100">
  <rect x="0" y="0" width="200" height="100" fill="white" stroke="black" stroke-width="1"/>
  <polyline fill="none" stroke="blue" stroke-width="2"
    points="0,25 50,25 100,75 150,25 200,25"/>
</svg>"""


def _insert_asset(
    store: Store,
    *,
    root_id: str,
    file_id: str,
    rel_path: str,
    asset_id: str,
    kind: str,
    title: str,
    text: str = "",
    fields: dict[str, Any] | None = None,
) -> None:
    ext = Path(rel_path).suffix.lstrip(".").lower() or "md"
    store.conn.execute(
        "INSERT OR IGNORE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'ok', ?)",
        (file_id, root_id, rel_path, Path(rel_path).name, ext, len(text), 1, _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO assets "
        "(asset_id, kind, title, text, fields_json, tags_json, level, method, created_at) "
        "VALUES (?, ?, ?, ?, ?, '[]', 2, 'synth', ?)",
        (asset_id, kind, title, text, json.dumps(fields or {}, ensure_ascii=False), _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (file_id, asset_id),
    )


def _insert_facet(
    store: Store,
    *,
    asset_id: str,
    kind: str = "eval_point",
    template: str = "wilkinson_power_divider",
    run_id: str = "run_pub",
    band: str = "2.4GHz",
    substrate: str = "RO4350B",
    er: float = 3.66,
    h_mm: float = 0.508,
    f_min: float = 2.2,
    f_max: float = 2.6,
    s11_max_db: float | None = -16.0,
    s11_min_db: float | None = -24.0,
    s21_min_db: float | None = -3.4,
    feasible: int = 1,
    cost: float | None = 0.2,
    solver: str = "hfss",
    fidelity_tier: str = "hfss",
    real_solver: int = 1,
    status: str = "PASS",
    contract_verified: int = 1,
    n_ports: int = 3,
    params: dict[str, Any] | None = None,
) -> None:
    store.conn.execute(
        "INSERT INTO design_facets ("
        "asset_id, kind, template, run_id, band, substrate, er, h_mm, "
        "f_min_ghz, f_max_ghz, s11_max_db, s11_min_db, s21_min_db, "
        "feasible, cost, solver, fidelity_tier, real_solver, status, "
        "contract_verified, n_ports, params_json, dimensionless_json, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?)",
        (
            asset_id, kind, template, run_id, band, substrate, er, h_mm,
            f_min, f_max, s11_max_db, s11_min_db, s21_min_db,
            feasible, cost, solver, fidelity_tier, real_solver, status,
            contract_verified, n_ports, json.dumps(params or {}), _NOW,
        ),
    )


def _seed_mixed_library(tmp_path: Path) -> tuple[Path, Path, Path, Store]:
    home = tmp_path / "lib"
    pub_dir = tmp_path / "pub_root"
    nda_dir = tmp_path / "nda_root"
    home.mkdir()
    pub_dir.mkdir()
    nda_dir.mkdir()
    (pub_dir / "pub_curve.svg").write_text(_SYNTH_SVG, encoding="utf-8")
    (nda_dir / _NDA_SVG_NAME).write_text(_SYNTH_SVG, encoding="utf-8")
    (nda_dir / _NDA_FILENAME).write_text(f"secret {_NDA_TOKEN}\n", encoding="utf-8")

    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", str(pub_dir), nda=False, options={})
    store.upsert_root("r_nda", "secret_nda", str(nda_dir), nda=True, options={})

    # Public fidelity_bias + worked_case + dimensionless data (run_pub)
    for idx, (tier, s11, s21, cost, fres, arm) in enumerate([
        ("openems", -14.0, -3.5, 0.45, 2.38, 18.2),
        ("openems", -15.0, -3.4, 0.40, 2.40, 18.0),
        ("helm", -15.5, -3.3, 0.32, 2.42, 17.8),
        ("helm", -16.0, -3.2, 0.28, 2.43, 17.7),
        ("hfss", -17.0, -3.1, 0.22, 2.45, 17.5),
        ("hfss", -18.0, -3.0, 0.18, 2.46, 17.4),
    ]):
        aid = f"pub_pt_{idx}"
        _insert_asset(
            store,
            root_id="r_pub",
            file_id=f"f_pub_{idx}",
            rel_path=f"runs/pub_{idx}.json",
            asset_id=aid,
            kind="eval_point",
            title=f"Public wilkinson {tier} point {idx}",
            text=f"cost: {cost}\narm_len_mm: {arm}",
            fields={"cost": cost, "f_res_ghz": fres, "run_id": "run_pub", "template": "wilkinson_power_divider"},
        )
        _insert_facet(
            store,
            asset_id=aid,
            run_id="run_pub",
            s11_max_db=s11,
            s11_min_db=s11 - 6.0,
            s21_min_db=s21,
            feasible=1,
            cost=cost,
            solver=tier,
            fidelity_tier=tier,
            params={"arm_len_mm": arm, "line_w_mm": 1.15},
        )
        store.conn.execute(
            "INSERT INTO waveform_features (asset_id, f_res_ghz, s11_min_db, n_ports, updated_at) "
            "VALUES (?, ?, ?, 3, ?)",
            (aid, fres, s11 - 6.0, _NOW),
        )

    # Public failing point + rule for failure_radar
    _insert_asset(
        store,
        root_id="r_pub",
        file_id="f_pub_fail",
        rel_path="runs/fail_0.json",
        asset_id="pub_fail_0",
        kind="eval_point",
        title="Public failed wilkinson",
        text="impedance mismatch and poor return loss",
        fields={"failure_reason": "impedance mismatch poor return loss", "cost": 9.9},
    )
    _insert_facet(
        store,
        asset_id="pub_fail_0",
        run_id="run_pub",
        s11_max_db=-4.0,
        s11_min_db=-6.0,
        s21_min_db=-5.0,
        feasible=0,
        cost=9.9,
        solver="hfss",
        fidelity_tier="hfss",
        status="FAIL",
        params={"arm_len_mm": 22.0, "line_w_mm": 0.65},
    )
    _insert_asset(
        store,
        root_id="r_pub",
        file_id="f_pub_rule",
        rel_path="rules/rl_rule.md",
        asset_id="pub_rule_0",
        kind="rule",
        title="Return loss matching rule for wilkinson_power_divider",
        text="Keep quarter-wave arm impedance at 70.7 ohm to avoid poor return loss mismatch.",
        fields={
            "id": "R-MATCH-01",
            "category": "matching",
            "applicable_models": ["wilkinson_power_divider"],
            "description": "Avoid return loss degradation via quarter-wave matching.",
        },
    )
    _insert_asset(
        store,
        root_id="r_pub",
        file_id="f_pub_sens",
        rel_path="sens/wilk.json",
        asset_id="pub_sens_0",
        kind="sensitivity_ranking",
        title="Wilkinson sensitivity ranking",
        text="arm_len_mm dominates f_res_ghz",
        fields={
            "template": "wilkinson_power_divider",
            "method": "elasticity",
            "target_quantity": "f_res_ghz",
            "ranking": [{"param": "arm_len_mm", "elasticity": -0.92}],
        },
    )

    # Public datasheet assets (RO4350B + FR4, with conflict on FR4 Dk)
    _insert_asset(
        store,
        root_id="r_pub",
        file_id="f_pub_ro",
        rel_path="ds/ro4350b.md",
        asset_id="pub_ds_ro",
        kind="datasheet",
        title="RO4350B Laminate Datasheet",
        text="Part Number: RO4350B\nDk = 3.66\nDf = 0.0037\nthickness = 20 mil",
        fields={"substrate": "RO4350B", "dk": 3.66, "df": 0.0037},
    )
    _insert_asset(
        store,
        root_id="r_pub",
        file_id="f_pub_fr4_a",
        rel_path="ds/fr4_a.md",
        asset_id="pub_ds_fr4_a",
        kind="datasheet",
        title="FR4 Vendor A",
        text="Part Number: FR4\nDk = 4.2\nDf = 0.020",
        fields={"substrate": "FR4", "dk": 4.2},
    )
    _insert_asset(
        store,
        root_id="r_pub",
        file_id="f_pub_fr4_b",
        rel_path="ds/fr4_b.md",
        asset_id="pub_ds_fr4_b",
        kind="datasheet",
        title="FR4 Vendor B",
        text="Part Number: FR4\nDk = 4.8",
        fields={"substrate": "FR4", "dk": 4.8},
    )

    # Public approved note
    store.conn.execute(
        "INSERT INTO design_notes "
        "(note_id, scope_template, scope_band, claim, status, origin, valid_at, created_at, updated_at) "
        "VALUES ('note_pub_1', 'wilkinson_power_divider', '2.4GHz', 'Public note safe to show', 'approved', 'human', ?, ?, ?)",
        (_NOW, _NOW, _NOW),
    )
    store.conn.execute(
        "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) VALUES ('note_pub_1', 0, 'pub_pt_0', 'cost: 0.45')"
    )

    # ---- NDA ASSETS (MUST NEVER LEAK ANYWHERE) ----
    _insert_asset(
        store,
        root_id="r_nda",
        file_id="f_nda_pt",
        rel_path=_NDA_FILENAME,
        asset_id="nda_pt_0",
        kind="eval_point",
        title=f"NDA secret wilkinson {_NDA_TOKEN}",
        text=f"SECRET {_NDA_TOKEN} impedance mismatch",
        fields={"cost": 0.001, "f_res_ghz": 9.99, "substrate": "RO4350B", "dk": 9.99, "failure_reason": _NDA_TOKEN},
    )
    _insert_facet(
        store,
        asset_id="nda_pt_0",
        run_id="run_pub",  # intentionally share run_id with public run!
        s11_max_db=-1.0,
        s11_min_db=-2.0,
        s21_min_db=-20.0,
        feasible=0,
        cost=0.001,
        solver="hfss",
        fidelity_tier="hfss",
        status="FAIL",
        params={"arm_len_mm": 99.9, "line_w_mm": 9.9},
    )
    store.conn.execute(
        "INSERT INTO waveform_features (asset_id, f_res_ghz, s11_min_db, n_ports, updated_at) "
        "VALUES ('nda_pt_0', 9.99, -2.0, 3, ?)",
        (_NOW,),
    )
    _insert_asset(
        store,
        root_id="r_nda",
        file_id="f_nda_ds",
        rel_path="secret_ro4350b_nda9941.md",
        asset_id="nda_ds_0",
        kind="datasheet",
        title=f"RO4350B {_NDA_TOKEN}",
        text=f"Part Number: RO4350B\nDk = 9.88\nsecret {_NDA_TOKEN}",
        fields={"substrate": "RO4350B", "dk": 9.88},
    )
    store.conn.execute(
        "INSERT INTO design_notes "
        "(note_id, scope_template, scope_band, claim, status, origin, valid_at, created_at, updated_at) "
        f"VALUES ('note_nda_1', 'wilkinson_power_divider', '2.4GHz', 'NDA claim {_NDA_TOKEN}', 'approved', 'human', ?, ?, ?)",
        (_NOW, _NOW, _NOW),
    )
    store.conn.execute(
        "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) "
        f"VALUES ('note_nda_1', 0, 'nda_pt_0', '{_NDA_TOKEN}')"
    )
    store.conn.commit()
    return home, pub_dir, nda_dir, store


def _assert_no_nda_leak(payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    for forbidden in (
        _NDA_TOKEN,
        _NDA_FILENAME,
        _NDA_SVG_NAME,
        "nda_pt_0",
        "nda_ds_0",
        "note_nda_1",
        "secret_ro4350b_nda9941",
        "9.88",
        "9.99",
        "99.9",
        "0.001",
    ):
        assert forbidden not in text, f"NDA leak detected ({forbidden!r}) in payload: {text[:500]}"


def test_version_schema_deps_and_no_banned_flat_paths() -> None:
    assert __version__ == "0.16.0"
    assert SCHEMA_VERSION == 17
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.16.0"
    assert len(parsed["project"]["dependencies"]) == 2
    eps = parsed["project"]["entry-points"]["design_kb.analyzers"]
    expected = {
        "datasheet_compare",
        "dimensionless",
        "failure_radar",
        "fidelity_bias",
        "plot_digitizer",
        "worked_case",
    }
    assert set(eps) == expected
    assert set(analyzer_registry.ids) >= expected
    for name in _BANNED_FLAT_FILES:
        assert not (REPO_ROOT / "src" / "design_kb" / name).exists(), f"banned flat file restored: {name}"


def test_registry_entry_points_monkeypatch_and_error_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeAnalyzer:
        id = "custom_rf_probe"
        version = "0.1"
        optional: tuple[str, ...] = ("definitely_missing_pkg_xyz",)
        summary = "Synthetic third-party analyzer plugin."

        def run(self, store: Store, **kwargs: Any) -> dict[str, Any]:
            return {"echo": kwargs.get("tag", "ok")}

    class _FakeEP:
        def __init__(self, name: str, obj: Any, *, boom: bool = False) -> None:
            self.name = name
            self._obj = obj
            self._boom = boom

        def load(self) -> Any:
            if self._boom:
                raise RuntimeError("simulated broken plugin")
            return self._obj

    fake_plugin = _FakeAnalyzer()
    assert isinstance(fake_plugin, AnalyzerPlugin)
    monkeypatch.setattr(
        "design_kb.analyzers.registry.metadata.entry_points",
        lambda group="": (
            [
                _FakeEP("custom_rf_probe", fake_plugin),
                _FakeEP("broken_ep", None, boom=True),
                _FakeEP("invalid_ep", object()),
                _FakeEP("dup_builtin", BUILTIN_ANALYZERS[0]),
            ]
            if group == ENTRY_POINT_GROUP
            else []
        ),
    )

    loaded = list(load_entry_points(ENTRY_POINT_GROUP))
    reg = build_analyzer_registry(BUILTIN_ANALYZERS, extra=loaded)
    assert "custom_rf_probe" in reg.ids
    meta = next(item for item in reg.catalog() if item["id"] == "custom_rf_probe")
    assert meta["optional_missing"] == ["definitely_missing_pkg_xyz"]

    dup_reg = AnalyzerRegistry()
    dup_reg.register(BUILTIN_ANALYZERS[0])
    with pytest.raises(ValueError, match="duplicate analyzer id"):
        dup_reg.register(BUILTIN_ANALYZERS[0])


def test_all_six_analyzers_synthetic_and_nda_torture(tmp_path: Path) -> None:
    home, pub_dir, nda_dir, store = _seed_mixed_library(tmp_path)
    try:
        # 1. fidelity_bias (median, IQR, shift, zero NDA)
        fb = build_fidelity_bias_profile(store, "wilkinson_power_divider")
        assert fb["derived"] is True and fb["not_a_solver_result"] is True
        assert {"openems", "helm", "hfss"} <= set(fb["tier_summaries"])
        # 3 public hfss points (pub_pt_4, pub_pt_5, pub_fail_0); nda_pt_0 excluded!
        assert fb["tier_summaries"]["hfss"]["count"] == 3
        assert math.isclose(fb["tier_summaries"]["hfss"]["metrics"]["cost"]["median"], 0.22, abs_tol=1e-6)
        assert fb["tier_summaries"]["openems"]["metrics"]["cost"]["iqr"] > 0
        assert any(p["from_tier"] == "openems" and p["to_tier"] == "hfss" for p in fb["pairs"])
        _assert_no_nda_leak(fb)

        # 2. failure_radar + check_candidate_risk
        fr = build_failure_radar(store, template="wilkinson_power_divider")
        assert fr["n_failures_scanned"] == 1  # NDA failure excluded!
        assert fr["n_archetypes"] == 1
        assert fr["archetypes"][0]["linked_rules"]
        _assert_no_nda_leak(fr)

        risk = check_candidate_risk(
            store,
            template="wilkinson_power_divider",
            params={"arm_len_mm": 22.0, "line_w_mm": 0.65},
            waveform_features={"s11_max_db": -5.0},
        )
        assert risk["overall_risk"] in ("moderate", "high")
        _assert_no_nda_leak(risk)

        # 3. datasheet_compare (citation-locked, conflict detection, missing=None, zero NDA)
        dc = compare_parts(store, ["RO4350B", "FR4"], metrics=["dk", "df", "h_mm", "nf_db"])
        assert dc["matrix"]["dk"]["RO4350B"]["value"] == 3.66
        assert math.isclose(dc["matrix"]["h_mm"]["RO4350B"]["value"], 0.508, abs_tol=1e-4)
        assert dc["matrix"]["nf_db"]["RO4350B"] is None
        assert dc["matrix"]["dk"]["FR4"]["conflict"] is True
        assert dc["conflicts"]
        _assert_no_nda_leak(dc)

        # 4. dimensionless (Buckingham-Pi + first_order)
        pi_res = search_buckingham_pi_analogs(
            store,
            template="wilkinson_power_divider",
            target_f0_ghz=4.8,
            target_er=3.66,
            target_h_mm=0.508,
        )
        assert pi_res["returned_count"] >= 1
        assert "arm_len_mm" in pi_res["projected_starting_ranges"]
        assert pi_res["projected_starting_ranges"]["arm_len_mm"]["median_mm"] < 12.0
        _assert_no_nda_leak(pi_res)

        fo_res = search_dimensionless_analogs(
            store,
            template="wilkinson_power_divider",
            target_f0_ghz=4.8,
            target_er=3.66,
            target_h_mm=0.508,
        )
        assert fo_res["returned_count"] >= 1
        _assert_no_nda_leak(fo_res)

        # 5. plot_digitizer (exact SVG, XXE blocked, Smith chart, Touchstone export)
        svg_res = digitize_svg_plot(
            _SYNTH_SVG,
            f_min_ghz=0.0,
            f_max_ghz=10.0,
            y_min_db=-40.0,
            y_max_db=0.0,
            n_points=5,
        )
        assert svg_res["extraction_mode"] == "svg_vector_exact"
        assert svg_res["derived"] is True and svg_res["is_health_verdict"] is False
        # x=0 -> -10 dB, x=50 -> -10 dB, x=100 -> -30 dB, x=150 -> -10 dB, x=200 -> -10 dB
        assert [round(v, 1) for v in svg_res["values_db"]] == [-10.0, -10.0, -30.0, -10.0, -10.0]

        with pytest.raises(ValueError, match="DTD/ENTITY"):
            digitize_svg_plot(
                '<!DOCTYPE svg [<!ENTITY xxe "bad">]><svg/>',
                f_min_ghz=1.0,
                f_max_ghz=2.0,
                y_min_db=-20.0,
                y_max_db=0.0,
            )

        smith = digitize_smith_points(
            [(100.0, 100.0), (250.0, 100.0)],
            center_px=(100.0, 100.0),
            radius_px=100.0,
        )
        assert smith["points"][0]["r_ohm"] == 50.0
        assert smith["points"][1]["outside_unit_circle"] is True
        assert smith["n_outside_unit_circle"] == 1

        s1p_out = export_digitized_touchstone(
            svg_res,
            tmp_path / "digitized.s1p",
            n_ports=1,
            check_hygiene=False,
        )
        assert Path(s1p_out["out_path"]).is_file()
        assert "placeholder_zero_deg_magnitude_only" in Path(s1p_out["out_path"]).read_text(encoding="utf-8")

        # Also verify Pillow raster heuristic when Pillow is installed
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            Image = None  # type: ignore[assignment]
        if Image is not None:
            from design_kb.analyzers.plot_digitizer import digitize_image_plot

            png_path = pub_dir / "synth_raster.png"
            img = Image.new("RGB", (220, 120), (255, 255, 255))
            draw = ImageDraw.Draw(img)
            draw.rectangle([10, 10, 210, 110], outline=(0, 0, 0), width=1)
            draw.line([(12, 35), (60, 35), (110, 85), (160, 35), (208, 35)], fill=(0, 0, 220), width=2)
            img.save(png_path)
            r_res = digitize_image_plot(
                png_path, f_min_ghz=0.0, f_max_ghz=10.0, y_min_db=-40.0, y_max_db=0.0, n_points=11
            )
            assert r_res["extraction_mode"] == "raster_heuristic"
            assert r_res["heuristic_raster"] is True
            assert r_res["derived"] is True and r_res["is_health_verdict"] is False
            assert min(r_res["values_db"]) < -25.0

        # 6. worked_case (kickoff card + deterministic offline run-log distillation)
        wc = build_worked_case(store, "wilkinson_power_divider")
        assert wc["best_examples"] and wc["anti_patterns"]
        assert wc["rules"] and wc["sensitivities"]
        assert len(wc["notes"]) == 1 and wc["notes"][0]["note_id"] == "note_pub_1"
        _assert_no_nda_leak(wc)

        distilled = distill_run_logs(store, template="wilkinson_power_divider")
        assert distilled["runs_scanned"] == 1
        assert distilled["lessons"][0]["status"] == "candidate"
        assert distilled["lessons"][0]["requires_human_review"] is True
        _assert_no_nda_leak(distilled)

        # CLI tests: list + run + NDA SVG rejection
        runner = CliRunner()
        r_list = runner.invoke(app, ["--home", str(home), "analyze", "list", "--json"])
        assert r_list.exit_code == 0, r_list.output
        list_payload = json.loads(r_list.output)
        assert list_payload["count"] >= 6

        for aid, extra in (
            ("fidelity_bias", ["--template", "wilkinson_power_divider"]),
            ("failure_radar", ["--template", "wilkinson_power_divider"]),
            ("datasheet_compare", ["--part", "RO4350B", "--part", "FR4"]),
            ("dimensionless", ["--template", "wilkinson_power_divider", "--f0", "4.8", "--er", "3.66", "--h-mm", "0.508"]),
            ("worked_case", ["--template", "wilkinson_power_divider", "--mode", "card"]),
            ("worked_case", ["--template", "wilkinson_power_divider", "--mode", "distill"]),
            ("plot_digitizer", ["--input", str(pub_dir / "pub_curve.svg"), "--f-min", "0", "--f-max", "10", "--y-min", "-40", "--y-max", "0"]),
        ):
            res = runner.invoke(app, ["--home", str(home), "analyze", "run", aid, *extra, "--json"])
            assert res.exit_code == 0, f"{aid} {extra} failed: {res.output}"
            _assert_no_nda_leak(json.loads(res.output))

        # NDA SVG path must be rejected fail-closed!
        r_nda_svg = runner.invoke(
            app,
            [
                "--home", str(home), "analyze", "run", "plot_digitizer",
                "--input", str(nda_dir / _NDA_SVG_NAME),
                "--f-min", "0", "--f-max", "10", "--y-min", "-40", "--y-max", "0",
                "--json",
            ],
        )
        assert r_nda_svg.exit_code == 1
        _assert_no_nda_leak(r_nda_svg.output)

        # MCP tests: compact stays 7, full is 29, dkb_analyze enforces NDA + read-only!
        store.close()
        srv_c = build_server(home, profile="compact")
        assert {t.name for t in srv_c._tool_manager.list_tools()} == COMPACT_TOOLS
        assert len(COMPACT_TOOLS) == 7

        srv_f = build_server(home, profile="full")
        tools = {t.name: t for t in srv_f._tool_manager.list_tools()}
        assert len(tools) == 29
        analyze_fn = tools["dkb_analyze"].fn

        cat = analyze_fn(analyzer_id="list")
        assert cat["ok"] is True and cat["count"] >= 6

        for aid, p in (
            ("fidelity_bias", {"template": "wilkinson_power_divider"}),
            ("failure_radar", {"template": "wilkinson_power_divider"}),
            ("datasheet_compare", {"parts": ["RO4350B", "FR4"]}),
            ("dimensionless", {"template": "wilkinson_power_divider", "target_f0_ghz": 4.8, "target_er": 3.66, "target_h_mm": 0.508}),
            ("worked_case", {"template": "wilkinson_power_divider", "mode": "card"}),
            ("worked_case", {"template": "wilkinson_power_divider", "mode": "distill"}),
            ("plot_digitizer", {"input_path": str(pub_dir / "pub_curve.svg"), "f_min_ghz": 0.0, "f_max_ghz": 10.0, "y_min_db": -40.0, "y_max_db": 0.0}),
        ):
            out = analyze_fn(analyzer_id=aid, params=p)
            assert out["ok"] is True, f"MCP {aid} failed: {out}"
            _assert_no_nda_leak(out)

        # Reject out_path writes & NDA file paths via MCP
        denied_write = analyze_fn(
            analyzer_id="plot_digitizer",
            params={"svg_text": _SYNTH_SVG, "f_min_ghz": 0, "f_max_ghz": 10, "y_min_db": -40, "y_max_db": 0, "out_path": str(tmp_path / "bad.s1p")},
        )
        assert denied_write["ok"] is False

        denied_nda = analyze_fn(
            analyzer_id="plot_digitizer",
            params={"input_path": str(nda_dir / _NDA_SVG_NAME), "f_min_ghz": 0, "f_max_ghz": 10, "y_min_db": -40, "y_max_db": 0},
        )
        assert denied_nda["ok"] is False
        _assert_no_nda_leak(denied_nda)

        # CRITICAL regression: svg_text must NEVER read arbitrary or NDA filesystem paths
        for bad_svg_text in (
            str(nda_dir / _NDA_SVG_NAME),
            str(nda_dir / _NDA_FILENAME),
            str(tmp_path / "outside_root" / "missing.svg"),
        ):
            r_bypass = analyze_fn(
                analyzer_id="plot_digitizer",
                params={"svg_text": bad_svg_text, "f_min_ghz": 0, "f_max_ghz": 10, "y_min_db": -40, "y_max_db": 0},
            )
            assert r_bypass["ok"] is False, f"svg_text bypass succeeded for {bad_svg_text!r}: {r_bypass}"
            _assert_no_nda_leak(r_bypass)
            assert "missing.svg" not in json.dumps(r_bypass)
            assert "outside_root" not in json.dumps(r_bypass)

        # Direct digitize_svg_plot(..., allow_path=False) also rejects filesystem paths
        with pytest.raises(ValueError, match="inline SVG XML"):
            digitize_svg_plot(
                str(nda_dir / _NDA_SVG_NAME),
                f_min_ghz=0.0,
                f_max_ghz=10.0,
                y_min_db=-40.0,
                y_max_db=0.0,
                allow_path=False,
            )

        # CLI out_path pointing inside NDA root must be rejected fail-closed!
        r_nda_out = runner.invoke(
            app,
            [
                "--home", str(home), "analyze", "run", "plot_digitizer",
                "--input", str(pub_dir / "pub_curve.svg"),
                "--f-min", "0", "--f-max", "10", "--y-min", "-40", "--y-max", "0",
                "--out", str(nda_dir / "leak_out.s1p"),
                "--json",
            ],
        )
        assert r_nda_out.exit_code == 1
        assert not (nda_dir / "leak_out.s1p").exists()
        _assert_no_nda_leak(r_nda_out.output)
    finally:
        store.close()


def test_sql_limit_nda_shadowing_regression(tmp_path: Path) -> None:
    """60 NDA RO4350B assets sorting before 1 public zzz_pub_ds must never shadow it."""
    home = tmp_path / "lib_shadow"
    pub_dir = tmp_path / "pub_shadow"
    nda_dir = tmp_path / "nda_shadow"
    home.mkdir()
    pub_dir.mkdir()
    nda_dir.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r_pub", "pub", str(pub_dir), nda=False, options={})
        store.upsert_root("r_nda", "secret", str(nda_dir), nda=True, options={})
        for i in range(60):
            _insert_asset(
                store,
                root_id="r_nda",
                file_id=f"f_nda_sh_{i:03d}",
                rel_path=f"secret_{i:03d}.md",
                asset_id=f"aaa_nda_{i:03d}",
                kind="datasheet",
                title=f"RO4350B {_NDA_TOKEN} #{i}",
                text=f"Part Number: RO4350B\nDk = 9.88\n{_NDA_TOKEN}",
                fields={"substrate": "RO4350B", "dk": 9.88},
            )
            _insert_asset(
                store,
                root_id="r_nda",
                file_id=f"f_nda_rule_{i:03d}",
                rel_path=f"secret_rule_{i:03d}.md",
                asset_id=f"aaa_nda_rule_{i:03d}",
                kind="rule",
                title=f"RO4350B {_NDA_TOKEN} rule {i}",
                text=f"wilkinson {_NDA_TOKEN}",
                fields={"id": f"NDA-R-{i}", "applicable_models": ["wilkinson_power_divider"]},
            )
        _insert_asset(
            store,
            root_id="r_pub",
            file_id="f_pub_sh",
            rel_path="public_ro.md",
            asset_id="zzz_pub_ds",
            kind="datasheet",
            title="RO4350B Public Laminate",
            text="Part Number: RO4350B\nDk = 3.66\nDf = 0.0037",
            fields={"substrate": "RO4350B", "dk": 3.66, "df": 0.0037},
        )
        _insert_asset(
            store,
            root_id="r_pub",
            file_id="f_pub_rule_sh",
            rel_path="public_rule.md",
            asset_id="zzz_pub_rule",
            kind="rule",
            title="Public wilkinson matching rule",
            text="wilkinson quarter wave matching",
            fields={"id": "PUB-R-1", "applicable_models": ["wilkinson_power_divider"]},
        )
        store.conn.commit()

        dc = compare_parts(store, ["RO4350B"], limit_per_part=10)
        assert dc["coverage"]["RO4350B"]["matched_assets"] >= 1
        assert dc["matrix"]["dk"]["RO4350B"]["value"] == 3.66
        _assert_no_nda_leak(dc)

        wc = build_worked_case(store, "wilkinson_power_divider")
        assert any(r["asset_id"] == "zzz_pub_rule" for r in wc["rules"])
        _assert_no_nda_leak(wc)
    finally:
        store.close()


def test_v0151_adversarial_security_and_math_regressions(tmp_path: Path) -> None:
    """Cover Windows extended-length NDA paths, SVG DoS/BOM, NaN/Inf/bool, and consistency fixes."""
    from design_kb.analyzers.datasheet_compare import compare_digitized_curve
    from design_kb.analyzers.dimensionless import (
        hammerstad_jensen_z0,
        kirschning_jansen_eps_eff,
    )
    from design_kb.analyzers.plot_digitizer import (
        _reject_nda_path,
        export_mag_phase_touchstone,
        search_by_digitized_plot,
    )
    from design_kb.nda import is_path_under, normalize_fs_path, reject_file_uri

    home, pub_dir, nda_dir, store = _seed_mixed_library(tmp_path)
    try:
        nda_svg = nda_dir / _NDA_SVG_NAME
        # 1. Windows extended-length & file:// NDA path bypasses (read + write)
        for bad_path in (
            f"\\\\?\\{nda_svg.resolve()}",
            f"//?/{nda_svg.resolve().as_posix()}",
            f"\\\\.\\{nda_svg.resolve()}",
            f"file:///{nda_svg.resolve().as_posix()}",
        ):
            with pytest.raises(ValueError):
                _reject_nda_path(store, bad_path)

        drive_str = str(nda_svg.resolve())
        if len(drive_str) >= 3 and drive_str[1] == ":":
            drive_let = drive_str[0]
            rel_tail = drive_str[3:]
            rel_posix = rel_tail.replace("\\", "/")
            unc_candidates = [
                f"\\\\?\\UNC\\localhost\\{drive_let}$\\{rel_tail}",
                f"\\\\localhost\\{drive_let}$\\{rel_tail}",
                f"\\\\127.0.0.1\\{drive_let}$\\{rel_tail}",
                f"//localhost/{drive_let}$/{rel_posix}",
                f"//127.0.0.1/{drive_let}$/{rel_posix}",
            ]
            for unc_path in unc_candidates:
                assert is_path_under(unc_path, nda_dir), f"expected UNC under nda: {unc_path}"
                with pytest.raises(ValueError, match="NDA-isolated"):
                    _reject_nda_path(store, unc_path)
            import os

            comp = os.environ.get("COMPUTERNAME", "").strip()
            if comp:
                comp_unc = f"\\\\{comp}\\{drive_let}$\\{rel_tail}"
                assert is_path_under(comp_unc, nda_dir)
                with pytest.raises(ValueError, match="NDA-isolated"):
                    _reject_nda_path(store, comp_unc)

        for globalroot in (
            r"\\?\GLOBALROOT\Device\HarddiskVolume1\secret.svg",
            r"\\.\GLOBALROOT\Device\HarddiskVolume1\secret.svg",
            "//?/globalroot/Device/HarddiskVolume1/secret.svg",
        ):
            with pytest.raises(ValueError, match="GLOBALROOT"):
                _reject_nda_path(store, globalroot)
        assert normalize_fs_path(f"\\\\?\\{nda_dir.resolve()}") == normalize_fs_path(nda_dir)
        with pytest.raises(ValueError, match="file://"):
            reject_file_uri("file:///etc/passwd")

        # CLI write attempt using \\?\ prefix must be rejected fail-closed
        runner = CliRunner()
        ext_out = f"\\\\?\\{(nda_dir / 'ext_pwn.s1p').resolve()}"
        r_ext_out = runner.invoke(
            app,
            [
                "--home", str(home), "analyze", "run", "plot_digitizer",
                "--input", str(pub_dir / "pub_curve.svg"),
                "--f-min", "0", "--f-max", "10", "--y-min", "-40", "--y-max", "0",
                "--out", ext_out, "--json",
            ],
        )
        assert r_ext_out.exit_code == 1
        assert not (nda_dir / "ext_pwn.s1p").exists()

        # 2. SVG deep nesting DoS -> clean ValueError (not RecursionError) + UTF-8 BOM + malformed path
        deep_svg = "<svg xmlns='http://www.w3.org/2000/svg'>" + "<g>" * 200 + "<path d='M 0 0 L 1 1'/>" + "</g>" * 200 + "</svg>"
        with pytest.raises(ValueError, match="nesting depth"):
            digitize_svg_plot(deep_svg, f_min_ghz=0.0, f_max_ghz=10.0, y_min_db=-40.0, y_max_db=0.0)

        bom_svg = "\ufeff" + _SYNTH_SVG
        bom_res = digitize_svg_plot(bom_svg, f_min_ghz=0.0, f_max_ghz=10.0, y_min_db=-40.0, y_max_db=0.0, n_points=5)
        assert bom_res["extraction_mode"] == "svg_vector_exact"

        malformed_path_svg = (
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
            "<path d='M 0 50 C 10 20 L 100 50'/>"
            "<polyline points='0,50 100,25'/>"
            "</svg>"
        )
        mp_res = digitize_svg_plot(malformed_path_svg, f_min_ghz=0.0, f_max_ghz=10.0, y_min_db=-40.0, y_max_db=0.0, n_points=5)
        assert mp_res["n_points"] == 5

        with pytest.raises(ValueError, match="n_points"):
            digitize_svg_plot(_SYNTH_SVG, f_min_ghz=0.0, f_max_ghz=10.0, y_min_db=-40.0, y_max_db=0.0, n_points=True)  # type: ignore[arg-type]

        # 3. datasheet_compare: tradeoff_matrix == matrix + bool/NaN guard in compare_digitized_curve
        _insert_asset(
            store,
            root_id="r_pub",
            file_id="f_pub_tm_conflict",
            rel_path="ds/tm_conflict.md",
            asset_id="aaa_pub_tm_text",
            kind="datasheet",
            title="RO4350T Laminate",
            text="Part Number: RO4350T\nDk = 3.48",
            fields={},
        )
        _insert_asset(
            store,
            root_id="r_pub",
            file_id="f_pub_tm_field",
            rel_path="ds/tm_field.md",
            asset_id="zzz_pub_tm_field",
            kind="datasheet",
            title="RO4350T Field Sheet",
            text="Part Number: RO4350T",
            fields={"substrate": "RO4350T", "dk": 3.66},
        )
        store.conn.commit()
        dc_tm = compare_parts(store, ["RO4350T"], metrics=["dk"])
        tm_row = next(item for item in dc_tm["tradeoff_matrix"] if item["part"] == "RO4350T")
        assert dc_tm["matrix"]["dk"]["RO4350T"]["value"] == 3.66
        assert tm_row["dk"] == dc_tm["matrix"]["dk"]["RO4350T"]["value"]

        cmp_dig = compare_digitized_curve(
            store,
            "RO4350B",
            {"param": "S11", "freqs_ghz": [True, 2.0, float("nan"), 3.0], "values_db": [float("nan"), -10.0, float("inf"), -20.0]},
        )
        json.dumps(cmp_dig, allow_nan=False)
        assert cmp_dig["digitized_summary"]["f_min_ghz"] == 2.0
        assert cmp_dig["digitized_summary"]["min_db"] == -20.0

        # 4. Touchstone exports & search_by_digitized_plot reject NaN/Inf/bool/partial 2-port
        with pytest.raises(ValueError):
            export_digitized_touchstone(
                {"freqs_ghz": [1.0, 2.0], "values_db": [-10.0, -12.0]},
                tmp_path / "bad_s21.s2p",
                n_ports=2,
                s21_curve={"freqs_ghz": [1.0, 2.0], "values_db": [float("nan"), -1.0]},
                check_hygiene=False,
            )
        with pytest.raises(ValueError):
            export_mag_phase_touchstone([1.0, 2.0], [-10.0, -12.0], [0.0, -90.0], tmp_path / "half.s2p", s21_mag_db=[-1.0, -1.0])
        with pytest.raises(ValueError):
            export_mag_phase_touchstone([1.0, 2.0], [float("nan"), -12.0], [0.0, -90.0], tmp_path / "nan.s1p")
        with pytest.raises(ValueError):
            search_by_digitized_plot(store, {"freqs_ghz": [1.0, 2.0], "values_db": [-10.0, float("inf")]})

        # 5. dimensionless extreme values + invalid target_h_mm / target_w_mm
        z0_tiny = hammerstad_jensen_z0(1e-200, 3.66)
        assert math.isfinite(z0_tiny) and z0_tiny > 0.0
        eps_huge = kirschning_jansen_eps_eff(1.0, 3.66, 1e200, 1e100)
        assert math.isfinite(eps_huge) and math.isclose(eps_huge, 3.66, rel_tol=1e-6)
        with pytest.raises(ValueError, match="target_h_mm"):
            search_buckingham_pi_analogs(store, target_f0_ghz=2.4, target_er=3.66, target_h_mm=-0.5)
        with pytest.raises(ValueError, match="target_w_mm"):
            search_buckingham_pi_analogs(store, target_f0_ghz=2.4, target_er=3.66, target_w_mm=float("nan"))

        # 6. worked_case negative slicing, Inf/NaN guard, and solver='fake' filtering
        _insert_asset(
            store,
            root_id="r_pub",
            file_id="f_fake_solver",
            rel_path="runs/fake_solver.json",
            asset_id="pub_fake_solver_0",
            kind="eval_point",
            title="Fake solver row",
            text="fake solver",
            fields={},
        )
        _insert_facet(
            store,
            asset_id="pub_fake_solver_0",
            template="wilkinson_power_divider",
            run_id="run_fake_only",
            feasible=0,
            cost=float("inf"),
            solver="fake",
            fidelity_tier="other",
            real_solver=0,
            status="FAIL",
        )
        store.conn.commit()

        wc_neg = build_worked_case(store, "wilkinson_power_divider", max_examples=-1, max_anti_patterns=-1)
        assert wc_neg["best_examples"] == []
        assert wc_neg["anti_patterns"] == []
        json.dumps(wc_neg, allow_nan=False)

        fr_clean = build_failure_radar(store, template="wilkinson_power_divider", allow_fake=False)
        assert "pub_fake_solver_0" not in json.dumps(fr_clean)
        dist_clean = distill_run_logs(store, template="wilkinson_power_divider", allow_fake=False)
        assert "run_fake_only" not in json.dumps(dist_clean)
        json.dumps(dist_clean, allow_nan=False)

        # 7. CLI strict JSON & --param / --params-json rejection of NaN/Infinity
        r_nan_kv = runner.invoke(
            app,
            ["--home", str(home), "analyze", "run", "failure_radar", "--mode", "check", "--template", "wilkinson_power_divider", "--param", "arm_len_mm=nan"],
        )
        assert r_nan_kv.exit_code == 2
        r_nan_json = runner.invoke(
            app,
            ["--home", str(home), "analyze", "run", "failure_radar", "--params-json", '{"max_clusters": NaN}'],
        )
        assert r_nan_json.exit_code == 2

        # 8. MCP dkb_analyze handles BOM inline SVG & empty root path safely
        store.conn.execute("INSERT OR IGNORE INTO roots (id, name, path, nda, options_json) VALUES ('r_empty', 'empty_nda', '', 1, '{}')")
        store.conn.commit()
        store.close()
        srv_f = build_server(home, profile="full")
        analyze_fn = {t.name: t for t in srv_f._tool_manager.list_tools()}["dkb_analyze"].fn
        mcp_bom = analyze_fn(
            analyzer_id="plot_digitizer",
            params={"svg_text": bom_svg, "f_min_ghz": 0.0, "f_max_ghz": 10.0, "y_min_db": -40.0, "y_max_db": 0.0, "n_points": 5},
        )
        assert mcp_bom["ok"] is True
        mcp_bool = analyze_fn(
            analyzer_id="dimensionless",
            params={"target_f0_ghz": True, "target_er": 3.66},
        )
        assert mcp_bool["ok"] is False
    finally:
        store.close()


def test_s8_nda_local_hostnames_cache_keys_on_env_and_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """S-8: _local_hostnames() must never leak stale cached hostnames across overrides."""
    from design_kb import nda

    nda.clear_local_hostnames_cache()
    monkeypatch.setenv("COMPUTERNAME", "HOST-ALPHA")
    monkeypatch.setattr(nda.socket, "gethostname", lambda: "alpha-box.local")
    monkeypatch.setattr(nda.socket, "getfqdn", lambda: "alpha-box.internal")
    first = nda._local_hostnames()
    assert "host-alpha" in first
    assert "alpha-box" in first
    assert "alpha-box.internal" in first

    monkeypatch.setenv("COMPUTERNAME", "HOST-BETA")
    monkeypatch.setattr(nda.socket, "gethostname", lambda: "beta-box.local")
    monkeypatch.setattr(nda.socket, "getfqdn", lambda: "beta-box.internal")
    second = nda._local_hostnames()
    assert "host-beta" in second
    assert "beta-box" in second
    assert "host-alpha" not in second

    # Stateful callable returning a new hostname refreshes after explicit clear hook.
    state = {"name": "gamma-1"}
    monkeypatch.setattr(nda.socket, "gethostname", lambda: state["name"])
    assert "gamma-1" in nda._local_hostnames()
    state["name"] = "gamma-2"
    nda._local_hostnames.cache_clear()
    assert "gamma-2" in nda._local_hostnames()
    nda.clear_local_hostnames_cache()
