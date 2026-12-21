"""Wave 27B dialect hardening tests: Gerber X2, Excellon, IPC-2581C, KiCad 8/9, Instrument, ADS."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from design_kb.connectors import ads, ipc2581, pcb, pcb_exchange
from design_kb.connectors.instrument import InstrumentTraceConnector
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.textutil import text_hash


def _ctx(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256=text_hash(path.name + str(stat.st_size)),
        root_id="test",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp" / "w", home / "derived" / "w", settings)


def _extract(connector, path: Path, home: Path) -> list:
    drafts = list(connector.extract(_ctx(path, home)))
    for draft in drafts:
        assert json.loads(json.dumps(draft.fields, allow_nan=False)) == draft.fields
        json.dumps(draft.evidence, allow_nan=False)
    return drafts


# -------------------------------------------------------------------- Gerber X2
def test_gerber_x2_metadata_searchable_and_redacted(tmp_path: Path) -> None:
    fake_unix_path = "/home/engineer/boards/rf_amp"
    gerber = "\r\n".join(
        [
            "%TF.FileFunction,Copper,L1,Top*%",
            "%TF.Part,Single*%",
            "%TF.CreationDate,2026-12-20T14:30:00+00:00*%",
            "%TF.GenerationSoftware,KiCad,Pcbnew,9.0.1*%",
            f"%TF.ProjectId,rf_carrier_v2,00000000-0000-4000-8000-000000000001,revC,{fake_unix_path}*%",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%ADD10C,0.200000*%",
            "D10*",
            "X1000000Y1000000D03*",
            "M02*",
        ]
    )
    src = tmp_path / "top.gtl"
    src.write_text(gerber, encoding="utf-8")
    (draft,) = _extract(pcb_exchange.GerberConnector(), src, tmp_path / "home")

    assert draft.level == Level.PARSED
    assert draft.fields["format"] == "Gerber X2"
    attrs = draft.fields["attributes"]
    assert attrs["Part"] == ["Single"]
    assert attrs["CreationDate"] == ["2026-12-20T14:30:00+00:00"]
    assert attrs["GenerationSoftware"] == ["KiCad", "Pcbnew", "9.0.1"]
    assert attrs["ProjectId"][0] == "rf_carrier_v2"
    assert attrs["ProjectId"][2] == "revC"
    assert attrs["ProjectId"][3] == "<path>"
    assert fake_unix_path not in attrs["ProjectId"][3]
    assert draft.fields["comments_redacted"] is True

    # Searchable text includes TF.Part, CreationDate, GenerationSoftware, ProjectId (redacted)
    assert "Single" in draft.text
    assert "2026-12-20T14:30:00+00:00" in draft.text
    assert "Pcbnew" in draft.text
    assert "9.0.1" in draft.text
    assert "rf_carrier_v2" in draft.text
    assert "revC" in draft.text
    assert fake_unix_path not in draft.text
    assert "<path>" in draft.text


def test_gerber_x2_windows_path_redaction(tmp_path: Path) -> None:
    fake_win_path = "X:" + "\\demo\\board.kicad_pcb"
    gerber = "\n".join(
        [
            "%TF.Part,Array*%",
            f"%TF.ProjectId,{fake_win_path},id1,1*%",
            "%FSLAX46Y46*%",
            "%MOMM*%",
            "%ADD10C,0.2*%",
            "D10*",
            "X0Y0D03*",
            "M02*",
        ]
    )
    src = tmp_path / "win.gtl"
    src.write_text(gerber, encoding="utf-8")
    (draft,) = _extract(pcb_exchange.GerberConnector(), src, tmp_path / "home")
    assert fake_win_path not in draft.text
    assert fake_win_path not in json.dumps(draft.fields)
    assert draft.fields["attributes"]["ProjectId"][0] == "<path>"
    assert draft.fields["comments_redacted"] is True


# --------------------------------------------------------------------- Excellon
@pytest.mark.parametrize(
    ("header_line", "expected_units", "expected_zeros", "expected_fmt"),
    [
        ("METRIC,TZ,000.000", "METRIC", "TZ", "000.000"),
        ("METRIC,LZ,000.000", "METRIC", "LZ", "000.000"),
        ("INCH,LZ,00.0000", "INCH", "LZ", "00.0000"),
        ("INCH,TZ,00.0000", "INCH", "TZ", "00.0000"),
        ("METRIC,000.000", "METRIC", None, "000.000"),
        ("INCH,00.0000", "INCH", None, "00.0000"),
        ("METRIC,000.000,TZ", "METRIC", "TZ", "000.000"),
        ("METRIC", "METRIC", None, None),
        ("INCH", "INCH", None, None),
        ("M71", "M71", None, None),
        ("M72", "M72", None, None),
    ],
)
def test_excellon_inline_units_zeros_and_format(
    tmp_path: Path,
    header_line: str,
    expected_units: str,
    expected_zeros: str | None,
    expected_fmt: str | None,
) -> None:
    drl = "\n".join(
        [
            "M48",
            header_line,
            "T01C0.350",
            "%",
            "T01",
            "X010000Y020000",
            "M30",
        ]
    )
    src = tmp_path / "drill.drl"
    src.write_text(drl, encoding="utf-8")
    (draft,) = _extract(pcb_exchange.ExcellonConnector(), src, tmp_path / "home")
    assert draft.kind == "drill"
    assert draft.level == Level.PARSED
    assert draft.fields["units"] == expected_units
    assert draft.fields.get("zeros") == expected_zeros
    assert draft.fields.get("number_format") == expected_fmt
    assert draft.fields["derived"]["n_hits"] == 1


# -------------------------------------------------------------------- IPC-2581C
IPC2581C_NS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<IPC-2581 revision="C"
          xmlns="http://webstds.ipc.org/2581"
          xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
          xsi:schemaLocation="http://webstds.ipc.org/2581 IPC-2581C.xsd">
  <Content roleRef="Owner">
    <LayerRef name="L1_SIG"/>
  </Content>
  <Ecad name="PA_Carrier_2581C">
    <CadData>
      <Layer name="L1_SIG" layerFunction="SIGNAL"/>
      <Layer name="CORE_1" layerFunction="DIELECTRIC"/>
      <Layer name="L2_GND" layerFunction="PLANE"/>
      <Spec name="SPEC_RO4350B">
        <Dielectric material="RO4350B" dielectricConstant="3.48" lossTangent="0.0037" thickness="0.508"/>
        <Impedance type="SINGLE_ENDED" value="50" tolerance="5" layerRef="L1_SIG" unit="ohm"/>
      </Spec>
      <Stackup name="MainStackup">
        <StackupGroup name="Primary">
          <StackupLayer layerOrGroupRef="L1_SIG" thickness="0.035" tolPlus="0.005" tolMinus="0.004" material="Copper"/>
          <StackupLayer layerOrGroupRef="CORE_1" thickness="0.508" tolPlus="0.025" tolMinus="0.020">
            <SpecRef id="SPEC_RO4350B"/>
          </StackupLayer>
          <StackupLayer layerOrGroupRef="L2_GND" thickness="0.035" tolPlus="0" tolMinus="0" material="Copper"/>
        </StackupGroup>
      </Stackup>
      <Step name="MainStep">
        <Component refDes="U1" part="PA_MMIC" packageRef="QFN24" layerRef="L1_SIG"/>
        <Component refDes="C1" part="10pF" packageRef="C0402" layerRef="L1_SIG"/>
        <LogicalNet name="RF_OUT"/>
        <PhyNet name="GND"/>
        <Net name="VDD_5V"/>
      </Step>
    </CadData>
  </Ecad>
</IPC-2581>
"""


def test_ipc2581c_namespaced_xml_and_tolerances(tmp_path: Path) -> None:
    conn = ipc2581.Ipc2581Connector()
    src = tmp_path / "pa_carrier.xml"
    src.write_text(IPC2581C_NS_XML, encoding="utf-8")
    assert conn.accepts(src) is True

    generic = tmp_path / "plain.xml"
    generic.write_text('<?xml version="1.0"?><settings><mode>fast</mode></settings>', encoding="utf-8")
    assert conn.accepts(generic) is False

    # Namespace URI alone inside first 4 KB also passes accepts()
    ns_only = tmp_path / "ns_only.xml"
    ns_only.write_text(
        '<?xml version="1.0"?><root xmlns="http://webstds.ipc.org/2581"/>',
        encoding="utf-8",
    )
    assert conn.accepts(ns_only) is True

    (draft,) = _extract(conn, src, tmp_path / "home")
    assert draft.kind == "pcb_stackup"
    assert draft.level == Level.PARSED
    assert draft.fields["revision"] == "C"
    assert draft.fields["board_name"] == "PA_Carrier_2581C"
    stackup = draft.fields["stackup"]
    assert len(stackup) == 3

    l1, core, l2 = stackup
    assert l1["name"] == "L1_SIG"
    assert l1["thickness"] == 0.035
    assert l1["tol_plus"] == 0.005
    assert l1["tol_minus"] == 0.004

    assert core["name"] == "CORE_1"
    assert core["type"] == "DIELECTRIC"
    assert core["material"] == "RO4350B"
    assert core["thickness"] == 0.508
    assert core["tol_plus"] == 0.025
    assert core["tol_minus"] == 0.02
    assert core["er"] == 3.48
    assert core["tan_delta"] == 0.0037

    # Explicit zero tolerance must be preserved, not dropped as falsy
    assert l2["tol_plus"] == 0
    assert l2["tol_minus"] == 0

    assert draft.fields["impedance_constraints"][0]["value"] == 50
    assert [c["ref"] for c in draft.fields["components"]] == ["U1", "C1"]
    assert draft.fields["nets"] == ["RF_OUT", "GND", "VDD_5V"]


# -------------------------------------------------------------------- KiCad 8/9
KICAD_8_BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu"
        (type "copper")
        (thickness 0.035)
      )
      (layer "dielectric 1"
        (type "core")
        (thickness 0.508)
        (material "RO4350B")
        (epsilon_r 3.48)
        (loss_tangent 0.0037)
      )
      (layer "B.Cu"
        (type "copper")
        (thickness 0.035)
      )
    )
  )
  (net 0 "")
  (net 1 "RF_IN")
  (net 2 "GND")
  (footprint "Package_DFN_QFN:QFN-16" (layer "F.Cu")
    (at 50 50 0)
    (property "Reference" "U1" (at 0 -2 0) (layer "F.SilkS"))
    (property "Value" "LNA_QFN" (at 0 2 0) (layer "F.Fab"))
    (pad "1" smd rect (at -1 0) (size 0.5 0.3) (layers "F.Cu") (net 1 "RF_IN"))
    (pad "2" smd rect (at 1 0) (size 0.5 0.3) (layers "F.Cu") (net 2 "GND"))
  )
)
"""

KICAD_9_SCH = """(kicad_sch (version 20250114) (generator "eeschema") (generator_version "9.0")
  (paper "A4")
  (lib_symbols
    (symbol "RF:Amp"
      (property "Reference" "U" (at 0 0 0))
      (property "Value" "Amp" (at 0 0 0))
    )
  )
  (label "RF_IN" (at 10 10 0))
  (global_label "VDD_3V3" (at 20 10 0))
  (symbol (lib_id "RF:Amp") (at 30 30 0) (unit 1)
    (property "Reference" "U1" (at 30 28 0))
    (property "Value" "MMIC_AMP" (at 30 32 0))
    (property "Footprint" "Package_DFN_QFN:QFN-16" (at 30 34 0))
  )
)
"""


def test_kicad_8_board_nested_stackup_and_kicad_9_schematic(tmp_path: Path) -> None:
    conn = pcb.KicadConnector()

    board_path = tmp_path / "rf_board.kicad_pcb"
    board_path.write_text(KICAD_8_BOARD, encoding="utf-8")
    board, u1 = _extract(conn, board_path, tmp_path / "home1")

    assert board.kind == "pcb"
    assert board.level == Level.PARSED
    assert board.fields["version"] == 20240108
    assert board.fields["generator"] == "pcbnew"
    assert board.fields["generator_version"] == "8.0"
    assert board.fields["nets"] == ["RF_IN", "GND"]
    assert u1.fields["reference"] == "U1"
    assert u1.fields["value"] == "LNA_QFN"

    stackup = board.fields["stackup"]
    assert stackup == [
        {"name": "F.Cu", "type": "copper", "thickness": "0.035"},
        {
            "name": "dielectric 1",
            "type": "core",
            "thickness": "0.508",
            "material": "RO4350B",
            "epsilon_r": "3.48",
            "loss_tangent": "0.0037",
        },
        {"name": "B.Cu", "type": "copper", "thickness": "0.035"},
    ]
    assert board.fields["derived"]["n_stackup_layers"] == 3
    assert board.fields["derived"]["n_copper_layers"] == 2
    assert board.fields["derived"]["n_dielectric_layers"] == 1

    # Simplified top-level (stackup ...) without (setup ...)
    minimal_path = tmp_path / "minimal.kicad_pcb"
    minimal_path.write_text(
        '(kicad_pcb (version 20240108) (stackup (layer "F.Cu" (type "copper") (thickness 0.035))))',
        encoding="utf-8",
    )
    (min_board,) = _extract(conn, minimal_path, tmp_path / "home2")
    assert min_board.fields["stackup"] == [{"name": "F.Cu", "type": "copper", "thickness": "0.035"}]

    sch_path = tmp_path / "rf_front.kicad_sch"
    sch_path.write_text(KICAD_9_SCH, encoding="utf-8")
    sch, sym_u1 = _extract(conn, sch_path, tmp_path / "home3")
    assert sch.kind == "schematic"
    assert sch.fields["version"] == 20250114
    assert sch.fields["generator"] == "eeschema"
    assert sch.fields["generator_version"] == "9.0"
    assert sch.fields["labels"] == ["RF_IN", "VDD_3V3"]
    assert sch.fields["derived"]["n_symbols"] == 1
    assert sym_u1.fields["reference"] == "U1"
    assert sym_u1.fields["footprint"] == "Package_DFN_QFN:QFN-16"


# ------------------------------------------------------------------ Instrument
def _build_lecroy_trc(endian: str, comm_order_bytes: bytes) -> bytes:
    buf = bytearray(346)
    buf[0:8] = b"WAVEDESC"
    struct.pack_into(f"{endian}H", buf, 32, 1)  # word
    buf[34:36] = comm_order_bytes
    buf[76:85] = b"HDO6104MS"
    buf[96:99] = b"CH2"
    struct.pack_into(f"{endian}I", buf, 116, 2048)
    struct.pack_into(f"{endian}ff", buf, 156, 0.005, 0.25)
    struct.pack_into(f"{endian}f", buf, 176, 1.0e-10)
    struct.pack_into(f"{endian}d", buf, 180, -5.0e-8)
    buf[196:197] = b"V"
    buf[244:245] = b"s"
    return bytes(buf)


@pytest.mark.parametrize(
    ("endian", "comm_order_bytes", "expected_label"),
    [
        (">", b"\x00\x00", "HIFIRST"),
        ("<", b"\x01\x00", "LOFIRST"),
        ("<", b"\x00\x01", "LOFIRST"),
    ],
)
def test_instrument_lecroy_comm_order_and_parse_depth(
    tmp_path: Path,
    endian: str,
    comm_order_bytes: bytes,
    expected_label: str,
) -> None:
    conn = InstrumentTraceConnector()
    src = tmp_path / f"trace_{expected_label}_{comm_order_bytes.hex()}.trc"
    src.write_bytes(_build_lecroy_trc(endian, comm_order_bytes))
    (draft,) = _extract(conn, src, tmp_path / "home")
    assert draft.level == Level.PARSED
    assert draft.fields["parse_depth"] == "header_parsed"
    hdr = draft.fields["header"]
    assert hdr["comm_order"] == expected_label
    assert hdr["comm_type"] == "word"
    assert hdr["INSTRUMENT_NAME"] == "HDO6104MS"
    assert hdr["TRACE_LABEL"] == "CH2"
    assert hdr["WAVE_ARRAY_COUNT"] == 2048
    assert hdr["VERTICAL_GAIN"] == pytest.approx(0.005, rel=1e-5)
    assert hdr["VERTICAL_OFFSET"] == pytest.approx(0.25, rel=1e-5)
    assert hdr["HORIZ_INTERVAL"] == pytest.approx(1.0e-10, rel=1e-5)
    assert hdr["HORIZ_OFFSET"] == pytest.approx(-5.0e-8, rel=1e-5)


def test_instrument_parse_depth_tags_isf_ascii_and_wfm(tmp_path: Path) -> None:
    conn = InstrumentTraceConnector()

    isf_path = tmp_path / "cap.isf"
    isf_path.write_bytes(b':WFMPRE:NR_PT 4;XINCR 1E-9;YMULT 0.1;CURVE #14\x01\x02\x03\x04')
    (d_isf,) = _extract(conn, isf_path, tmp_path / "h1")
    assert d_isf.fields["parse_depth"] == "header_parsed"

    ascii_trc = tmp_path / "rs.trc"
    ascii_trc.write_text("Center Freq;2.4e9;\n2.39e9;-70.0\n2.40e9;-10.0\n", encoding="utf-8")
    (d_ascii,) = _extract(conn, ascii_trc, tmp_path / "h2")
    assert d_ascii.fields["parse_depth"] == "header_parsed"

    for sig in (b"WFM#001", b"WFM#002", b"WFM#003"):
        tek = tmp_path / f"tek_{sig.decode()[-1]}.wfm"
        tek.write_bytes(b"\x0f\x0f:" + sig + b"\x00" * 32)
        (d_tek,) = _extract(conn, tek, tmp_path / f"ht_{sig.decode()[-1]}")
        assert d_tek.level == Level.CATALOG
        assert d_tek.fields["parse_depth"] == "header_catalog"
        assert d_tek.fields["header"]["vendor"] == "Tektronix"
        assert d_tek.fields["header"]["signature"] == sig.decode()

    rigol = tmp_path / "rigol.wfm"
    rigol.write_bytes(b"\x01\x00RIGOL" + b"\x00" * 32)
    (d_rigol,) = _extract(conn, rigol, tmp_path / "hr")
    assert d_rigol.level == Level.CATALOG
    assert d_rigol.fields["parse_depth"] == "header_catalog"
    assert d_rigol.fields["header"]["vendor"] == "Rigol"


# ------------------------------------------------------------------------- ADS
def test_ads_parse_depth_honesty_tags(tmp_path: Path) -> None:
    conn = ads.AdsConnector()

    wrk_xml = tmp_path / "proj_xml.wrk"
    wrk_xml.write_text('<workspace name="DemoXML"><cell name="lna"/></workspace>', encoding="utf-8")
    (d_wx,) = _extract(conn, wrk_xml, tmp_path / "h1")
    assert d_wx.level == Level.PARSED
    assert d_wx.fields["parse_depth"] == "full_text"

    wrk_txt = tmp_path / "proj_txt.wrk"
    wrk_txt.write_text("WORKSPACE DemoTXT\nCELL mixer\n", encoding="utf-8")
    (d_wt,) = _extract(conn, wrk_txt, tmp_path / "h2")
    assert d_wt.level == Level.PARSED
    assert d_wt.fields["parse_depth"] == "full_text"

    dsn_txt = tmp_path / "amp.dsn"
    dsn_txt.write_text("VAR f0 = 3.5 GHz\nComponent M1 GaN\n", encoding="utf-8")
    (d_dt,) = _extract(conn, dsn_txt, tmp_path / "h3")
    assert d_dt.level == Level.PARSED
    assert d_dt.fields["parse_depth"] == "full_text"

    ds_hdr = tmp_path / "sparam.ds"
    ds_hdr.write_bytes(b"ADS 2025\x00Indep freq\x00Dep S[1,1]\x00" + bytes(range(128, 256)))
    (d_dh,) = _extract(conn, ds_hdr, tmp_path / "h4")
    assert d_dh.level == Level.PARSED
    assert d_dh.fields["parse_depth"] == "header_probe"
    assert d_dh.fields["runtime_required"] is True

    ds_bin = tmp_path / "opaque.ds"
    ds_bin.write_bytes(bytes(range(128, 256)) * 16)
    (d_db,) = _extract(conn, ds_bin, tmp_path / "h5")
    assert d_db.level == Level.CATALOG
    assert d_db.fields["parse_depth"] == "catalog_runtime_required"
    assert d_db.fields["runtime_required"] is True

    dsn_ole = tmp_path / "capture.dsn"
    dsn_ole.write_bytes(ads.OLE_MAGIC + b"\x00" * 64)
    (d_do,) = _extract(conn, dsn_ole, tmp_path / "h6")
    assert d_do.level == Level.CATALOG
    assert d_do.fields["parse_depth"] == "catalog_runtime_required"
    assert d_do.fields["binary"] is True
