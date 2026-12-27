"""Tests for Wave 12A: temporal cognitive memory, deterministic consolidation,
graph explanation paths, and zero-license static EDA parsers."""

from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.connectors import SonnetConnector, default_registry, pcb
from design_kb.connectors.ansys import AnsysConnector, _parse_aedt_text
from design_kb.connectors.sonnet import parse_sonnet_text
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
