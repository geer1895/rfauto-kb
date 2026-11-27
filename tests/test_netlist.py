from __future__ import annotations

import json
from pathlib import Path

import pytest

from design_kb.connectors import netlist
from design_kb.connectors.netlist import NetlistConnector
from design_kb.contracts import ExtractContext, FileRecord, Level

SPICE = """* LNA test bench
$ a comment line in the other style
.param pi=3.14159 gain={2 * pi}
.include "models/bsim.lib"
.lib corners.lib TT
.MODEL nch NMOS (LEVEL=49)
.model npn npn (bf=100)
V1 in 0 AC 1 $ small-signal source
R1 in
+   0
+   50 ; termination
X1 in mid vdd gnd lna_core W=10u
.subckt lna_core rin rout vdd gnd PARAMS: W=10u L=0.13u
R3 rin 0 1k
Xinner rin net1 leaf
C2 rout 0 1p
.ends lna_core
.subckt leaf a b
R4 a b 1k
.ends
.end
"""

CDL = """*|DSPF 1.0
*|DESIGN "TOPBLOCK"
*|DATE "2026-11-26"
.SUBCKT INV IN OUT
+ VDD VSS
MM0 OUT IN VSS VSS NCH W=1U L=0.13U
MM1 OUT IN VDD VDD PCH W=2U
CC0 OUT VSS 0.01F
.ENDS INV
"""

SPECTRE = """// Low noise amplifier
simulator lang=spectre
global 0
parameters lp=1u vdd=1.2
include "models.scs" section=tt
ahdl_include "resistor.va"
model nch mos type=n
subckt lna (rf_in rf_out vdd)
    R1 (rf_in net1) resistor r=50
    C1 (net1 0) capacitor c=1p
    lna_core (net1 rf_out) lna_core
ends lna
lna1 (in out vdd) lna
dcop dc
sp sp start=1G stop=10G
"""

VERILOG_A = """`include "disciplines.vams"
// 功分器 arm
module wilkinson_arm(p, n);
  inout p, n;
  electrical p, n;
  parameter real length = 18.1;
  parameter integer sections = 4;
  analog begin
    I(p,n) <+ V(p,n) / length;
  end
endmodule
"""

LIBERTY = """/* a small library for the test */
library ( ncx_lib ) {
  delay_model : table_lookup ;
  time_unit : "1ns" ;
  cell ( AND2X1 ) {
    area : 1.5 ;
    pin ( A ) {
      direction : input ;
      capacitance : 0.002 ;
    }
    pin ( Y ) {
      direction : output ;
      function : "A&B" ;
    }
  }
  cell ( "DFF/X1" ) {
    area : 4.0 ;
    ff ( IQ, IQN ) {
      clocked_on : "CLK" ;
    }
    pin ( CLK ) {
      direction : input ;
      clock : true ;
    }
  }
}
"""

SPICE_LIB = """* SPICE library sections
.lib TT
.model nch nmos level=49
.endl TT
.LIB FF
.model nch_ff nmos level=49
.ENDL FF
"""

LTSPICE = """Version 4
SHEET 1 880 680
WIRE 100 100 200 100
WIRE 200 100 300 100
FLAG 100 100 IN
FLAG 300 100 OUT
FLAG 0 0 0
SYMBOL res 100 200 R0
SYMATTR InstName R1
SYMATTR Value 1k
SYMBOL voltage 200 0 R0
WINDOW 123 0 0 Left 2
SYMATTR InstName V1
SYMATTR Value SINE(0 1 1k)
TEXT 0 300 Left 2 !.tran 10m
TEXT 0 340 Left 2 ;a comment
"""


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path, **settings) -> list:
    return list(connector.extract(context(path, home, **settings)))


def written(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_a_spice_netlist_is_read_for_what_it_names(tmp_path: Path) -> None:
    drafts = read(NetlistConnector(), written(tmp_path / "lna.cir", SPICE), tmp_path)
    for draft in drafts:
        json.dumps(draft.fields, allow_nan=False)  # strict JSON: every value can be stored

    (whole, lna, leaf, nch, npn) = drafts
    assert whole.kind == "netlist" and whole.locator == "root" and whole.title == "lna.cir"
    assert whole.level == Level.PARSED and whole.method == "deterministic"
    assert whole.fields["language"] == "spice" and whole.fields["title"] == "LNA test bench"
    assert whole.fields["subcircuits"] == ["lna_core", "leaf"] and whole.fields["models"] == ["nch", "npn"]
    assert whole.fields["includes"] == [{"file": "models/bsim.lib"}, {"file": "corners.lib", "section": "TT"}]
    assert whole.fields["params"] == {"pi": "3.14159", "gain": "{2 * pi}"}  # values as written
    assert whole.fields["nodes"] == ["in", "0", "mid", "vdd", "gnd", "rin", "net1", "rout", "a", "b"]
    assert whole.fields["derived"] == {
        "n_subcircuits": 2, "n_models": 2, "n_nodes": 10, "n_elements": 7, "items_dropped": 0,
        "elements": {"R": 3, "X": 2, "V": 1, "C": 1},
    }
    assert whole.fields["derived_method"] and "lna_core" in whole.text and "bsim" in whole.text

    assert [draft.kind for draft in drafts[1:]] == ["subcircuit", "subcircuit", "model", "model"]
    assert all(draft.parent == "root" for draft in drafts[1:])
    assert lna.locator == "subckt:lna_core" and lna.fields["ports"] == ["rin", "rout", "vdd", "gnd"]
    assert lna.fields["params"] == {"W": "10u", "L": "0.13u"} and "n_instances" not in lna.fields
    assert lna.fields["derived"] == {"n_instances": 3} and lna.evidence["line"] == 13
    assert "Xinner rin net1 leaf" in lna.text and "R3 rin 0 1k" not in lna.text
    assert leaf.fields["derived"] == {"n_instances": 1} and leaf.fields["ports"] == ["a", "b"]
    assert nch.locator == "model:nch" and nch.fields["name"] == "nch" and nch.fields["type"] == "NMOS"
    assert npn.fields["type"] == "npn" and npn.text == "npn npn"


def test_crlf_a_bom_and_a_chinese_title_are_read_as_written(tmp_path: Path) -> None:
    source = tmp_path / "divider.sp"
    source.write_bytes(b"\xef\xbb\xbf" + "* 功分器 test bench\r\nR1 out 0 50\r\n.subckt 臂 a b\r\nR2 a b 25\r\n"
                       ".ends\r\n".encode())
    (whole, arm) = read(NetlistConnector(), source, tmp_path)

    assert whole.fields["title"] == "功分器 test bench" and "功分器" in whole.text
    assert whole.fields["subcircuits"] == ["臂"] and whole.fields["derived"]["n_elements"] == 2
    assert whole.fields["derived"]["elements"] == {"R": 2} and whole.fields["nodes"] == ["out", "0", "a", "b"]
    assert arm.locator == "subckt:臂" and arm.fields["derived"] == {"n_instances": 1}


def test_a_cdl_file_counts_the_devices_inside_its_subcircuit(tmp_path: Path) -> None:
    (whole, inverter) = read(NetlistConnector(), written(tmp_path / "inv.cdl", CDL), tmp_path)

    assert whole.fields["dspf"] == {"design": "TOPBLOCK", "date": "2026-11-26"}
    assert whole.fields["title"] == "DSPF 1.0" and whole.fields["models"] == []
    assert whole.fields["derived"]["elements"] == {"M": 2, "C": 1} and whole.fields["derived"]["n_elements"] == 3
    assert inverter.locator == "subckt:INV"
    assert inverter.fields["ports"] == ["IN", "OUT", "VDD", "VSS"]  # the list runs over two lines
    assert inverter.fields["derived"] == {"n_instances": 3}  # bare devices count, not only X lines


def test_a_spectre_netlist_is_read_by_its_syntax(tmp_path: Path) -> None:
    (whole, lna, model) = read(NetlistConnector(), written(tmp_path / "lna.scs", SPECTRE), tmp_path)

    assert whole.fields["language"] == "spectre" and whole.fields["title"] == "Low noise amplifier"
    assert whole.fields["params"] == {"lp": "1u", "vdd": "1.2"}
    assert whole.fields["includes"] == [{"file": "models.scs", "section": "tt"}, {"file": "resistor.va"}]
    assert whole.fields["models"] == ["nch"] and whole.fields["subcircuits"] == ["lna"]
    assert whole.fields["nodes"] == ["rf_in", "net1", "0", "rf_out", "in", "out", "vdd"]
    # An element is counted by what it is an instance of, and an analysis puts nothing down.
    assert whole.fields["derived"]["elements"] == {"resistor": 1, "capacitor": 1, "lna_core": 1, "lna": 1}
    assert lna.locator == "subckt:lna" and lna.fields["ports"] == ["rf_in", "rf_out", "vdd"]
    assert lna.fields["derived"] == {"n_instances": 3}
    assert model.kind == "model" and model.locator == "model:nch"
    assert model.fields["name"] == "nch" and model.fields["type"] == "mos" and model.text == "nch mos"


def test_a_verilog_a_file_reports_its_modules_includes_and_parameters(tmp_path: Path) -> None:
    (whole, arm) = read(NetlistConnector(), written(tmp_path / "arm.va", VERILOG_A), tmp_path)

    assert whole.kind == "netlist" and whole.fields["language"] == "verilog-a"
    assert whole.fields["includes"] == ["disciplines.vams"] and whole.fields["modules"] == ["wilkinson_arm"]
    assert whole.fields["analog"] is True and whole.fields["derived"] == {"n_modules": 1}
    assert "功分器" not in whole.text  # a comment is not a name
    assert arm.kind == "module" and arm.locator == "module:wilkinson_arm" and arm.parent == "root"
    assert arm.fields["ports"] == ["p", "n"] and arm.fields["port_directions"] == {"p": "inout", "n": "inout"}
    assert arm.fields["params"] == {"length": "18.1", "sections": "4"}


def test_a_lib_file_is_liberty_when_it_opens_with_library_and_spice_otherwise(tmp_path: Path) -> None:
    drafts = read(NetlistConnector(), written(tmp_path / "cells.lib", LIBERTY), tmp_path)
    library, and2, dff = drafts

    assert library.kind == "library" and library.fields["language"] == "liberty"
    assert library.fields["library"] == "ncx_lib" and library.fields["cells"] == ["AND2X1", "DFF/X1"]
    assert library.fields["attributes"] == {"delay_model": "table_lookup", "time_unit": "1ns"}
    assert library.fields["derived"] == {"n_cells": 2, "n_pins": 3, "items_dropped": 0}
    assert [draft.kind for draft in drafts[1:]] == ["cell", "cell"]
    assert and2.locator == "cell:AND2X1" and and2.parent == "root" and and2.fields["library"] == "ncx_lib"
    assert and2.fields["pins"] == [
        {"name": "A", "direction": "input", "capacitance": "0.002"},
        {"name": "Y", "direction": "output", "function": "A&B"},
    ]
    assert and2.fields["attributes"] == {"area": "1.5"} and and2.fields["derived"] == {"n_pins": 2}
    assert "A&B" in and2.text and dff.fields["derived"] == {"n_pins": 1}
    assert dff.fields["pins"][0] == {"name": "CLK", "direction": "input", "clock": "true"}

    sections, *models = read(NetlistConnector(), written(tmp_path / "sections.lib", SPICE_LIB), tmp_path)
    assert sections.kind == "netlist" and sections.fields["language"] == "spice"
    assert sections.fields["models"] == ["nch", "nch_ff"] and [model.locator for model in models] == [
        "model:nch", "model:nch_ff"]
    assert sections.fields["includes"] == []  # ``.lib TT`` closed by ``.endl TT`` is a section, not a file


def test_an_ltspice_drawing_is_read_for_its_symbols_flags_and_directives(tmp_path: Path) -> None:
    (drawing,) = read(NetlistConnector(), written(tmp_path / "amp.asc", LTSPICE), tmp_path)

    assert drawing.kind == "netlist" and drawing.fields["language"] == "ltspice"
    assert drawing.fields["components"] == [
        {"name": "R1", "symbol": "res", "value": "1k"},
        {"name": "V1", "symbol": "voltage", "value": "SINE(0 1 1k)"},
    ]
    assert drawing.fields["nets"] == ["IN", "OUT", "0"] and drawing.fields["directives"] == [".tran 10m"]
    assert drawing.fields["derived"] == {"n_wires": 2, "n_components": 2}
    assert "elements" not in drawing.fields  # a wire is not counted as a W element

    # An .asc that is an ordinary netlist is read as one.
    (plain,) = read(NetlistConnector(), written(tmp_path / "plain.asc", "* not a drawing\nR1 a 0 1k\n"), tmp_path)
    assert plain.fields["language"] == "spice" and plain.fields["derived"]["elements"] == {"R": 1}


def test_what_cannot_be_read_is_reported_and_nothing_is_invented(tmp_path: Path) -> None:
    binary = tmp_path / "blob.sp"
    binary.write_bytes(b"\x00\x01\x02\xff\xfe binary")
    # Bytes that are not text are not a netlist that failed to parse: registered, with the reason.
    (held,) = read(NetlistConnector(), binary, tmp_path)
    assert held.level == Level.CATALOG and "binary file" in held.fields["note"]
    with pytest.raises(ValueError, match="Verilog-A file could not be read: no module or include found"):
        read(NetlistConnector(), written(tmp_path / "notes.va", "some prose, no module\n"), tmp_path)
    assert read(NetlistConnector(), written(tmp_path / "empty.cir", " \n\t\n"), tmp_path) == []


def test_a_file_over_the_size_limit_is_registered_with_a_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                             ) -> None:
    source = written(tmp_path / "big.sp", SPICE)
    monkeypatch.setattr(netlist, "MAX_MB", 0)  # the limit is lowered rather than a 33 MB file written
    (entry,) = read(NetlistConnector(), source, tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert entry.fields["note"] == "larger than 0 MB: registered, not parsed"
    assert "subcircuits" not in entry.fields


def test_a_compiled_library_with_the_netlist_extension_is_registered_not_reported_unreadable(tmp_path: Path) -> None:
    """Windows static libraries are called .lib too: that is not a netlist that failed to parse."""
    source = tmp_path / "mupdfcpp64.lib"
    source.write_bytes(b"!<arch>\n" + bytes(range(256)) * 20)
    (draft,) = read(NetlistConnector(), source, tmp_path)
    assert draft.level == Level.CATALOG and "binary file" in draft.fields["note"]

