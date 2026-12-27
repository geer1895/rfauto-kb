from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from design_kb.connectors import ansys, archive, images, pcb_exchange, pdf
from design_kb.connectors.ads import OLE_MAGIC, AdsConnector
from design_kb.connectors.ipc2581 import Ipc2581Connector
from design_kb.contracts import ExtractContext, FileRecord, Level


def _ctx(path: Path, home: Path, **settings) -> ExtractContext:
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
    return ExtractContext(rec, home / "tmp" / "w", home / "derived" / "w", settings)


def _assert_json_safe(drafts: list) -> None:
    for draft in drafts:
        assert json.loads(json.dumps(draft.fields, allow_nan=False)) == draft.fields
        json.dumps(draft.evidence, allow_nan=False)


# ------------------------------------------------------------------------- ADS
def test_ads_wrk_xml_and_text(tmp_path: Path) -> None:
    conn = AdsConnector()
    assert conn.id == "ads" and conn.extensions == ("wrk", "dsn", "ds", "subst")

    xml_wrk = tmp_path / "pa_2g4.wrk"
    xml_wrk.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<workspace name="PA_2G4_Demo">
  <library name="pa_lib" path="./pa_lib"/>
  <library name="rf_passive_lib" path="./rf_passive_lib"/>
  <cell name="doherty_stage" lib="pa_lib"/>
  <cell name="wilkinson_2g4" lib="pa_lib"/>
  <substrate name="ro4350b_20mil.subst"/>
  <comment>Two-stage 2.4 GHz Doherty PA workspace</comment>
</workspace>
""",
        encoding="utf-8",
    )
    (draft,) = list(conn.extract(_ctx(xml_wrk, tmp_path / "home")))
    _assert_json_safe([draft])
    assert draft.kind == "ads_project"
    assert draft.level == Level.PARSED
    assert draft.method == "deterministic"
    assert draft.fields["workspace_name"] == "PA_2G4_Demo"
    assert draft.fields["libraries"] == ["pa_lib", "rf_passive_lib"]
    assert draft.fields["cells"] == ["doherty_stage", "wilkinson_2g4"]
    assert draft.fields["substrates"] == ["ro4350b_20mil.subst"]
    assert "Two-stage 2.4 GHz Doherty PA workspace" in draft.fields["comments"]

    txt_wrk = tmp_path / "filter.wrk"
    txt_wrk.write_text(
        """# Bandpass filter workspace
WORKSPACE BPF_5G8
DEFINE filter_lib ./filter_lib
CELL coupled_line_bpf
SUBSTRATE taconic_rf35.subst
""",
        encoding="utf-8",
    )
    (tdraft,) = list(conn.extract(_ctx(txt_wrk, tmp_path / "home2")))
    assert tdraft.kind == "ads_project" and tdraft.level == Level.PARSED
    assert tdraft.fields["workspace_name"] == "BPF_5G8"
    assert tdraft.fields["libraries"] == ["filter_lib"]
    assert tdraft.fields["cells"] == ["coupled_line_bpf"]
    assert tdraft.fields["substrates"] == ["taconic_rf35.subst"]
    assert "Bandpass filter workspace" in tdraft.fields["comments"]

    # XXE bomb rejected cleanly
    xxe = tmp_path / "bomb.wrk"
    xxe.write_text(
        '<?xml version="1.0"?><!DOCTYPE workspace [<!ENTITY a "boom">]><workspace name="&a;"/>',
        encoding="utf-8",
    )
    (xdraft,) = list(conn.extract(_ctx(xxe, tmp_path / "home3")))
    assert xdraft.level == Level.CATALOG
    assert "declares XML entities" in xdraft.fields["note"]

    # Empty file raises ValueError
    empty = tmp_path / "empty.wrk"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        list(conn.extract(_ctx(empty, tmp_path / "home4")))


def test_ads_dsn_text_and_binary(tmp_path: Path) -> None:
    conn = AdsConnector()

    text_dsn = tmp_path / "lna.dsn"
    text_dsn.write_text(
        """VAR f0 = 2.4 GHz
VAR Z0 = 50
MSUB MSub1 H=0.508 mm Er=3.48 TanD=0.0037
Substrate RO4350B
Component R1 R 50 Ohm
Component C1 C 10 pF
PORT P1 50 Ohm
Term Term1 Num=1 Z=50 Ohm
""",
        encoding="utf-8",
    )
    (draft,) = list(conn.extract(_ctx(text_dsn, tmp_path / "home")))
    _assert_json_safe([draft])
    assert draft.kind == "ads_project"
    assert draft.level == Level.PARSED
    assert draft.fields["variables"] == {"f0": "2.4 GHz", "Z0": "50"}
    assert len(draft.fields["components"]) == 2
    assert len(draft.fields["ports"]) == 2
    assert len(draft.fields["substrates"]) == 2

    # Binary OrCAD/Capture OLE schematic registered honestly at CATALOG
    bin_dsn = tmp_path / "capture.dsn"
    bin_dsn.write_bytes(OLE_MAGIC + b"\x00\x01binary schematic payload" * 8)
    (bdraft,) = list(conn.extract(_ctx(bin_dsn, tmp_path / "home2")))
    assert bdraft.kind == "em_project"
    assert bdraft.level == Level.CATALOG
    assert bdraft.fields["binary"] is True
    assert "OLE" in bdraft.fields["note"]

    # Text without ADS tokens falls back honestly to CATALOG
    plain_dsn = tmp_path / "notes.dsn"
    plain_dsn.write_text("just a generic text description\n", encoding="utf-8")
    (pdraft,) = list(conn.extract(_ctx(plain_dsn, tmp_path / "home3")))
    assert pdraft.kind == "ads_project"
    assert pdraft.level == Level.CATALOG


def test_ads_ds_ascii_header_and_opaque_binary(tmp_path: Path) -> None:
    conn = AdsConnector()

    header_ds = tmp_path / "sparam.ds"
    header_ds.write_bytes(
        b"DS\x01\x02Keysight ADS 2024 Update 1\x00"
        b"Indep freq\x00Dep S[1,1]\x00Dep S[2,1]\x00Freq GHz\x00"
        + bytes(range(128, 256)) * 4
    )
    (draft,) = list(conn.extract(_ctx(header_ds, tmp_path / "home")))
    _assert_json_safe([draft])
    assert draft.kind == "ads_project"
    assert draft.level == Level.PARSED
    assert draft.fields["runtime_required"] is True
    assert "ADS 2024" in draft.fields["ads_version"]
    assert "freq" in draft.fields["indep"]
    assert "S[1,1]" in draft.fields["s_params"]
    assert "S[2,1]" in draft.fields["s_params"]

    opaque_ds = tmp_path / "opaque.ds"
    opaque_ds.write_bytes(bytes(range(128, 256)) * 20)
    (odraft,) = list(conn.extract(_ctx(opaque_ds, tmp_path / "home2")))
    assert odraft.kind == "ads_project"
    assert odraft.level == Level.CATALOG
    assert odraft.fields["runtime_required"] is True


# -------------------------------------------------------------------- IPC-2581
IPC2581_XML = """<?xml version="1.0" encoding="UTF-8"?>
<IPC-2581 revision="C" xmlns="http://webstds.ipc.org/2581">
  <Content roleRef="Owner">
    <LayerRef name="L1_TOP"/>
  </Content>
  <Ecad name="RF_Carrier_RevB">
    <CadData>
      <Layer name="L1_TOP" layerFunction="SIGNAL"/>
      <Layer name="DIEL_1" layerFunction="DIELECTRIC"/>
      <Layer name="L2_GND" layerFunction="PLANE"/>
      <Spec name="SPEC_RO4350B">
        <Dielectric material="RO4350B" dielectricConstant="3.48" lossTangent="0.0037" thickness="0.508"/>
        <Impedance type="SINGLE_ENDED" value="50" tolerance="5" layerRef="L1_TOP" unit="ohm"/>
      </Spec>
      <Stackup name="MainStackup">
        <StackupGroup name="Primary">
          <StackupLayer layerOrGroupRef="L1_TOP" thickness="0.035" material="Copper"/>
          <StackupLayer layerOrGroupRef="DIEL_1" thickness="0.508">
            <SpecRef id="SPEC_RO4350B"/>
          </StackupLayer>
          <StackupLayer layerOrGroupRef="L2_GND" thickness="0.035" material="Copper"/>
        </StackupGroup>
      </Stackup>
      <Step name="PCB_Step">
        <Component refDes="U1" part="LNA_IC" packageRef="QFN16" layerRef="L1_TOP"/>
        <Component refDes="R1" part="50R" packageRef="R0402" layerRef="L1_TOP"/>
        <LogicalNet name="RF_IN"/>
        <LogicalNet name="GND"/>
        <PhyNet name="VCC_3V3"/>
      </Step>
    </CadData>
  </Ecad>
</IPC-2581>
"""


def test_ipc2581_cvg_and_xml_and_guards(tmp_path: Path) -> None:
    conn = Ipc2581Connector()
    assert conn.id == "ipc2581" and conn.extensions == ("cvg", "xml")

    cvg = tmp_path / "carrier.cvg"
    cvg.write_text(IPC2581_XML, encoding="utf-8")
    assert conn.accepts(cvg) is True

    (draft,) = list(conn.extract(_ctx(cvg, tmp_path / "home")))
    _assert_json_safe([draft])
    assert draft.kind == "pcb_stackup"
    assert draft.level == Level.PARSED
    assert draft.method == "deterministic"
    assert draft.fields["revision"] == "C"
    assert draft.fields["board_name"] == "RF_Carrier_RevB"
    stackup = draft.fields["stackup"]
    assert len(stackup) == 3
    diel = stackup[1]
    assert diel["name"] == "DIEL_1"
    assert diel["type"] == "DIELECTRIC"
    assert diel["material"] == "RO4350B"
    assert diel["thickness"] == 0.508
    assert diel["er"] == 3.48
    assert diel["tan_delta"] == 0.0037
    assert draft.fields["impedance_constraints"][0]["value"] == 50
    assert [c["ref"] for c in draft.fields["components"]] == ["U1", "R1"]
    assert draft.fields["nets"] == ["RF_IN", "GND", "VCC_3V3"]

    ipc_xml = tmp_path / "carrier_ipc.xml"
    ipc_xml.write_text(IPC2581_XML, encoding="utf-8")
    assert conn.accepts(ipc_xml) is True
    (xdraft,) = list(conn.extract(_ctx(ipc_xml, tmp_path / "home2")))
    assert xdraft.kind == "pcb_stackup" and xdraft.level == Level.PARSED

    # Generic XML must be rejected by accepts()
    generic_xml = tmp_path / "config.xml"
    generic_xml.write_text('<?xml version="1.0"?><config><item key="a"/></config>', encoding="utf-8")
    assert conn.accepts(generic_xml) is False

    # XXE bomb rejected cleanly
    xxe = tmp_path / "bomb.cvg"
    xxe.write_text(
        '<?xml version="1.0"?><!DOCTYPE IPC-2581 [<!ENTITY x "boom">]><IPC-2581 revision="B"/>',
        encoding="utf-8",
    )
    (bdraft,) = list(conn.extract(_ctx(xxe, tmp_path / "home3")))
    assert bdraft.level == Level.CATALOG
    assert "declares XML entities" in bdraft.fields["note"]


# ------------------------------------------------ Legacy HFSS, ZAP, Gerber/Drill
def test_legacy_hfss_parsed_statically(tmp_path: Path) -> None:
    conn = ansys.AnsysConnector()
    assert "hfss" in conn.extensions

    hfss_file = tmp_path / "patch_legacy.hfss"
    hfss_file.write_text(
        """$begin 'AnsoftProject'
\tName='PatchLegacy'
\tFileVersion='2.0'
\t$begin 'Materials'
\t\t$begin 'copper'
\t\t$end 'copper'
\t$end 'Materials'
\t$begin 'HFSSModel'
\t\tName='PatchAnt'
\t\tSolutionType='DrivenModal'
\t\t$begin 'Boundaries'
\t\t\t$begin 'Port1'
\t\t\t\tBoundType='Wave Port'
\t\t\t$end 'Port1'
\t\t$end 'Boundaries'
\t$end 'HFSSModel'
$end 'AnsoftProject'
""",
        encoding="utf-8",
    )
    drafts = list(conn.extract(_ctx(hfss_file, tmp_path / "home")))
    _assert_json_safe(drafts)
    assert drafts[0].kind == "em_project" and drafts[0].level == Level.PARSED
    assert drafts[0].fields["project"] == "PatchLegacy"
    assert drafts[1].kind == "design" and drafts[1].fields["design"] == "PatchAnt"
    assert drafts[1].fields["excitations"] == ["Port1"]


def test_zap_zip_expander(tmp_path: Path) -> None:
    exp = archive.ZipExpander()
    assert "zap" in exp.extensions

    zap_path = tmp_path / "workspace.zap"
    with zipfile.ZipFile(zap_path, "w") as zf:
        zf.writestr("proj/demo.wrk", "<workspace name='Demo'/>")
        zf.writestr("proj/notes.bin", b"0123")

    ctx = _ctx(zap_path, tmp_path / "home", interesting={"wrk"})
    items = list(exp.expand(ctx))
    assert any(isinstance(it, tuple) and it[1] == "proj/demo.wrk" for it in items)


def test_expanded_gerber_and_excellon_extensions(tmp_path: Path) -> None:
    gerber_conn = pcb_exchange.GerberConnector()
    for ext in ("gto", "gtp", "gko", "g1", "gm1", "pho", "art"):
        assert ext in gerber_conn.extensions

    excellon_conn = pcb_exchange.ExcellonConnector()
    for ext in ("drl", "xln", "exc", "ncd"):
        assert ext in excellon_conn.extensions

    sample_gerber = "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.200000*%\nD10*\nX1000000Y1000000D03*\nM02*\n"
    for ext in ("gto", "gtp", "gko", "g1"):
        gf = tmp_path / f"layer.{ext}"
        gf.write_text(sample_gerber, encoding="utf-8")
        (draft,) = list(gerber_conn.extract(_ctx(gf, tmp_path / f"hg_{ext}")))
        assert draft.kind == "gerber" and draft.level == Level.PARSED
        assert ext in draft.tags

    xln = tmp_path / "holes.xln"
    xln.write_text("M48\nMETRIC,TZ\nT01C0.500\n%\nT01\nX10.0Y10.0\nM30\n", encoding="utf-8")
    (ddraft,) = list(excellon_conn.extract(_ctx(xln, tmp_path / "hd")))
    assert ddraft.kind == "drill" and ddraft.level == Level.PARSED
    assert "xln" in ddraft.tags


# ----------------------------------------------------------- SVG & PDF RF hints
def test_svg_rf_plot_hints(tmp_path: Path) -> None:
    plot_svg = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300" viewBox="0 0 400 300">
  <title>S11 Return Loss</title>
  <text x="200" y="290">Frequency (GHz)</text>
  <text x="10" y="150">S11 (dB)</text>
  <text x="40" y="270">1.0</text>
  <text x="360" y="270">5.0</text>
  <text x="25" y="250">-40</text>
  <text x="25" y="40">0</text>
  <polyline points="40,100 200,220 360,90" fill="none" stroke="blue"/>
  <path d="M40 120 L200 180 L360 110" fill="none" stroke="red"/>
</svg>
"""
    hints = images._extract_rf_plot_hints(plot_svg)
    assert hints is not None
    assert hints["derived"] is True
    assert hints["not_a_solver_result"] is True
    assert hints["n_polylines"] == 1
    assert hints["n_paths"] == 1
    assert hints["n_traces"] == 2
    assert hints["tick_min"] == -40.0
    assert hints["tick_max"] == 5.0
    assert any(tok.lower() == "s11" for tok in hints["labels"])
    assert any(tok.lower() == "ghz" for tok in hints["labels"])

    svg_file = tmp_path / "s11_plot.svg"
    svg_file.write_text(plot_svg, encoding="utf-8")
    (draft,) = list(images.SvgConnector().extract(_ctx(svg_file, tmp_path / "home")))
    _assert_json_safe([draft])
    assert draft.fields["derived"]["plot_hints"]["n_traces"] == 2

    # Non-plot SVG produces no plot_hints / derived field
    plain_svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/><text>PORT 1</text></svg>'
    assert images._extract_rf_plot_hints(plain_svg) is None
    plain_file = tmp_path / "plain.svg"
    plain_file.write_text(plain_svg, encoding="utf-8")
    (pdraft,) = list(images.SvgConnector().extract(_ctx(plain_file, tmp_path / "home2")))
    assert "derived" not in pdraft.fields


def test_pdf_rf_figure_hints(tmp_path: Path) -> None:
    caption = "Fig. 3. Measured S11 and S21 across 2.3-2.5 GHz showing -18.5 dB return loss, VSWR < 1.3, and gain of 8.2 dBi."
    hints = pdf._extract_rf_figure_hints(caption)
    assert hints is not None
    assert hints["derived"] is True
    assert hints["not_a_solver_result"] is True
    assert "2.3-2.5 GHz" in hints["frequencies"]
    assert "S11" in hints["s_parameters"] and "S21" in hints["s_parameters"]
    assert "-18.5 dB" in hints["db_values"]
    assert "1.3" in hints["vswr_values"]
    assert "8.2 dBi" in hints["gain_values"]

    assert pdf._extract_rf_figure_hints("Figure 1.2 Layout of a two-stage divider.") is None

    # End-to-end PDF test when pypdfium2 + reportlab are available
    if pdf.library("pypdfium2") is None:
        return
    try:
        from pdfkit import PdfPage, Text, build_pdf, text_image
    except ImportError:
        return

    src = build_pdf(
        tmp_path / "rf_fig.pdf",
        [
            PdfPage(
                text=[
                    Text(72, 720, "Measured Results", 16, bold=True),
                    Text(72, 690, "Measured S-parameters of the fabricated antenna over the ISM band."),
                    Text(72, 200, "Figure 1. Measured S11 at 2.4 GHz (-21 dB) and S32 isolation."),
                ],
                image=text_image(["S11 plot", "2.4 GHz"]),
                image_box=(72, 230, 500, 620),
            )
        ],
    )
    figs = [d for d in pdf.PdfConnector().extract(_ctx(src, tmp_path / "home_pdf", ocr=False)) if d.kind == "figure"]
    assert len(figs) == 1
    fh = figs[0].fields["rf_figure_hints"]
    assert fh["derived"] is True and fh["not_a_solver_result"] is True
    assert "2.4 GHz" in fh["frequencies"]
    assert "S11" in fh["s_parameters"] and "S32" in fh["s_parameters"]
    assert "-21 dB" in fh["db_values"]
