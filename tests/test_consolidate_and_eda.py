"""Tests for Wave 12A: temporal cognitive memory, deterministic consolidation,
graph explanation paths, and zero-license static EDA parsers."""

from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.connectors import SonnetConnector, default_registry, pcb
from design_kb.connectors.ansys import AnsysConnector, _parse_aedt_text
from design_kb.connectors.sonnet import parse_sonnet_text
from design_kb.consolidate import consolidate_library, consolidate_template
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord, Level
from design_kb.graph import build as build_graph
from design_kb.graph import explain_path, neighbors, ppr_expand
from design_kb.memory import (
    add_note,
    notes_for,
    record_note_outcome,
    supersede_note,
)
from design_kb.store import Store


def _ctx(path: Path, home: Path) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="r",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp" / "w", home / "derived" / "w", {})


# ----------------------------------------------------------------- memory v9
def test_temporal_note_outcomes_and_states(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    run_id, sec_id = store.replace_assets(
        "f1",
        [
            AssetDraft(
                kind="design_run",
                title="wilkinson run 1",
                locator="run",
                text="wilkinson run r1",
                fields={"run_id": "r1", "template_family": "wilkinson_power_divider"},
            ),
            AssetDraft(
                kind="section",
                title="notes",
                locator="s1",
                text="arm_len_mm = 18.1 lowers insertion loss at 2.4 GHz.",
            ),
        ],
        content_sha256="sha1",
        connector_id="test",
        connector_version="1",
    )
    store.commit()

    n1 = add_note(
        store,
        "arm_len_mm 18.1 works well",
        [{"asset_id": sec_id, "quote": "arm_len_mm = 18.1"}],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
    )
    assert n1["confidence_state"] == "active"
    assert n1["valid_from"] is not None
    assert n1["validated_count"] == 0 and n1["refuted_count"] == 0

    v1 = record_note_outcome(store, n1["note_id"], validated=True, run_id="r1", notes="passed S11")
    assert v1["confidence_state"] == "validated"
    assert v1["validated_count"] == 1 and v1["refuted_count"] == 0
    assert v1["receipt_id"]

    # Equal refuted_count >= validated_count transitions to contested
    r1 = record_note_outcome(store, n1["note_id"], validated=False, notes="failed on ro4350")
    assert r1["confidence_state"] == "contested"
    assert r1["validated_count"] == 1 and r1["refuted_count"] == 1

    # Durable outcome_receipts rows persisted (2 distinct rows even with one run_id empty)
    receipts = store.list_outcome_receipts(source_asset_id=f"note:{n1['note_id']}")
    assert len(receipts) == 2
    assert {row["outcome"] for row in receipts} == {"validated_by", "refuted_by"}
    assert any(row["target_asset_id"] == run_id for row in receipts)

    # Supersede old note with an existing new note
    n2 = add_note(
        store,
        "Revised rule: arm_len_mm 18.1 applies only to FR-4.",
        [{"asset_id": sec_id, "quote": "lowers insertion loss"}],
        scope_template="wilkinson_power_divider",
    )
    retired = supersede_note(store, n1["note_id"], n2["note_id"], reason="substrate narrowed")
    assert retired["status"] == "superseded"
    assert retired["confidence_state"] == "superseded"
    assert retired["superseded_by"] == n2["note_id"]
    assert retired["valid_until"] is not None
    assert [n["note_id"] for n in notes_for(store, template="wilkinson")] == [n2["note_id"]]
    assert notes_for(store, template="wilkinson")[0]["confidence_state"] == "active"

    # Graph rebuild preserves receipt edges (non-self-loop receipt targets)
    build_graph(store)
    assert store.edges_from([f"note:{n1['note_id']}"], rel="validated_by")
    store.close()


# --------------------------------------------------------------- consolidate
def test_consolidate_template_and_library(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "cons.sqlite3")
    drafts = [
        AssetDraft(
            kind="design_run",
            title=f"run {i}",
            locator=f"run:{i}",
            text=f"wilkinson run r{i}",
            fields={
                "run_id": f"r{i}",
                "template_family": "wilkinson_power_divider",
                "cost": cost,
                "feasible": feas,
                "status": status,
                "s11_max_db": s11,
                "params": {"arm_len_mm": arm},
            },
        )
        for i, (cost, feas, status, s11, arm) in enumerate([
            (10.0, False, "s11_miss", -8.0, 10.0),
            (6.0, False, "s11_miss", -11.0, 12.0),
            (8.0, False, "bw_narrow", -9.5, 16.0),
            (2.0, True, "ok", -18.5, 18.0),
        ])
    ]
    drafts.append(
        AssetDraft(
            kind="s_param",
            title="curve r3",
            locator="sp:r3",
            text="wilkinson s3p",
            fields={"run_id": "r3", "template_family": "wilkinson_power_divider", "s11_max_db": -18.5},
        )
    )
    drafts.append(
        AssetDraft(
            kind="eval_point",
            title="eval 0",
            locator="ev:0",
            text="wilkinson trial 0",
            fields={"run_id": "r3", "template_family": "wilkinson_power_divider", "cost": 2.0},
        )
    )
    drafts.append(
        AssetDraft(
            kind="design_run",
            title="patch run",
            locator="patch:0",
            text="patch antenna",
            fields={"run_id": "p0", "template_family": "patch_antenna", "cost": 5.0, "status": "ok"},
        )
    )
    drafts.append(
        AssetDraft(
            kind="section",
            title="note src",
            locator="s1",
            text="Always check isolation resistor value.",
        )
    )
    ids = store.replace_assets(
        "f_all", drafts, content_sha256="sha", connector_id="test", connector_version="1"
    )
    store.commit()
    note = add_note(
        store,
        "Check isolation resistor.",
        [{"asset_id": ids[-1], "quote": "check isolation resistor"}],
        scope_template="wilkinson_power_divider",
    )
    record_note_outcome(store, note["note_id"], validated=False, notes="contradicted")

    report = consolidate_template(store, "wilkinson")
    assert report["schema"] == "dkb.consolidate.v1"
    assert report["derived"] is True
    assert report["not_a_solver_result"] is True
    assert report["n_runs"] == 4
    assert report["n_eval_points"] == 1
    assert report["n_s_params"] == 1
    # Running best cost improves 10.0 -> 6.0 -> 2.0 (8.0 skipped)
    assert [step["cost"] for step in report["best_cost_timeline"]] == [10.0, 6.0, 2.0]
    assert report["top_failure_clusters"][0] == {"cluster": "s11_miss", "count": 2}
    assert report["notes_summary"]["contested"] == 1
    assert len(report["notes_summary"]["contested_warnings"]) == 1
    assert report["outcome_receipts_summary"]["refuted"] == 1
    assert report["empirical_jacobian"] is None or report["empirical_jacobian"]["schema"] == "dkb.jacobian.v1"
    assert report["parameter_drift_alert"]["detected"] is True
    assert report["parameter_drift_alert"]["drifts"][0]["param"] == "arm_len_mm"

    lib_report = consolidate_library(store, limit_templates=10)
    assert lib_report["derived"] is True and lib_report["not_a_solver_result"] is True
    assert lib_report["n_templates"] == 2
    assert lib_report["templates"][0]["template"] == "wilkinson_power_divider"

    # Fake-tier exclusion + exact SQL GROUP BY counts even when max_points is tiny.
    fake_drafts = [
        AssetDraft(
            kind="eval_point",
            title=f"fake {i}",
            locator=f"fake:{i}",
            text=f"fake eval {i}",
            fields={
                "run_id": "rfake",
                "template_family": "wilkinson_power_divider",
                "fidelity_tier": "fake",
                "cost": 0.1,
            },
        )
        for i in range(6)
    ]
    store.replace_assets("f_fake", fake_drafts, content_sha256="shafake", connector_id="test", connector_version="1")
    store.commit()

    real_only = consolidate_template(store, "wilkinson", max_points=2)
    assert real_only["allow_fake"] is False
    assert real_only["excluded_fake"] == 6
    assert real_only["n_runs"] == 4
    assert real_only["n_eval_points"] == 1
    assert real_only["n_s_params"] == 1

    with_fake = consolidate_template(store, "wilkinson", max_points=2, allow_fake=True)
    assert with_fake["allow_fake"] is True
    assert with_fake["excluded_fake"] == 0
    assert with_fake["n_eval_points"] == 7
    assert with_fake["n_s_params"] == 1
    store.close()


# ------------------------------------------------------------ explain_path
def test_explain_path_and_neighbors_path(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "g.sqlite3")
    tpl_id, run_id, curve_id, other_id = store.replace_assets(
        "f1",
        [
            AssetDraft(kind="template", title="tpl", locator="t", text="tpl", fields={"template": "wilk"}),
            AssetDraft(
                kind="design_run",
                title="run",
                locator="r",
                text="run",
                fields={"run_id": "r1", "template_family": "wilk"},
            ),
            AssetDraft(
                kind="s_param",
                title="curve",
                locator="c",
                text="curve",
                fields={"run_id": "r1", "template_family": "wilk", "file": "r1.s3p"},
            ),
            AssetDraft(kind="section", title="island", locator="i", text="isolated"),
        ],
        content_sha256="sha",
        connector_id="test",
        connector_version="1",
    )
    store.commit()
    build_graph(store)

    path = explain_path(store, run_id, curve_id, max_hops=4)
    assert path["found"] is True
    assert path["hops"] == 1
    assert path["nodes"] == [run_id, curve_id]
    assert path["edges"] == [{"src": run_id, "rel": "measured_by", "dst": curve_id}]
    assert path["summary"] == "design_run -> measured_by -> s_param"

    two_hop = explain_path(store, tpl_id, curve_id, max_hops=4)
    assert two_hop["found"] is True and two_hop["hops"] == 1 or two_hop["hops"] == 2

    miss = explain_path(store, run_id, other_id, max_hops=4)
    assert miss["found"] is False and miss["hops"] == -1 and miss["edges"] == []

    self_path = explain_path(store, run_id, run_id)
    assert self_path["found"] is True and self_path["hops"] == 0

    nbrs = neighbors(store, [run_id], hops=1)
    by_id = {n["id"]: n for n in nbrs["nodes"]}
    assert by_id[run_id]["path"] == []
    assert by_id[curve_id]["path"] == ["measured_by"]

    ppr = ppr_expand(store, [run_id], top_k=5)
    assert any(item.get("path_summary") for item in ppr)
    store.close()


# ------------------------------------------------------------ ansys static
SYNTHETIC_AEDT = """$begin 'AnsoftProject'
    Name='FilterDemo'
    ProductVersion='2025.1'
    $begin 'Materials'
        $begin 'Rogers RO4350 (tm)'
            permittivity='3.66'
        $end 'Rogers RO4350 (tm)'
    $end 'Materials'
    $begin 'HFSSModel'
        Name='BPF_2G4'
        SolutionType='Modal'
        $begin 'Stackup'
            $begin 'Layer'
                Name='Dielectric1'
                Type='dielectric'
                Material='Rogers RO4350 (tm)'
                Thickness='0.508mm'
                Permittivity='3.66'
            $end 'Layer'
        $end 'Stackup'
        $begin 'AnalysisSetups'
            $begin 'Setup1'
                MaxDeltaS=0.02
                $begin 'Sweeps'
                    $begin 'Sweep1'
                        Type='Interpolating'
                        RangeStart='1GHz'
                        RangeEnd='5GHz'
                        RangeCount=401
                    $end 'Sweep1'
                $end 'Sweeps'
            $end 'Setup1'
        $end 'AnalysisSetups'
    $end 'HFSSModel'
$end 'AnsoftProject'
"""


def test_aedt_static_extracts_sweeps_max_delta_s_and_stackup(tmp_path: Path) -> None:
    parsed = _parse_aedt_text(SYNTHETIC_AEDT.splitlines(), fallback_project="fallback")
    assert parsed is not None
    assert parsed["max_delta_s"] == pytest.approx(0.02)
    assert len(parsed["sweeps"]) == 1
    sw = parsed["sweeps"][0]
    assert sw["setup"] == "Setup1" and sw["name"] == "Sweep1"
    assert sw["start"] == "1GHz" and sw["stop"] == "5GHz" and sw["count"] == 401
    assert sw["sweep_type"] == "Interpolating"
    assert len(parsed["stackup_hints"]) == 1
    layer = parsed["stackup_hints"][0]
    assert layer["name"] == "Dielectric1"
    assert layer["material"] == "Rogers RO4350 (tm)"
    assert layer["thickness"] == "0.508mm"

    aedt_path = tmp_path / "filter.aedt"
    aedt_path.write_text(SYNTHETIC_AEDT, encoding="utf-8")
    root_draft, design_draft = list(AnsysConnector().extract(_ctx(aedt_path, tmp_path)))
    assert root_draft.level == Level.PARSED
    assert root_draft.fields["max_delta_s"] == pytest.approx(0.02)
    assert root_draft.fields["sweeps"][0]["start"] == "1GHz"
    assert design_draft.fields["max_delta_s"] == pytest.approx(0.02)
    assert design_draft.fields["stackup_hints"][0]["thickness"] == "0.508mm"


# ------------------------------------------------------------ kicad schematic
SYNTHETIC_SCH = """(kicad_sch (version 20231120) (generator "eeschema")
    (title_block (title "RF front end"))
    (lib_symbols
        (symbol "Device:R"
            (property "Reference" "R")
            (property "Value" "R")
        )
    )
    (label "RF_MID" (at 50 50 0))
    (global_label "RF_IN" (shape input) (at 20 50 0))
    (hierarchical_label "BIAS_3V3" (shape passive) (at 80 50 0))
    (symbol (lib_id "Device:R") (at 100 50 0)
        (property "Reference" "R5" (at 100 48 0))
        (property "Value" "50R" (at 100 52 0))
        (property "Footprint" "Resistor_SMD:R_0402" (at 100 54 0))
    )
    (symbol (lib_id "Device:C") (at 120 50 0)
        (property "Reference" "C1" (at 120 48 0))
        (property "Value" "10pF" (at 120 52 0))
    )
)
"""


def test_kicad_schematic_extracts_components_and_labels(tmp_path: Path) -> None:
    sch_path = tmp_path / "rf_front.kicad_sch"
    sch_path.write_text(SYNTHETIC_SCH, encoding="utf-8")
    drafts = list(pcb.KicadConnector().extract(_ctx(sch_path, tmp_path)))
    sheet, *parts = drafts
    assert sheet.kind == "schematic"
    assert sheet.fields["labels"] == ["RF_MID", "RF_IN", "BIAS_3V3"]
    assert sheet.fields["derived"]["n_labels"] == 3
    assert sheet.fields["symbols"][0]["footprint"] == "Resistor_SMD:R_0402"
    assert len(parts) == 2
    assert [p.kind for p in parts] == ["component", "component"]
    assert [p.locator for p in parts] == ["ref:R5", "ref:C1"]
    assert parts[0].fields["lib_id"] == "Device:R"
    assert parts[0].fields["footprint"] == "Resistor_SMD:R_0402"
    assert parts[0].parent == "root"
    assert "RF_IN" in sheet.text and "BIAS_3V3" in sheet.text


# ------------------------------------------------------------ sonnet .son
SYNTHETIC_SON = """! Synthetic Sonnet project for testing
FTYP SONPROJ 16
VER 17.52
DIM FREQ GHZ LNG MM
BOX 2 40.0 20.0 80 40 20 0
DIE "Air" 10.0 1.0 1.0 0.0 0.0
DIE "RO4350B" 0.508 3.66 1.0 0.0037 0.0
MET "Copper" 1 0.0 0.035
TECHLAY "TopMetal" 0
POR STD
NUM 1 50.0 0.0 0.0
POR STD
NUM 2 50.0 40.0 0.0
ABS 1.0 10.0
SWEEP LIN 1.0 10.0 0.1
"""


def test_sonnet_connector_parses_and_handles_corrupt(tmp_path: Path) -> None:
    parsed = parse_sonnet_text(SYNTHETIC_SON)
    assert parsed["header"]["version"] == "17.52"
    assert parsed["box"]["width"] == pytest.approx(40.0)
    assert parsed["box"]["length"] == pytest.approx(20.0)
    assert len(parsed["dielectrics"]) == 2
    assert parsed["dielectrics"][1]["er"] == pytest.approx(3.66)
    assert len(parsed["metals"]) == 2
    assert len(parsed["sweeps"]) == 2
    assert len(parsed["ports"]) == 2

    son_path = tmp_path / "coupler.son"
    son_path.write_text(SYNTHETIC_SON, encoding="utf-8")
    (draft,) = list(SonnetConnector().extract(_ctx(son_path, tmp_path)))
    assert draft.kind == "em_project"
    assert draft.level == Level.PARSED
    assert draft.method == "deterministic"
    assert draft.fields["n_dielectrics"] == 2
    assert draft.fields["n_ports"] == 2
    assert draft.fields["n_sweeps"] == 2
    assert "RO4350B" in draft.text

    # Registered in default_registry
    reg = default_registry()
    assert reg.resolve("son") is not None and reg.resolve("son").id == "sonnet"

    # Corrupt / binary files raise ValueError cleanly
    bad_bin = tmp_path / "corrupt.son"
    bad_bin.write_bytes(b"\x00\x01\x02garbage")
    with pytest.raises(ValueError, match="Sonnet file could not be read"):
        list(SonnetConnector().extract(_ctx(bad_bin, tmp_path)))

    bad_txt = tmp_path / "not_sonnet.son"
    bad_txt.write_text("hello world this is random text\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Sonnet file could not be read"):
        list(SonnetConnector().extract(_ctx(bad_txt, tmp_path)))
