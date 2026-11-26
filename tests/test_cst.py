from __future__ import annotations

from pathlib import Path

from design_kb.connectors import default_registry
from design_kb.connectors.cst import CstConnector
from design_kb.connectors.netlist import NetlistConnector
from design_kb.contracts import ExtractContext, FileRecord, Level


def _ctx(path: Path, root: Path) -> ExtractContext:
    rec = FileRecord(
        path=path,
        rel_path=path.relative_to(root).as_posix(),
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=path.stat().st_size,
        mtime_ns=path.stat().st_mtime_ns,
        content_sha256="0" * 64,
        root_id="test",
        root_path=root,
    )
    return ExtractContext(rec, work_dir=root / ".work", derived_dir=root / ".derived", settings={})


def test_mod_conflict_routes_spice_to_netlist_and_cst_to_cst(tmp_path: Path) -> None:
    spice_mod = tmp_path / "diode.mod"
    spice_mod.write_text("* 1N4148 SPICE model\n.model D1N4148 D(Is=2.52e-9 Rs=0.568)\n", encoding="utf-8")

    cst_text_mod = tmp_path / "patch_history.mod"
    cst_text_mod.write_text(
        "'#Language \"WWB-COM\"\nWith Material\n  .Name \"Rogers RO4350B\"\nEnd With\n"
        "With Brick\n  .Component \"patch_layer\"\nEnd With\n",
        encoding="utf-8",
    )

    cst_bin_mod = tmp_path / "model3d.mod"
    cst_bin_mod.write_bytes(b"CSTBIN\x00\x01\x02\x03")

    reg = default_registry()
    assert isinstance(reg.resolve("mod", spice_mod), NetlistConnector)
    assert isinstance(reg.resolve("mod", cst_text_mod), CstConnector)
    assert isinstance(reg.resolve("mod", cst_bin_mod), CstConnector)


def test_cst_par_mcs_and_binary_project_registration(tmp_path: Path) -> None:
    par = tmp_path / "antenna.par"
    par.write_text("f0 = 2.4 ' center freq\npatch_len = 32.1\n", encoding="utf-8")

    mcs = tmp_path / "build.mcs"
    mcs.write_text(
        "StoreParameter(\"arm_len\", \"20.5\")\n"
        "Solver.FrequencyRange \"2.0\", \"3.0\"\n"
        "With Material\n  .Name \"Copper (annealed)\"\nEnd With\n"
        "With Port\n  .Name \"port1\"\nEnd With\n",
        encoding="utf-8",
    )

    cst = tmp_path / "divider.cst"
    cst.write_bytes(b"CSTPROJECT\x00\x00")
    (tmp_path / "divider" / "Model").mkdir(parents=True)
    (tmp_path / "divider" / "Result").mkdir(parents=True)

    conn = CstConnector()
    (par_asset,) = list(conn.extract(_ctx(par, tmp_path)))
    assert par_asset.kind == "cst_model" and par_asset.level == Level.PARSED
    assert par_asset.fields["params"] == {"f0": "2.4", "patch_len": "32.1"}

    (mcs_asset,) = list(conn.extract(_ctx(mcs, tmp_path)))
    assert mcs_asset.kind == "cst_model" and mcs_asset.level == Level.PARSED
    assert mcs_asset.fields["materials"] == ["Copper (annealed)"]
    assert mcs_asset.fields["ports"] == ["port1"]
    assert mcs_asset.fields["freq_range"] == ["2.0", "3.0"]
    assert mcs_asset.fields["params"] == {"arm_len": "20.5"}

    (cst_asset,) = list(conn.extract(_ctx(cst, tmp_path)))
    assert cst_asset.kind == "em_project" and cst_asset.level == Level.CATALOG
    assert cst_asset.fields["runtime_required"] is True
    assert cst_asset.fields["sibling_folders"] == ["Model", "Result"]
