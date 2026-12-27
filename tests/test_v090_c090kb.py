"""v0.9.0 contract tests for Contract §46 C-090KB-12M.

Covers:
1. rfauto_helm & family_exchange: load_pull_receipt.json, layout_ports.json,
   dead _RFPACK_V3_OPTIONAL_KEYS deleted, metric/f0_ghz/FTS promotion, and
   sensitivity_ranking emitted from hb_receipt["layout_adjoint_gradients"].
2. connectors/pcb.py & store.py: numeric substrate (er/tan_delta/h_mm), "pcb"
   in FACET_KINDS, SMD pad-to-net connectivity, trace widths, vias, and
   clean-room IPC-2581 Rev B/C XML parsing with XXE rejection.
3. service._TIER_ORDER & dimensionless._REAL_SOLVERS include "helm" & "rfauto-helm".
4. search.py: unit-aware numeric RF constraint parsing & hybrid RRF scoring
   against design_facets / waveform_features.
5. prior_export.build_prior_spec unified Buckingham-Pi cold-start fallback.
6. dimensionless.py: Hammerstad-Jensen constant-Z0 microstrip scaling across er.
7. waveforms.search_by_curve: phase_aware wrapped-phase matching & fallback.
8. rational_fingerprint.compare_rational_fingerprints: normalize_band=True.
9. contract_bridge.audit_rfpack() CLI wrapper & graceful absence fallback.
10. eval.py / eval_tasks.py: stratified by_query_class & evaluate_lobo_analogs().
11. Hard invariants: version 0.9.0, 87 top-level *.py, SCHEMA_VERSION=15,
    2 core deps, MCP compact 7 / full 56== 52== 52, zero '全链路' in README_zh.md,
    byte-identical dual-mirror SKILL.md.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import tomllib
import zipfile
from pathlib import Path

import pytest

from design_kb import __version__, service
from design_kb import contract_bridge as cb
from design_kb import dimensionless as dim
from design_kb import eval as ev
from design_kb import eval_tasks as et
from design_kb import family_exchange as fx
from design_kb import rational_fingerprint as rfp
from design_kb import waveforms as wf
from design_kb.connectors import pcb
from design_kb.connectors import rfauto_helm as helm_conn
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord, Level
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.prior_export import build_prior_spec
from design_kb.search import (
    SearchQuery,
    _extract_rf_numeric_constraints,
    explain_search,
)
from design_kb.store import FACET_KINDS, SCHEMA_VERSION, Store, file_id_for
from design_kb.waveform_features import upsert_waveform_features

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_ctx(path: Path, home: Path) -> ExtractContext:
    st = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        content_sha256="a" * 64,
        root_id="r_test",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp", home / "derived", {})


def _insert_facet_asset(
    store: Store,
    rel_path: str,
    *,
    kind: str = "design_point",
    title: str = "",
    text: str = "",
    fields: dict,
    nda: bool = False,
) -> str:
    root_id = "r_nda" if nda else "r_pub"
    store.upsert_root(root_id, root_id, root_id, nda, {})
    fid = file_id_for(root_id, rel_path)
    store.upsert_file(
        FileRecord(
            path=None,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext="json",
            size=12,
            mtime_ns=1,
            content_sha256=hashlib.sha256(rel_path.encode()).hexdigest(),
            root_id=root_id,
            root_path=Path("."),
        )
    )
    aid = store.add_asset(
        fid,
        AssetDraft(
            kind=kind,
            title=title or rel_path,
            locator="p1",
            text=text or title or rel_path,
            fields=fields,
            level=Level.PARSED,
            method="deterministic",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256=hashlib.sha256((rel_path + kind).encode()).hexdigest(),
    )
    store.commit()
    return aid


# ------------------------------------------------------------------ Item 1
def test_v090_rfpack_receipts_promotion_and_hb_adjoint_ranking(tmp_path: Path) -> None:
    assert not hasattr(helm_conn, "_RFPACK_V3_OPTIONAL_KEYS")
    assert not hasattr(fx, "_RFPACK_V3_OPTIONAL_KEYS")
    assert "load_pull_receipt" in helm_conn._RFPACK_RECEIPT_OPTIONAL_KEYS
    assert "layout_ports" in helm_conn._RFPACK_RECEIPT_OPTIONAL_KEYS

    snp_bytes = b"# GHz S MA R 50\n3.5 0.1 10 0.9 -20 0.9 -20 0.1 10\n3.6 0.08 5 0.92 -22 0.92 -22 0.08 5\n"
    hb_bytes = json.dumps({
        "schema_version": "1.0",
        "fund_freq_hz": 3.5e9,
        "pae_pct": 53.2,
        "pout_dbm": 31.8,
        "layout_adjoint_gradients": {
            "gate_w_um": {"dPAE_dp": 0.45, "dP1dB_dp": 0.12},
            "stub_l_mm": {"dPAE_dp": -1.8, "dIMD3_dp": 0.3},
        },
    }).encode("utf-8")
    lp_bytes = json.dumps({
        "schema_version": "1.0",
        "f0_ghz": 3.5,
        "pae_max_pct": 55.1,
        "opt_pae": {"gamma_mag": 0.42, "gamma_deg": 118.0},
    }).encode("utf-8")
    ports_bytes = json.dumps({
        "schema_version": "1.0",
        "ports": [{"name": "RF_IN_P1"}, {"name": "RF_OUT_P2"}],
    }).encode("utf-8")
    ff_bytes = json.dumps({
        "schema_version": "1.0",
        "freq_ghz": 3.5,
        "peak_gain_dbi": 7.4,
        "radiation_efficiency": 0.91,
    }).encode("utf-8")
    td_bytes = json.dumps({
        "schema_version": "1.0",
        "delta_f0_mhz": -4.5,
        "t_max_c": 82.0,
    }).encode("utf-8")

    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "case": "hemt_pa_match",
        "touchstone": "pa.s2p",
        "touchstone_sha256": hashlib.sha256(snp_bytes).hexdigest(),
        "files": {
            "hb_receipt": "hb_receipt.json",
            "load_pull_receipt": "load_pull_receipt.json",
            "layout_ports": "layout_ports.json",
            "farfield": "farfield.json",
            "thermal_drift": "thermal_drift.json",
        },
        "files_sha256": {
            "hb_receipt": hashlib.sha256(hb_bytes).hexdigest(),
            "load_pull_receipt": hashlib.sha256(lp_bytes).hexdigest(),
            "layout_ports": hashlib.sha256(ports_bytes).hexdigest(),
        },
    }
    zip_path = tmp_path / "pa_helm.rfpack.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("pa.s2p", snp_bytes)
        zf.writestr("hb_receipt.json", hb_bytes)
        zf.writestr("load_pull_receipt.json", lp_bytes)
        zf.writestr("layout_ports.json", ports_bytes)
        zf.writestr("farfield.json", ff_bytes)
        zf.writestr("thermal_drift.json", td_bytes)

    drafts = helm_conn.RfautoHelmConnector().extract(_make_ctx(zip_path, tmp_path / "h"))
    assert len(drafts) == 2
    primary, sens = drafts
    assert primary.kind == "design_run"
    assert primary.fields["f0_ghz"] == pytest.approx(3.5)
    metrics = primary.fields["metrics"]
    assert metrics["pae_pct"] == pytest.approx(53.2)
    assert metrics["pae_max_pct"] == pytest.approx(55.1)
    assert metrics["opt_pae_gamma_mag"] == pytest.approx(0.42)
    assert metrics["peak_gain_dbi"] == pytest.approx(7.4)
    assert metrics["delta_f0_mhz"] == pytest.approx(-4.5)
    assert primary.fields["load_pull_receipt"]["pae_max_pct"] == pytest.approx(55.1)
    assert len(primary.fields["layout_ports"]["ports"]) == 2
    assert "RF_IN_P1" in primary.text
    assert "pae_pct" in primary.text and "peak_gain_dbi" in primary.text
    assert "delta_f0_mhz" in primary.text

    assert sens.kind == "sensitivity_ranking"
    assert sens.locator == "rfpack:hb_layout_adjoint_gradients"
    assert sens.fields["provenance"] == "hb_layout_adjoint_helm"
    assert sens.fields["ranking"][0]["param"] == "stub_l_mm"
    assert sens.fields["ranking"][0]["max_abs_grad"] == pytest.approx(1.8)

    # Standalone sidecar triggers
    sidecar = tmp_path / "load_pull_receipt.json"
    sidecar.write_bytes(lp_bytes)
    assert helm_conn.RfautoHelmConnector().accepts(sidecar)
    sd = helm_conn.RfautoHelmConnector().extract(_make_ctx(sidecar, tmp_path / "h2"))
    assert sd[0].fields["metrics"]["pae_max_pct"] == pytest.approx(55.1)

    # Manifest schema v1.0 preserved on inspect/import
    insp = fx.inspect_rfpack(zip_path)
    assert insp["schema_version"] == "1.0"
    assert insp["load_pull_receipt"]["pae_max_pct"] == pytest.approx(55.1)
    assert "v3_keys_present" not in insp


def test_v090_rfpack_canonical_matrix_34_1_hb_and_load_pull(tmp_path: Path) -> None:
    """Regression test matching exact CONTRACT_MATRIX.md §34.1 & rfauto-helm nested shapes."""
    snp_bytes = b"# GHz S MA R 50\n3.5 0.1 10 0.9 -20 0.9 -20 0.1 10\n3.6 0.08 5 0.92 -22 0.92 -22 0.08 5\n"
    hb_bytes = json.dumps({
        "schema_version": "1.0",
        "converged": True,
        "f0_ghz": 3.5,
        "metrics": {
            "p_in_dbm": 15.0,
            "p_out_dbm": 31.4,
            "gain_db": 16.4,
            "pae_pct": 54.6,
            "p_dc_w": 2.46,
            "h2_dbm": -12.0,
            "h3_dbm": -24.5,
            "p1db_dbm": 30.1,
            "imd3_dbc": -31.2,
            "t_j_c": 78.4,
            "delta_t_k": 51.4,
            "rth_k_per_w": 25.0,
            "t_amb_c": 27.0,
        },
        "layout_adjoint_gradients": {
            "d_pae_dp": {"stub_l_mm": -1.8, "gate_w_um": 0.45},
            "d_pout_dbm_dp": {"stub_l_mm": 0.35, "gate_w_um": 0.22},
            "d_p1db_dp": {"stub_l_mm": 0.12, "gate_w_um": 0.08},
            "d_imd3_dp": {"stub_l_mm": -0.5, "gate_w_um": 0.15},
            "d_tj_c_dp": {"stub_l_mm": 0.9, "gate_w_um": -0.3},
        },
    }).encode("utf-8")
    lp_bytes = json.dumps({
        "schema_version": "1.0",
        "gamma_max": 0.85,
        "n_points": 25,
        "n_converged": 25,
        "opt_pae": {
            "gamma_re": 0.32,
            "gamma_im": 0.28,
            "z_re_ohm": 68.5,
            "z_im_ohm": 41.2,
            "pae_pct": 56.2,
            "p_out_dbm": 31.1,
            "gain_db": 16.1,
            "t_j_c": 74.0,
        },
        "opt_pout": {
            "gamma_re": 0.21,
            "gamma_im": 0.18,
            "z_re_ohm": 62.0,
            "z_im_ohm": 25.4,
            "pae_pct": 51.0,
            "p_out_dbm": 32.3,
            "gain_db": 17.3,
            "t_j_c": 85.2,
        },
        "thermal_summary": {
            "t_j_max_c": 89.5,
            "t_j_min_c": 61.2,
        },
    }).encode("utf-8")
    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "case": "hemt_pa_match",
        "touchstone": "pa.s2p",
        "touchstone_sha256": hashlib.sha256(snp_bytes).hexdigest(),
        "files": {
            "hb_receipt": "hb_receipt.json",
            "load_pull_receipt": "load_pull_receipt.json",
        },
        "files_sha256": {
            "hb_receipt": hashlib.sha256(hb_bytes).hexdigest(),
            "load_pull_receipt": hashlib.sha256(lp_bytes).hexdigest(),
        },
    }
    zip_path = tmp_path / "canonical_pa.rfpack.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("pa.s2p", snp_bytes)
        zf.writestr("hb_receipt.json", hb_bytes)
        zf.writestr("load_pull_receipt.json", lp_bytes)

    drafts = helm_conn.RfautoHelmConnector().extract(_make_ctx(zip_path, tmp_path / "h_canon"))
    assert len(drafts) == 2
    primary, sens = drafts
    m = primary.fields["metrics"]
    assert m["p_in_dbm"] == pytest.approx(15.0)
    assert m["p_out_dbm"] == pytest.approx(31.4)
    assert m["gain_db"] == pytest.approx(16.4)
    assert m["pae_pct"] == pytest.approx(54.6)
    assert m["p_dc_w"] == pytest.approx(2.46)
    assert m["h2_dbm"] == pytest.approx(-12.0)
    assert m["h3_dbm"] == pytest.approx(-24.5)
    assert m["p1db_dbm"] == pytest.approx(30.1)
    assert m["imd3_dbc"] == pytest.approx(-31.2)
    assert m["t_j_c"] == pytest.approx(78.4)
    assert m["delta_t_k"] == pytest.approx(51.4)
    assert m["rth_k_per_w"] == pytest.approx(25.0)
    assert m["t_amb_c"] == pytest.approx(27.0)
    assert m["opt_pae_pae_pct"] == pytest.approx(56.2)
    assert m["opt_pout_p_out_dbm"] == pytest.approx(32.3)
    assert m["thermal_summary_t_j_max_c"] == pytest.approx(89.5)
    assert "pae_pct 54.6" in primary.text
    assert "t_j_c 78.4" in primary.text
    assert "thermal_summary_t_j_max_c 89.5" in primary.text

    assert sens.kind == "sensitivity_ranking"
    ranking = sens.fields["ranking"]
    assert [item["param"] for item in ranking] == ["stub_l_mm", "gate_w_um"]
    assert ranking[0]["max_abs_grad"] == pytest.approx(1.8)
    assert ranking[0]["d_pae_dp"] == pytest.approx(-1.8)
    assert ranking[0]["d_p1db_dp"] == pytest.approx(0.12)
    assert ranking[0]["d_tj_c_dp"] == pytest.approx(0.9)
    assert ranking[1]["d_pae_dp"] == pytest.approx(0.45)
    assert ranking[1]["d_imd3_dp"] == pytest.approx(0.15)
    assert "stub_l_mm" in sens.text and "gate_w_um" in sens.text


# ------------------------------------------------------------------ Item 2
def test_v090_pcb_substrate_connectivity_and_ipc2581(tmp_path: Path) -> None:
    assert "pcb" in FACET_KINDS

    kicad_txt = """(kicad_pcb (version 20240108) (generator "pcbnew")
      (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
      (setup (stackup
        (layer "F.Cu" signal)
        (layer "dielectric 1" core material "RO4350B" thickness 0.508 epsilon_r 3.66 loss_tangent 0.0037)
        (layer "B.Cu" signal)
      ))
      (net 0 "") (net 1 "GND") (net 2 "RF_IN")
      (footprint "R_0402" (layer "F.Cu") (at 10 20)
        (property "Reference" "R1") (property "Value" "50")
        (pad "1" smd rect (at -0.5 0) (size 0.5 0.6) (layers "F.Cu") (net 1 "GND"))
        (pad "2" smd rect (at 0.5 0) (size 0.5 0.6) (layers "F.Cu") (net 2 "RF_IN"))
      )
      (segment (start 10 20) (end 15 20) (width 1.12) (layer "F.Cu") (net 2))
      (via (at 10 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
    )
    """
    board_path = tmp_path / "rf_front.kicad_pcb"
    board_path.write_text(kicad_txt, encoding="utf-8")
    drafts = list(pcb.KicadConnector().extract(_make_ctx(board_path, tmp_path / "h")))
    board = drafts[0]
    assert board.kind == "pcb"
    assert board.fields["substrate"] == {
        "name": "RO4350B",
        "er": pytest.approx(3.66),
        "tan_delta": pytest.approx(0.0037),
        "h_mm": pytest.approx(0.508),
    }
    assert any(p["reference"] == "R1" and p["net"] == "RF_IN" for p in board.fields["pad_to_net"])
    assert board.fields["traces"]["trace_widths_mm"] == [1.12]
    assert board.fields["vias"]["n_vias"] == 1
    assert board.fields["vias"]["drill_sizes_mm"] == [0.3]

    # Store indexes "pcb" into design_facets
    store = Store.open(tmp_path / "pcb_facet.sqlite3")
    try:
        aid = _insert_facet_asset(store, "rf_front.kicad_pcb", kind="pcb", fields=board.fields)
        row = store.conn.execute(
            "SELECT kind, substrate, er, h_mm FROM design_facets WHERE asset_id = ?", (aid,)
        ).fetchone()
        assert row is not None
        assert row["kind"] == "pcb"
        assert row["er"] == pytest.approx(3.66)
        assert row["h_mm"] == pytest.approx(0.508)
    finally:
        store.close()

    # Clean-room IPC-2581 Rev C XML with mil -> mm normalization
    ipc_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <IPC-2581 revision="C">
      <Content><DictionaryLineDesc><EntryLineDesc id="LD1"><LineDesc lineWidth="20" units="MIL"/></EntryLineDesc></DictionaryLineDesc></Content>
      <CadHeader units="MIL"/>
      <Ecad name="PA_Board">
        <CadData>
          <Spec name="CORE_SPEC">
            <Dielectric material="RO4003C" er="3.55" tanDelta="0.0027" thickness="20" units="MIL"/>
          </Spec>
          <Stackup>
            <StackupLayer layerOrGroupRef="TOP" type="CONDUCTOR" thickness="1.4"/>
            <StackupLayer layerOrGroupRef="D1" type="DIELECTRIC"><SpecRef id="CORE_SPEC"/></StackupLayer>
          </Stackup>
          <Component refDes="C1" part="10pF" packageRef="C0402" layerRef="TOP"/>
          <LogicalNet name="RF_OUT"><PinRef componentRef="C1" pin="1"/></LogicalNet>
          <Line layerRef="TOP" width="12" units="MIL"/>
          <Hole name="VIA_1" diameter="10" platingStatus="VIA" units="MIL"/>
        </CadData>
      </Ecad>
    </IPC-2581>
    """
    parsed = pcb.parse_ipc2581_pcb(ipc_xml)
    assert parsed["revision"] == "C"
    assert parsed["substrate"]["name"] == "RO4003C"
    assert parsed["substrate"]["er"] == pytest.approx(3.55)
    assert parsed["substrate"]["tan_delta"] == pytest.approx(0.0027)
    assert parsed["substrate"]["h_mm"] == pytest.approx(0.508, abs=1e-4)
    assert parsed["pad_to_net"][0]["reference"] == "C1"
    assert parsed["pad_to_net"][0]["net"] == "RF_OUT"
    assert parsed["traces"]["trace_widths_mm"] == [pytest.approx(0.3048, abs=1e-4)]
    assert parsed["vias"]["drill_sizes_mm"] == [pytest.approx(0.254, abs=1e-4)]

    # XXE refused
    with pytest.raises(ValueError, match="entities"):
        pcb.parse_ipc2581_pcb(b'<!DOCTYPE x [<!ENTITY a "b">]><IPC-2581 revision="B"/>')

    # End-to-end registry resolution (.xml and .cvg) -> Ipc2581Connector -> Store design_facets
    from design_kb.connectors import default_registry

    reg = default_registry()
    for ext in ("xml", "cvg"):
        f_path = tmp_path / f"rev_c_mil.{ext}"
        f_path.write_bytes(ipc_xml)
        conn = reg.resolve(ext, f_path)
        assert conn is not None and conn.id == "ipc2581"
        (ipc_draft,) = list(conn.extract(_make_ctx(f_path, tmp_path / f"reg_{ext}")))
        assert ipc_draft.kind == "pcb_stackup"
        assert ipc_draft.fields["substrate"]["name"] == "RO4003C"
        assert ipc_draft.fields["substrate"]["er"] == pytest.approx(3.55)
        assert ipc_draft.fields["substrate"]["tan_delta"] == pytest.approx(0.0027)
        assert ipc_draft.fields["substrate"]["h_mm"] == pytest.approx(0.508, abs=1e-4)
        assert ipc_draft.fields["pad_to_net"][0]["net"] == "RF_OUT"
        assert ipc_draft.fields["traces"]["trace_widths_mm"] == [pytest.approx(0.3048, abs=1e-4)]
        assert ipc_draft.fields["vias"]["drill_sizes_mm"] == [pytest.approx(0.254, abs=1e-4)]
        s2 = Store.open(tmp_path / f"ipc_facet_{ext}.sqlite3")
        try:
            fid = _insert_facet_asset(s2, f_path.name, kind=ipc_draft.kind, fields=ipc_draft.fields)
            frow = s2.conn.execute(
                "SELECT kind, substrate, er, h_mm FROM design_facets WHERE asset_id = ?", (fid,)
            ).fetchone()
            assert frow is not None
            assert frow["kind"] == "pcb_stackup"
            assert frow["er"] == pytest.approx(3.55)
            assert frow["h_mm"] == pytest.approx(0.508, abs=1e-4)
        finally:
            s2.close()


# ------------------------------------------------------------------ Item 3
def test_v090_helm_in_tier_order_and_real_solvers() -> None:
    from design_kb import context as ctx_mod
    from design_kb import store as store_mod
    from design_kb.connectors.rfauto_common import fidelity_tier

    assert "helm" in service._TIER_ORDER
    assert "rfauto-helm" in service._TIER_ORDER
    assert "helm" in dim._REAL_SOLVERS
    assert "rfauto-helm" in dim._REAL_SOLVERS
    assert "helm" in store_mod._REAL_SOLVERS
    assert "rfauto-helm" in store_mod._REAL_SOLVERS
    assert "helm" in ctx_mod._REAL
    assert "rfauto-helm" in ctx_mod._REAL
    assert fidelity_tier("helm") == "helm"
    assert fidelity_tier("rfauto-helm") == "helm"

    for tier_name in ("helm", "rfauto-helm"):
        facet = store_mod.extract_design_facet(
            "design_run", {"template_family": "cavity", "fidelity_tier": tier_name}
        )
        assert facet is not None and facet["real_solver"] == 1


# ------------------------------------------------------------------ Item 4
def test_v090_search_unit_aware_rf_constraints_rrf(tmp_path: Path) -> None:
    parsed = _extract_rf_numeric_constraints("2400 MHz filter S11 <= -15 dB S21 >= -2 dB BW >= 10% Q >= 20")
    assert parsed["f_ghz"] == pytest.approx(2.4)
    assert parsed["s11_db"] == ("<=", -15.0)
    assert parsed["s21_db"] == (">=", -2.0)
    assert parsed["bw_pct"] == (">=", 10.0)
    assert parsed["q_loaded"] == (">=", 20.0)

    store = Store.open(tmp_path / "search_rf.sqlite3")
    try:
        good_id = _insert_facet_asset(
            store,
            "good_run.json",
            title="RF element alpha",
            text="planar structure alpha",
            fields={
                "template_family": "bpf",
                "band_ghz": [2.2, 2.6],
                "s11_max_db": -22.0,
                "s21_min_db": -1.1,
                "fidelity_tier": "helm",
                "real_solver": True,
            },
        )
        upsert_waveform_features(
            store,
            good_id,
            {"f_res_ghz": 2.4, "s11_min_db": -25.0, "fbw_10db_pct": 14.0, "q_loaded": 30.0},
        )
        _insert_facet_asset(
            store,
            "bad_run.json",
            title="RF element beta",
            text="planar structure beta",
            fields={
                "template_family": "bpf",
                "band_ghz": [8.0, 9.0],
                "s11_max_db": -5.0,
                "s21_min_db": -12.0,
                "fidelity_tier": "helm",
                "real_solver": True,
            },
        )
        res = explain_search(store, SearchQuery(text="2400 MHz S11 <= -15 dB BW >= 10%", limit=5), mode="word")
        assert res["hits"]
        assert res["hits"][0]["asset_id"] == good_id
        assert res["xray"]["rf_constraints"]["f_ghz"] == pytest.approx(2.4)
    finally:
        store.close()


# ------------------------------------------------------------------ Item 5
def test_v090_prior_export_unified_buckingham_pi(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "pi_unified.sqlite3")
    try:
        _insert_facet_asset(
            store,
            "wpd_2g4.json",
            fields={
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": {"name": "FR4", "er": 4.4, "h_mm": 1.6},
                "params": {"arm_len_mm": 17.5, "w_mm": 3.0},
                "s11_max_db": -20.0,
                "cost": 0.1,
                "solver": "helm",
                "fidelity_tier": "helm",
                "real_solver": True,
                "feasible": True,
                "contract_audit": {"physics_verified": True},
            },
        )
        spec = build_prior_spec(
            store,
            "wilkinson_power_divider",
            f0_ghz=10.0,
            substrate="RO4350B",
            er=3.66,
            h_mm=0.508,
        )
        assert spec["cross_band_projected"] is True
        assert spec["fallback"] is True
        assert "arm_len_mm" in spec["optuna_search_space"]
        assert spec["optuna_search_space"]["w_mm"]["cross_band_projected"] is True
        assert spec["diverse_seeds"][0]["params"]["arm_len_mm"] < 17.5
        assert "pi_projection" in spec
    finally:
        store.close()


# ------------------------------------------------------------------ Item 6
def test_v090_hammerstad_jensen_constant_z0_scaling(tmp_path: Path) -> None:
    # 50-ohm line on FR4 (er=4.4) vs Alumina (er=9.8): constant Z0 requires smaller W/h on Alumina!
    u_fr4 = dim.hammerstad_jensen_u_for_z0(50.0, 4.4)
    z_check = dim.hammerstad_jensen_z0(u_fr4, 4.4)
    assert z_check == pytest.approx(50.0, rel=1e-6)

    u_alumina, z_src = dim.hammerstad_jensen_scale_u(u_fr4, 4.4, 9.8)
    assert z_src == pytest.approx(50.0, rel=1e-6)
    assert u_alumina < u_fr4
    assert dim.hammerstad_jensen_z0(u_alumina, 9.8) == pytest.approx(50.0, rel=1e-6)

    store = Store.open(tmp_path / "hj_scale.sqlite3")
    try:
        _insert_facet_asset(
            store,
            "ms_fr4.json",
            fields={
                "template_family": "microstrip_line",
                "band_ghz": [2.3, 2.5],
                "substrate": {"name": "FR4", "er": 4.4, "h_mm": 1.6},
                "params": {"line_len_mm": 18.0, "w_mm": round(u_fr4 * 1.6, 6)},
                "solver": "helm",
                "fidelity_tier": "helm",
                "real_solver": True,
                "feasible": True,
            },
        )
        res = dim.search_buckingham_pi_analogs(
            store,
            template="microstrip_line",
            target_f0_ghz=10.0,
            target_er=9.8,
            target_h_mm=0.635,
        )
        w_proj = res["analogs"][0]["projected_params"]["w_mm"]
        assert w_proj["basis"] == "hj_constant_z0"
        assert w_proj["ratio"] == pytest.approx(u_alumina, rel=1e-4)
        assert w_proj["z0_ohm"] == pytest.approx(50.0, abs=0.05)
    finally:
        store.close()


# ------------------------------------------------------------------ Item 7
def test_v090_waveforms_phase_aware_search(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "wf_phase.sqlite3")
    try:
        freqs = [1e9 + i * 1e8 for i in range(21)]
        s11 = [-12.0 - 8.0 * math.exp(-((i - 10) / 3.0) ** 2) for i in range(21)]
        ph_in = [0.1 * i for i in range(21)]
        ph_anti = [p + math.pi for p in ph_in]

        aid_match = _insert_facet_asset(store, "m.s1p", kind="s_param", fields={})
        aid_anti = _insert_facet_asset(store, "a.s1p", kind="s_param", fields={})
        aid_nophase = _insert_facet_asset(store, "n.s1p", kind="s_param", fields={})

        wf.store_signature(store, aid_match, wf.extract_waveform_signature(freqs, s11_db=s11, s11_phase_rad=ph_in, n_ports=1))
        wf.store_signature(store, aid_anti, wf.extract_waveform_signature(freqs, s11_db=s11, s11_phase_rad=ph_anti, n_ports=1))
        wf.store_signature(store, aid_nophase, wf.extract_waveform_signature(freqs, s11_db=s11, s11_phase_rad=None, n_ports=1))

        hits = wf.search_by_curve(
            store,
            freqs,
            s11_db=s11,
            s11_phase_rad=ph_in,
            phase_aware=True,
            phase_weight=0.4,
            limit=5,
        )
        by_id = {h["asset_id"]: h for h in hits}
        assert hits[0]["asset_id"] == aid_match
        assert by_id[aid_match]["phase_compared"] is True
        assert by_id[aid_match]["phase_rmse_rad"] == pytest.approx(0.0, abs=1e-3)
        assert by_id[aid_anti]["phase_compared"] is True
        assert by_id[aid_anti]["score"] < by_id[aid_match]["score"]
        assert by_id[aid_nophase]["phase_compared"] is False
    finally:
        store.close()


# ------------------------------------------------------------------ Item 8
def test_v090_rational_fingerprint_normalize_band() -> None:
    fp_2g4 = {
        "fingerprint_summary": {"dominant_f0_hz": 2.4e9, "dominant_q": 25.0},
        "poles": [{"f0_hz": 2.4e9, "q": 25.0}, {"f0_hz": 2.64e9, "q": 20.0}],
        "zeros": [{"f_zero_hz": 2.04e9}, {"f_zero_hz": 2.88e9}],
    }
    # Identical topology scaled by 4x to 9.6 GHz
    fp_9g6 = {
        "fingerprint_summary": {"dominant_f0_hz": 9.6e9, "dominant_q": 25.0},
        "poles": [{"f0_hz": 9.6e9, "q": 25.0}, {"f0_hz": 10.56e9, "q": 20.0}],
        "zeros": [{"f_zero_hz": 8.16e9}, {"f_zero_hz": 11.52e9}],
    }
    raw = rfp.compare_rational_fingerprints(fp_2g4, fp_9g6, normalize_band=False)
    norm = rfp.compare_rational_fingerprints(fp_2g4, fp_9g6, normalize_band=True)
    assert raw["similarity"] == pytest.approx(0.55, abs=1e-5)
    assert norm["normalized_band"] is True
    assert norm["freq_scale_ratio"] == pytest.approx(4.0)
    assert norm["similarity"] == pytest.approx(1.0, abs=1e-5)
    assert norm["similarity"] > raw["similarity"]


# ------------------------------------------------------------------ Item 9
def test_v090_contract_bridge_audit_rfpack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = cb.audit_rfpack(tmp_path / "nope.rfpack.zip")
    assert missing["available"] is False and missing["source"] == "missing_file"

    dummy = tmp_path / "sample.rfpack.zip"
    dummy.write_bytes(b"zip")
    monkeypatch.setattr(cb.shutil, "which", lambda _name: None)
    absent = cb.audit_rfpack(dummy)
    assert absent["available"] is False and absent["physics_verified"] is None

    monkeypatch.setattr(cb.shutil, "which", lambda _name: "rfauto-contract")
    monkeypatch.setattr(
        cb.subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=["rfauto-contract"],
            returncode=0,
            stdout=json.dumps({"ok": True, "overall_status": "PASS", "physics_verified": True}),
            stderr="",
        ),
    )
    ok = cb.audit_rfpack(dummy)
    assert ok["available"] is True and ok["valid"] is True and ok["physics_verified"] is True


# ------------------------------------------------------------------ Item 10
def test_v090_eval_stratified_and_lobo_analogs(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "eval_lobo.sqlite3")
    try:
        a1 = _insert_facet_asset(
            store,
            "wpd_2p4.json",
            title="wilkinson 2.4 GHz design",
            text="wilkinson power divider 2.4 GHz RO4350B",
            fields={
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": {"name": "RO4350B", "er": 3.66, "h_mm": 0.508},
                "params": {"arm_len_mm": 16.3, "w_mm": 1.1},
                "solver": "helm",
                "fidelity_tier": "helm",
                "real_solver": True,
                "feasible": True,
            },
        )
        _insert_facet_asset(
            store,
            "wpd_4p8.json",
            title="wilkinson 4.8 GHz design",
            text="wilkinson power divider 4.8 GHz RO4350B",
            fields={
                "template_family": "wilkinson_power_divider",
                "band_ghz": [4.6, 5.0],
                "substrate": {"name": "RO4350B", "er": 3.66, "h_mm": 0.508},
                "params": {"arm_len_mm": 8.15, "w_mm": 1.1},
                "solver": "helm",
                "fidelity_tier": "helm",
                "real_solver": True,
                "feasible": True,
            },
        )
        assert a1
        cases = [
            {
                "number": 1,
                "query": "wilkinson 2.4 GHz",
                "query_class": "parametric",
                "expect": {"file": "wpd_2p4.json"},
                "unanswerable": False,
            },
            {
                "number": 2,
                "query": "quantum flux capacitor banana",
                "query_class": "ood",
                "expect": {},
                "unanswerable": True,
            },
        ]
        rep = ev.evaluate(store, cases, k=5, mode="word")
        assert set(rep["by_query_class"]) == {"ood", "parametric"}
        assert rep["by_query_class"]["parametric"]["recall_at_k"] == 1.0
        assert rep["by_query_class"]["ood"]["unanswerable_abstention_rate"] == 1.0

        lobo = et.evaluate_lobo_analogs(store, template="wilkinson_power_divider", dispersive=True)
        assert lobo["protocol"] == "leave_one_band_out"
        assert lobo["n_evaluated"] == 2
        assert lobo["median_rel_error"] is not None
        assert lobo["median_rel_error"] < 0.05
    finally:
        store.close()


# ------------------------------------------------------------------ Item 11
def test_v090_hard_invariants() -> None:
    assert __version__ == "0.11.0"
    assert SCHEMA_VERSION == 16

    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproj["project"]["version"] == "0.11.0"
    assert len(pyproj["project"]["dependencies"]) == 2

    top_py = [p for p in (REPO_ROOT / "src" / "design_kb").iterdir() if p.is_file() and p.suffix == ".py"]
    assert len(top_py) == 78

    srv = build_server(REPO_ROOT, profile="full")
    srv_names = set(srv._tool_manager._tools.keys())
    assert len(COMPACT_TOOLS) == 7
    assert len(srv_names) == 52
    assert len(TOOL_META) == 52
    assert len(_EXPLICIT_TOOL_CATEGORIES) == 52
    assert srv_names == set(TOOL_META.keys()) == set(_EXPLICIT_TOOL_CATEGORIES.keys())

    readme_zh = (REPO_ROOT / "README_zh.md").read_text(encoding="utf-8")
    assert "全链路" not in readme_zh

    s1 = (REPO_ROOT / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    s2 = (REPO_ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert s1 == s2
