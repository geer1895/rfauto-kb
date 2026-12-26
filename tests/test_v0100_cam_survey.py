"""v0.10.0 contract tests for Contract §50 C-100KB-CAM-SURVEY.

Covers:
1. KB-F1: Single-pass IPC-2581 XML deduplication (Ipc2581Connector delegates
   directly to pcb.parse_ipc2581_pcb) + controlled-impedance target extraction
   (z0_ohm, zdiff_ohm, layer, width_mm) projected into design_facets.
2. KB-1: Gerber G02/G03 circular arc (I, J) bounding-box extrema & incremental
   notation tracking, plus %ADD C/R/O aperture widths (mm), %TA.AperFunction,
   and G36/G37 region counts in fields["derived"].
3. Excellon numeric diameter_mm (METRIC/INCH), G85 routed slots, and X2
   TF.FileFunction blind/backdrill spans.
4. ODB++ in-memory streaming of matrix/matrix (<= 64 KB, zero disk unpack) for
   both .tgz and .zip archives.
5. KB-2: bitemporal metric-tagged (metric_tag, unit) numeric conflict bucketing.
6. engineering_assets & datasheet_compare optional foil_type, glass_style,
   solder_mask_er, solder_mask_tan_delta metadata (SCHEMA_VERSION=15 unchanged).
7. prior_export.build_survey_and_schematic_seed(), include_schematic_seed=True,
   and CLI `dkb prior --format schematic-seed`.
8. Hard invariants: version 0.10.0, 87 top-level *.py, SCHEMA_VERSION=15,
   2 core deps, MCP compact 7 / full 56==56==56, zero '全链路' in README_zh.md,
   byte-identical dual-mirror SKILL.md.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import __version__, bitemporal, datasheet_compare, engineering_assets
from design_kb.cli import app
from design_kb.connectors import ipc2581, pcb_exchange
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord, Level
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.prior_export import build_prior_spec, build_survey_and_schematic_seed
from design_kb.store import SCHEMA_VERSION, Store, extract_design_facet, file_id_for

REPO_ROOT = Path(__file__).resolve().parents[1]


def _ctx(path: Path, home: Path) -> ExtractContext:
    st = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        content_sha256="b" * 64,
        root_id="r_cam",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp", home / "derived", {})


# ------------------------------------------------------------------ KB-F1
def test_v0100_ipc2581_single_pass_and_impedance_facets(tmp_path: Path) -> None:
    assert not hasattr(ipc2581, "_parse_ipc2581")
    assert not hasattr(ipc2581, "_parse_spec_map")

    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <IPC-2581 revision="C" xmlns="http://webstds.ipc.org/2581">
      <CadHeader units="MM"/>
      <Ecad name="ImpedBoard">
        <CadData>
          <Layer name="L1_SIG" layerFunction="SIGNAL"/>
          <Layer name="CORE_1" layerFunction="DIELECTRIC"/>
          <Spec name="SPEC_RO4350B">
            <Dielectric material="RO4350B" dielectricConstant="3.48" lossTangent="0.0037" thickness="0.508"/>
            <Impedance type="SINGLE_ENDED" value="50" tolerance="5" layerRef="L1_SIG" lineWidth="1.12" unit="ohm"/>
            <Impedance type="DIFFERENTIAL" value="100" tolerance="10" layerRef="L1_SIG" lineWidth="0.35" unit="ohm"/>
          </Spec>
          <Stackup>
            <StackupLayer layerOrGroupRef="L1_SIG" thickness="0.035" tolPlus="0" tolMinus="0"/>
            <StackupLayer layerOrGroupRef="CORE_1" thickness="0.508"><SpecRef id="SPEC_RO4350B"/></StackupLayer>
          </Stackup>
          <Step name="Main">
            <Component refDes="U1" part="PA" packageRef="QFN16" layerRef="L1_SIG"/>
            <LogicalNet name="RF_IN"><PinRef componentRef="U1" pin="1"/></LogicalNet>
          </Step>
        </CadData>
      </Ecad>
    </IPC-2581>
    """
    src = tmp_path / "imped.xml"
    src.write_text(xml, encoding="utf-8")
    (draft,) = list(ipc2581.Ipc2581Connector().extract(_ctx(src, tmp_path / "h")))
    imps = draft.fields["impedance_constraints"]
    assert imps[0]["z0_ohm"] == pytest.approx(50.0)
    assert imps[0]["width_mm"] == pytest.approx(1.12)
    assert imps[1]["zdiff_ohm"] == pytest.approx(100.0)
    assert imps[1]["width_mm"] == pytest.approx(0.35)
    assert draft.fields["stackup"][0]["tol_plus"] == 0

    facet = extract_design_facet(draft.kind, draft.fields)
    assert facet is not None
    p = json.loads(facet["params_json"])
    assert p["z0_ohm"] == pytest.approx(50.0)
    assert p["zdiff_ohm"] == pytest.approx(100.0)
    assert p["impedance_width_mm"] == pytest.approx(1.12)


# ------------------------------------------------------------------ KB-1 + CAM
def test_v0100_gerber_arcs_incremental_apertures_and_regions(tmp_path: Path) -> None:
    gbr_arc = "\n".join([
        "%FSLAX24Y24*%",
        "%MOIN*%",
        "%TA.AperFunction,Conductor*%",
        "%ADD10C,0.010*%",
        "%ADD11R,0.020X0.040*%",
        "%ADD12O,0.015X0.030*%",
        "D10*",
        "G75*",
        # Semicircle CCW from (1.0, 0.0) to (-1.0, 0.0) centered at (0.0, 0.0) -> ymax = +1.0!
        "X10000Y0D02*",
        "G03X-10000Y0I-10000J0D01*",
        # Region block
        "G36*",
        "X0Y0D02*",
        "X10000Y0D01*",
        "G37*",
        "M02*",
    ])
    p = tmp_path / "arc.gtl"
    p.write_text(gbr_arc, encoding="utf-8")
    (draft,) = list(pcb_exchange.GerberConnector().extract(_ctx(p, tmp_path / "h")))
    d = draft.fields["derived"]
    assert d["n_regions"] == 1
    assert d["aperture_widths_mm"] == [pytest.approx(0.254, abs=1e-4), pytest.approx(0.381, abs=1e-4), pytest.approx(0.508, abs=1e-4)]
    assert d["aperture_functions"] == ["Conductor"]
    # Exact semicircle bulge reaches y = +1.0 (not 0.0!)
    assert d["extents"]["max"][1] == pytest.approx(1.0, abs=1e-4)
    assert d["extents"]["min"][0] == pytest.approx(-1.0, abs=1e-4)

    # Incremental notation tracking
    gbr_inc = "\n".join([
        "%FSLIX24Y24*%",
        "%MOMM*%",
        "D10*",
        "X10000Y0D02*",
        "X5000Y20000D01*",  # cumulative (1.5, 2.0)
        "M02*",
    ])
    pi = tmp_path / "inc.gbr"
    pi.write_text(gbr_inc, encoding="utf-8")
    (idraft,) = list(pcb_exchange.GerberConnector().extract(_ctx(pi, tmp_path / "hi")))
    assert idraft.fields["notation"] == "incremental"
    assert idraft.fields["derived"]["extents"]["max"] == [pytest.approx(1.5), pytest.approx(2.0)]

    # G74 single-quadrant unsigned (I, J): quarter-circle in [0, 10] x [0, 10]
    gbr_g74 = "\n".join([
        "%FSLAX24Y24*%",
        "%MOMM*%",
        "G74*",
        "X100000Y0D02*",
        "G03X0Y100000I100000J0D01*",
        "M02*",
    ])
    pg74 = tmp_path / "g74_q.gbr"
    pg74.write_text(gbr_g74, encoding="utf-8")
    (gdraft,) = list(pcb_exchange.GerberConnector().extract(_ctx(pg74, tmp_path / "hg74")))
    assert gdraft.fields["derived"]["extents"] == {
        "unit": "mm", "min": [0.0, 0.0], "max": [10.0, 10.0], "size": [10.0, 10.0],
    }

    # G74 0-degree degenerate arc (start == end) must NOT inflate to a full circle
    gbr_g74_deg = "\n".join([
        "%FSLAX24Y24*%",
        "%MOMM*%",
        "G74*",
        "X100000Y0D02*",
        "G03X100000Y0I100000J0D01*",
        "M02*",
    ])
    pg74d = tmp_path / "g74_deg.gbr"
    pg74d.write_text(gbr_g74_deg, encoding="utf-8")
    (gddraft,) = list(pcb_exchange.GerberConnector().extract(_ctx(pg74d, tmp_path / "hg74d")))
    assert gddraft.fields["derived"]["extents"] == {
        "unit": "mm", "min": [10.0, 0.0], "max": [10.0, 0.0], "size": [0.0, 0.0],
    }


def test_v0100_excellon_diameters_slots_and_drill_span(tmp_path: Path) -> None:
    drl = "\n".join([
        "M48",
        ";#@! TF.FileFunction,Plated,1,2,Backdrill*%",
        "INCH,TZ",
        "T01C0.010",
        "T02C0.020",
        "%",
        "T01",
        "X0100Y0100",
        "X0100Y0100G85X0200Y0100",
        "T02",
        "X0300Y0200",
        "M30",
    ])
    p = tmp_path / "backdrill.drl"
    p.write_text(drl, encoding="utf-8")
    (draft,) = list(pcb_exchange.ExcellonConnector().extract(_ctx(p, tmp_path / "h")))
    d = draft.fields["derived"]
    assert d["n_slots"] == 1
    assert d["drill_diameters_mm"] == [pytest.approx(0.254, abs=1e-4), pytest.approx(0.508, abs=1e-4)]
    assert d["drill_span"]["drill_type"] == "backdrill"
    assert d["drill_span"]["from_layer"] == 1
    assert d["drill_span"]["to_layer"] == 2


def test_v0100_odb_matrix_streaming_tgz_and_zip(tmp_path: Path) -> None:
    matrix_txt = (
        b"LAYER {\n"
        b"  NAME=L1_RF\n"
        b"  CONTEXT=BOARD\n"
        b"  TYPE=SIGNAL\n"
        b"}\n"
        b"LAYER {\n"
        b"  NAME=CORE_1\n"
        b"  CONTEXT=BOARD\n"
        b"  TYPE=DIELECTRIC\n"
        b"  DIELECTRIC_THICKNESS=0.508\n"
        b"}\n"
        b"LAYER {\n"
        b"  NAME=L2_GND\n"
        b"  CONTEXT=BOARD\n"
        b"  TYPE=POWER_GROUND\n"
        b"}\n"
        b"LAYER {\n"
        b"  NAME=MASK_TOP\n"
        b"  CONTEXT=BOARD\n"
        b"  TYPE=SOLDER_MASK\n"
        b"}\n"
        b"LAYER {\n"
        b"  NAME=NOTES\n"
        b"  CONTEXT=MISC\n"
        b"  TYPE=DOCUMENT\n"
        b"}\n"
    )
    info_txt = b"ODB++ Job 1.1\nJOB rf_amp\nUNITS MM\n"

    # .tgz ODB++ archive
    tgz = tmp_path / "job.odb"
    with tarfile.open(tgz, "w:gz") as tf:
        for arc_name, payload in (
            ("job/misc/info", info_txt),
            ("job/steps/pcb/matrix/matrix", matrix_txt),
            ("job/steps/pcb/layers/L1_RF/features", b"dummy"),
        ):
            ti = tarfile.TarInfo(arc_name)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
    (tdraft,) = list(pcb_exchange.OdbConnector().extract(_ctx(tgz, tmp_path / "ht")))
    assert tdraft.fields["derived"]["n_matrix_layers"] == 5
    assert tdraft.fields["derived"]["n_board_layers"] == 4
    assert tdraft.fields["derived"]["board_layer_types"]["SIGNAL"] == 1
    assert tdraft.fields["derived"]["board_layer_types"]["POWER_GROUND"] == 1
    assert tdraft.fields["derived"]["board_layer_types"]["DIELECTRIC"] == 1
    assert tdraft.fields["derived"]["board_layer_types"]["SOLDER_MASK"] == 1
    assert tdraft.fields["derived"]["dielectric_thicknesses"] == [{"name": "CORE_1", "thickness": 0.508}]

    # .zip ODB++ archive
    zp = tmp_path / "job_zip.odb"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("misc/info", info_txt)
        zf.writestr("matrix/matrix", matrix_txt)
    (zdraft,) = list(pcb_exchange.OdbConnector().extract(_ctx(zp, tmp_path / "hz")))
    assert zdraft.fields["derived"]["n_board_layers"] == 4


# ------------------------------------------------------------------ KB-2
def test_v0100_bitemporal_metric_tagged_numeric_bucketing() -> None:
    # Different metrics sharing unit "dB" or "mm" must NOT falsely conflict.
    n_a = bitemporal._extract_numeric_claims("S11 = -18 dB, S21 = -1.2 dB, gap = 0.2 mm, w = 1.1 mm")
    n_b = bitemporal._extract_numeric_claims("S11 = -19 dB, S21 = -1.3 dB, gap = 0.21 mm, w = 1.12 mm")
    assert bitemporal._find_numeric_conflicts(n_a, n_b) == []

    # Same metric conflicting MUST be flagged with metric tag!
    n_c = bitemporal._extract_numeric_claims("S11 = -8 dB, S21 = -1.2 dB")
    conflicts = bitemporal._find_numeric_conflicts(n_a, n_c)
    assert len(conflicts) == 1
    assert conflicts[0]["metric"] == "s11"
    assert conflicts[0]["unit"] == "db"

    # Cross-metric single-value sentences (S11 vs S21) must NOT conflict.
    only_s11 = bitemporal._extract_numeric_claims("S11 is -25 dB")
    only_s21 = bitemporal._extract_numeric_claims("S21 is -1.0 dB")
    assert bitemporal._find_numeric_conflicts(only_s11, only_s21) == []


# ------------------------------------------------------------------ Laminates + Schematic Seed
def test_v0100_material_metadata_and_schematic_seed(tmp_path: Path) -> None:
    lib = tmp_path / "seed_lib"
    lib.mkdir()
    store = Store.open(lib / "dkb.sqlite3")
    try:
        engineering_assets.seed_public_engineering_assets(store)
        subs = engineering_assets.query_substrates(store, name="RO4350B")["rows"]
        assert subs
        assert subs[0]["foil_type"] == "ED"
        assert subs[0]["glass_style"] == "1080"
        assert subs[0]["solder_mask_er"] == pytest.approx(3.5)
        assert subs[0]["solder_mask_tan_delta"] == pytest.approx(0.02)

        assert "solder_mask_er" in datasheet_compare._METRIC_SPECS
        assert "solder_mask_tan_delta" in datasheet_compare._METRIC_SPECS

        # Insert one design_point and one pcb_stackup asset
        store.upsert_root("r_pub", "pub", str(lib), False, {})
        f1 = file_id_for("r_pub", "wpd.json")
        store.upsert_file(FileRecord(path=None, rel_path="wpd.json", name="wpd.json", ext="json", size=10, mtime_ns=1, content_sha256="s1", root_id="r_pub", root_path=lib))
        store.add_asset(
            f1,
            AssetDraft(
                kind="design_point",
                title="WPD 2.4 GHz",
                locator="p1",
                text="wilkinson power divider",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "band_ghz": [2.3, 2.5],
                    "substrate": {"name": "RO4350B", "er": 3.48, "h_mm": 0.508},
                    "params": {"arm_len_mm": 16.5, "w_mm": 1.12},
                    "cost": 0.1,
                    "solver": "helm",
                    "fidelity_tier": "helm",
                    "real_solver": True,
                    "feasible": True,
                },
                level=Level.PARSED,
                method="deterministic",
            ),
            connector_id="test",
            connector_version="1",
            content_sha256=hashlib.sha256(b"wpd").hexdigest(),
        )
        f2 = file_id_for("r_pub", "carrier.xml")
        store.upsert_file(FileRecord(path=None, rel_path="carrier.xml", name="carrier.xml", ext="xml", size=10, mtime_ns=1, content_sha256="s2", root_id="r_pub", root_path=lib))
        store.add_asset(
            f2,
            AssetDraft(
                kind="pcb_stackup",
                title="Carrier",
                locator="root",
                text="RO4350B carrier",
                fields={
                    "impedance_constraints": [{"z0_ohm": 50.0, "layer": "L1", "width_mm": 1.12}],
                    "components": [{"ref": "R1", "part": "100R", "package": "R0402"}],
                },
                level=Level.PARSED,
                method="deterministic",
            ),
            connector_id="ipc2581",
            connector_version="2",
            content_sha256=hashlib.sha256(b"carrier").hexdigest(),
        )
        store.commit()

        seed = build_survey_and_schematic_seed(store, "wilkinson_power_divider", band_ghz=[2.3, 2.5], substrate="RO4350B")
        assert seed["schema"] == "dkb.schematic_seed.v1"
        assert seed["derived"] is True and seed["not_a_solver_result"] is True and seed["is_health_verdict"] is False
        assert seed["impedance_constraints"][0]["z0_ohm"] == pytest.approx(50.0)
        assert seed["component_bom_hints"][0]["ref"] == "R1"
        assert seed["substrate_candidates"][0]["foil_type"] == "ED"
        assert seed["citations"]

        spec = build_prior_spec(store, "wilkinson_power_divider", band_ghz=[2.3, 2.5], substrate="RO4350B", include_schematic_seed=True)
        assert spec["schematic_seed"]["schema"] == "dkb.schematic_seed.v1"
    finally:
        store.close()

    runner = CliRunner()
    res = runner.invoke(app, ["--home", str(lib), "prior", "wilkinson_power_divider", "--format", "schematic-seed", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["schema"] == "dkb.schematic_seed.v1"


# ------------------------------------------------------------------ Invariants
def test_v0100_hard_invariants() -> None:
    assert __version__ == "0.10.1"
    assert SCHEMA_VERSION == 15

    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproj["project"]["version"] == "0.10.1"
    assert len(pyproj["project"]["dependencies"]) == 2

    top_py = [p for p in (REPO_ROOT / "src" / "design_kb").iterdir() if p.is_file() and p.suffix == ".py"]
    assert len(top_py) == 87

    srv = build_server(REPO_ROOT, profile="full")
    srv_names = set(srv._tool_manager._tools.keys())
    assert len(COMPACT_TOOLS) == 7
    assert len(srv_names) == 56
    assert len(TOOL_META) == 56
    assert srv_names == set(TOOL_META.keys())

    readme_zh = (REPO_ROOT / "README_zh.md").read_text(encoding="utf-8")
    assert "全链路" not in readme_zh

    s1 = (REPO_ROOT / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    s2 = (REPO_ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert s1 == s2
