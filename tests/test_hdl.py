from __future__ import annotations

import json
from pathlib import Path

import pytest

from design_kb.connectors import hdl
from design_kb.connectors.hdl import ConstraintConnector, HdlConnector
from design_kb.contracts import ExtractContext, FileRecord, Level

VERILOG = """// Two-stage pipeline wrapper
`include "defs.vh"
`define WIDTH 16
module pipe import my_pkg::*; #(
    parameter WIDTH = `WIDTH,   // data width
    parameter type T = logic [WIDTH-1:0]
) (
    input  logic             clk,
    input  logic             rst_n,   /* asynchronous reset */
    input  logic [WIDTH-1:0] din,
    output logic [WIDTH-1:0] dout,
    inout  tri               pad
);
  localparam DEPTH = 4, STAGES = 2;
  wire [WIDTH-1:0] mid;
  counter #(.W(WIDTH), .D(DEPTH)) u_count (.clk(clk), .d(din[3:0]), .q(mid));
  my_pkg::fifo u_fifo (.clk(clk), .in(din), .out(mid));
endmodule

module old_style(a, b, y);
  input a, b;
  output reg y;
  parameter DELAY = 5;
  nand n0 (y, a, b);
endmodule
"""

SYSTEMVERILOG = """`include "uvm_macros.svh"
module top (input logic clk);
  generate if (1) begin : wide
    wide_buf wb0 (.a(clk), .y());
  end : wide
  endgenerate
  after_gen ag0 (.a(clk));
  bus_if if0 (clk);
  always_comb begin
    if (ready or other_cond(clk)) begin end
    case (clk) default: x = f(clk); endcase
  end
  function automatic int f(input int x);
    return x + $clog2(WIDTH);
  endfunction
endmodule
"""

HEADER = """`ifndef DEFS_VH
`define DEFS_VH
`include "widths.vh"
`define DEPTH 4
`endif
"""

VHDL = """library ieee;
use ieee.std_logic_1164.all;
use work.my_pkg.all;
-- 功分器 control logic
entity counter is
  generic ( WIDTH : integer := 8;   -- width of the counter
            DEPTH : integer := 4;
            NO_DEFAULT : integer );
  port ( clk : in  std_logic;
         rst : in  std_logic;
         q   : out std_logic_vector(7 downto 0) );
end entity counter;

architecture rtl of counter is
  signal mid : std_logic;
begin
  process (clk) begin
    if rising_edge(clk) then
      for i in 0 to 3 loop
        null;
      end loop;
    end if;
  end process;
  u1 : entity work.counter(rtl)
    generic map ( WIDTH => 4 )
    port map ( clk => clk, q => open );
  u2 : some_comp port map ( a => mid );
end architecture rtl;
"""

SDC = """# Timing constraints
set clk_period 10.0   ;# helper variable
create_clock -name core_clk -period 10 [get_ports clk]
create_clock -period 25 -name ref_clk [get_ports ref_clk]
create_clock [get_ports slow_clk] -period 40
create_generated_clock -name div2_clk -source [get_ports clk] -divide_by 2 \\
    [get_pins u_div/clk_out]
set_input_delay -clock core_clk 2.0 [all_inputs]
set_input_delay -clock core_clk 1.5 [get_ports {a b}]
set_output_delay -clock core_clk 1.0 [all_outputs]
set_false_path -from [get_ports async_in] -to [get_ports async_out]
set_false_path -through [get_pins u1/A]
"""

SDF = """DELAYFILE
(DESIGN "top_block")   /* a comment */
(DATE "Nov 22, 2021 10:00:00")
(VENDOR "Example")
(SDFVERSION "3.0")
(TIMESCALE 1 ns)
  (CELL (CELLTYPE "top_block")
    (INSTANCE)
    (DELAY (ABSOLUTE
      (INTERCONNECT u1/Z u2/A (0.1:0.2:0.3) (0.1:0.2:0.3))
    ))
  )
  (CELL (CELLTYPE "AND2X1") (INSTANCE u1)
    (DELAY (ABSOLUTE (IOPATH A Y (0.05:0.08:0.12) (0.05:0.08:0.12))))
  )
"""

SPEF = """*SPEF "IEEE 1481-1998"
*DESIGN "blk_top"
*VENDOR "Example"
*VERSION "1.0"
*DESIGN_FLOW "PIN_CAP NONE" "NAME_SCOPE FLAT"
*DIVIDER /
*DELIMITER :
*BUS_DELIMITER [ ]
*T_UNIT 1 PS
*C_UNIT 1 FF
*R_UNIT 1 OHM
*L_UNIT 1 HENRY
*D_NET n42 3.10   // one net
*CONN
*I u1:Z O *D INVX2 *S 0.5 0.6
*END
*R_NET n43 1.0
*END
"""

LEF = """VERSION 5.8 ;   # a version
UNITS
  DATABASE MICRONS 1000 ;
END UNITS
SITE unit
  SIZE 0.46 BY 2.72 ;
END unit
LAYER met1
  TYPE ROUTING ;
END met1
MACRO AND2X1
  CLASS CORE ;
  ORIGIN 0 0 ;
  SIZE 1.38 BY 0.798 ;
  SITE unit ;
  PIN A
    DIRECTION INPUT ;
  END A
  PIN Y
    DIRECTION OUTPUT ;
  END Y
END AND2X1
MACRO FILLCell
  CLASS CORE SPACER ;
  SIZE 0.23 BY 0.798 ;
END FILLCell
END LIBRARY
"""

DEF = """VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN top_block ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 10000 5000 ) ;
COMPONENTS 1234 ;
END COMPONENTS
PINS 80 ;
NETS 456 ;
SPECIALNETS 2 ;
END DESIGN
"""

UPF = """# Power intent
create_power_or_ground VDD -power
create_power_or_ground VSS -ground
create_power_domain PD_TOP -elements {.}
create_power_domain PD_SOC -elements {u_soc}
create_supply_net VDD -domain PD_TOP
create_supply_port VSS -domain PD_TOP
create_power_switch sw1 -domain PD_TOP -input_supply VDD \\
    -output_supply VDD_SW
create_or_update_level_shifter ls1 -domain PD_TOP
create_or_update_isolation iso1 -domain PD_SOC
set_retention ret1 -domain PD_SOC
add_power_state PD_TOP -state {ON -supply_expr {power && ground}}
add_power_state PD_TOP -state {OFF -supply_expr {ground}}
"""

SAIF = """(SAIFILE
(SAIFVERSION "2.1")
(DESIGN "top_block")
(DATE "Nov 22 2021 10:00:00")
(DIVIDER / )
(TIMESCALE 1 ns)
(DURATION 1000.00)
(INSTANCE top_block
  (NET
    (n1 (T0 100) (T1 900) (TX 0) (TC 5))
  )
  (INSTANCE u_sub
    (PORT
      (a (T0 10) (T1 20) (TX 0) (TC 1))
    )
  )
)
"""

VCD = """$date Nov 26, 2026 10:00:00 $end
$version Example Simulator $end
$timescale 1ns $end
$scope module top $end
$var wire 1 ! clk $end
$var wire 4 " counter [3:0] $end
$scope module sub $end
$var reg 8 # data [7:0] $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
$end
#5
1"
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


def test_a_verilog_file_is_read_module_by_module(tmp_path: Path) -> None:
    drafts = read(HdlConnector(), written(tmp_path / "pipe.v", VERILOG), tmp_path)
    for draft in drafts:
        json.dumps(draft.fields, allow_nan=False)  # strict JSON: every value can be stored

    (whole, pipe, old) = drafts
    assert whole.kind == "hdl" and whole.locator == "root" and whole.title == "pipe.v"
    assert whole.fields["language"] == "verilog" and whole.fields["modules"] == ["pipe", "old_style"]
    assert whole.fields["includes"] == ["defs.vh"] and whole.fields["defines"] == ["WIDTH"]
    assert whole.fields["derived"] == {"n_modules": 2, "n_instances": 3}
    assert whole.level == Level.PARSED and whole.method == "deterministic"
    assert "modules" not in whole.text.split()  # labels are not names: only names go into the index

    assert pipe.kind == "module" and pipe.locator == "module:pipe" and pipe.parent == "root"
    assert pipe.title == "pipe (verilog)" and pipe.evidence["line"] == 4
    assert pipe.fields["ports"] == ["clk", "rst_n", "din", "dout", "pad"]
    assert pipe.fields["port_directions"] == {"clk": "input", "rst_n": "input", "din": "input",
                                              "dout": "output", "pad": "inout"}
    assert pipe.fields["params"] == {"WIDTH": "`WIDTH", "T": "logic [WIDTH-1:0]", "DEPTH": "4", "STAGES": "2"}
    assert pipe.fields["instances"] == ["counter u_count", "my_pkg::fifo u_fifo"]
    assert pipe.fields["derived"] == {"n_instances": 2} and "n_instances" not in pipe.fields
    assert "counter u_count" in pipe.text and "data width" not in pipe.text

    assert old.locator == "module:old_style" and old.evidence["line"] > pipe.evidence["line"]
    # The old style states directions and parameters in the body: they are read there.
    assert old.fields["ports"] == ["a", "b", "y"] and old.fields["port_directions"] == {"a": "input", "b": "input",
                                                                                       "y": "output"}
    assert old.fields["params"] == {"DELAY": "5"} and old.fields["instances"] == ["nand n0"]


def test_a_statement_is_an_instance_only_where_a_statement_begins(tmp_path: Path) -> None:
    (whole, top) = read(HdlConnector(), written(tmp_path / "top.sv", SYSTEMVERILOG), tmp_path)

    assert whole.kind == "hdl" and whole.fields["language"] == "systemverilog"
    assert whole.fields["includes"] == ["uvm_macros.svh"] and whole.fields["modules"] == ["top"]
    assert top.fields["ports"] == ["clk"] and top.fields["port_directions"] == {"clk": "input"}
    # Inside generate blocks and after ``endgenerate`` an instance is found; inside
    # an expression, a function or a case item the same shape is left alone.
    assert top.fields["instances"] == ["wide_buf wb0", "after_gen ag0", "bus_if if0"]
    assert top.fields["derived"] == {"n_instances": 3}

    (header,) = read(HdlConnector(), written(tmp_path / "defs.v", HEADER), tmp_path)
    assert header.kind == "hdl" and header.fields["modules"] == []
    assert header.fields["defines"] == ["DEFS_VH", "DEPTH"] and header.fields["includes"] == ["widths.vh"]
    assert header.fields["derived"] == {"n_modules": 0, "n_instances": 0}


def test_a_vhdl_file_is_read_entity_by_entity(tmp_path: Path) -> None:
    (whole, counter) = read(HdlConnector(), written(tmp_path / "counter.vhd", VHDL), tmp_path)

    assert whole.kind == "hdl" and whole.fields["language"] == "vhdl" and whole.fields["modules"] == ["counter"]
    assert whole.fields["uses"] == ["ieee.std_logic_1164.all", "work.my_pkg.all"]
    assert whole.fields["derived"] == {"n_modules": 1, "n_instances": 2}
    assert counter.kind == "module" and counter.locator == "module:counter" and counter.parent == "root"
    assert counter.fields["ports"] == ["clk", "rst", "q"]
    assert counter.fields["port_directions"] == {"clk": "in", "rst": "in", "q": "out"}
    # A generic keeps the default that is written after it, and nothing where none is.
    assert counter.fields["params"] == {"WIDTH": "8", "DEPTH": "4", "NO_DEFAULT": ""}
    # Two ``port map`` clauses, one of them for the entity itself: both are counted.
    assert counter.fields["instances"] == [] and counter.fields["derived"] == {"n_instances": 2}
    assert counter.evidence["line"] == 5 and "功分器" not in counter.text


def test_crlf_and_a_bom_do_not_disturb_the_reading(tmp_path: Path) -> None:
    verilog = tmp_path / "cnt.v"
    verilog.write_bytes(b"\xef\xbb\xbf" + "// 计数器\r\nmodule cnt (input logic clk);\r\nendmodule\r\n".encode())
    (_, cnt) = read(HdlConnector(), verilog, tmp_path)
    assert cnt.fields["ports"] == ["clk"] and cnt.evidence["line"] == 2

    vhdl = tmp_path / "cnt.vhd"
    vhdl.write_bytes(b"entity cnt is\r\n  port ( clk : in std_logic );\r\nend cnt;\r\n")
    (_, counter) = read(HdlConnector(), vhdl, tmp_path)
    assert counter.kind == "module" and counter.fields["port_directions"] == {"clk": "in"}


def test_what_cannot_be_read_is_reported_and_nothing_is_invented(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    binary = tmp_path / "blob.v"
    binary.write_bytes(b"\x00\x01\x02\xff\xfe module")
    with pytest.raises(ValueError, match="verilog file could not be read: not a text file"):
        read(HdlConnector(), binary, tmp_path)
    with pytest.raises(ValueError, match="no module found"):
        read(HdlConnector(), written(tmp_path / "notes.sv", "some prose, not a design\n"), tmp_path)
    assert read(HdlConnector(), written(tmp_path / "empty.v", " \n"), tmp_path) == []
    assert read(HdlConnector(), written(tmp_path / "comments.vhd", "-- only a comment\n"), tmp_path) == []

    source = written(tmp_path / "big.v", VERILOG)
    monkeypatch.setattr(hdl, "MAX_MB", 0)  # the limit is lowered rather than a 33 MB file written
    (entry,) = read(HdlConnector(), source, tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert entry.fields["note"] == "larger than 0 MB: registered, not parsed"


def test_an_sdc_file_keeps_its_clocks_as_written_and_counts_the_rest(tmp_path: Path) -> None:
    (sdc,) = read(ConstraintConnector(), written(tmp_path / "top.sdc", SDC), tmp_path)

    assert sdc.kind == "constraint" and sdc.fields["format"] == "sdc" and sdc.level == Level.PARSED
    assert sdc.fields["clocks"] == [{"name": "core_clk", "period": "10"}, {"name": "ref_clk", "period": "25"},
                                    {"name": "slow_clk", "period": "40"}]  # periods are strings, as written
    assert sdc.fields["generated_clocks"] == [{"name": "div2_clk", "divide_by": "2"}]  # a command over two lines
    assert sdc.fields["derived"]["n_input_delays"] == 2 and sdc.fields["derived"]["n_output_delays"] == 1
    assert sdc.fields["derived"]["n_false_paths"] == 2
    assert sdc.fields["derived"]["commands"]["create_clock"] == 3 and "n_false_paths" not in sdc.fields
    assert "core_clk" in sdc.text and "Timing constraints" not in sdc.text


def test_sdf_and_spef_keep_their_headers_as_written(tmp_path: Path) -> None:
    (sdf,) = read(ConstraintConnector(), written(tmp_path / "top.sdf", SDF), tmp_path)
    assert sdf.fields["sdfversion"] == "3.0" and sdf.fields["design_name"] == "top_block"
    assert sdf.fields["date"] == "Nov 22, 2021 10:00:00" and sdf.fields["timescale"] == "1 ns"
    assert sdf.fields["cell_types"] == ["top_block", "AND2X1"]
    assert sdf.fields["derived"] == {"n_cells": 2, "n_interconnects": 1, "n_iopaths": 1}

    (spef,) = read(ConstraintConnector(), written(tmp_path / "top.spef", SPEF), tmp_path)
    assert spef.fields["spef"] == "IEEE 1481-1998" and spef.fields["design_name"] == "blk_top"
    assert spef.fields["design_flow"] == ["PIN_CAP NONE", "NAME_SCOPE FLAT"]
    assert (spef.fields["t_unit"], spef.fields["c_unit"]) == ("1 PS", "1 FF")
    assert (spef.fields["r_unit"], spef.fields["l_unit"]) == ("1 OHM", "1 HENRY")
    # A SPEF header states no net count, so the nets are counted and the count says so.
    assert spef.fields["derived"] == {"n_nets": 2} and "n_nets" not in spef.fields
    json.dumps(spef.fields, allow_nan=False)


def test_lef_and_def_keep_their_sizes_and_counts_as_written(tmp_path: Path) -> None:
    (lef,) = read(ConstraintConnector(), written(tmp_path / "std.lef", LEF), tmp_path)
    assert lef.fields["macros"] == [
        {"name": "AND2X1", "class": "CORE", "size": "1.38 BY 0.798", "origin": "0 0", "site": "unit"},
        {"name": "FILLCell", "class": "CORE SPACER", "size": "0.23 BY 0.798"},
    ]
    assert lef.fields["sites"] == ["unit"] and lef.fields["layers"] == ["met1"]
    assert lef.fields["derived"] == {"n_macros": 2, "n_pins": 2}

    (def_file,) = read(ConstraintConnector(), written(tmp_path / "top.def", DEF), tmp_path)
    assert def_file.fields["design_name"] == "top_block" and def_file.fields["version"] == "5.8"
    assert def_file.fields["units"] == "DISTANCE MICRONS 1000"
    assert def_file.fields["diearea"] == "( 0 0 ) ( 10000 5000 )"
    assert def_file.fields["counts_as_written"] == {"components": 1234, "pins": 80, "specialnets": 2, "nets": 456}
    assert "derived" not in def_file.fields  # everything here was written down, nothing was counted


def test_upf_and_saif_report_the_names_they_declare(tmp_path: Path) -> None:
    (upf,) = read(ConstraintConnector(), written(tmp_path / "top.upf", UPF), tmp_path)
    assert upf.fields["domains"] == ["PD_TOP", "PD_SOC"] and upf.fields["power_and_ground_nets"] == ["VDD", "VSS"]
    assert upf.fields["supply_nets"] == ["VDD"] and upf.fields["supply_ports"] == ["VSS"]
    assert upf.fields["power_switches"] == ["sw1"]  # named on a command carried over to the next line
    assert upf.fields["level_shifters"] == ["ls1"] and upf.fields["isolation_strategies"] == ["iso1"]
    assert upf.fields["retention_strategies"] == ["ret1"]
    assert upf.fields["power_states"] == ["PD_TOP", "PD_TOP"]  # one entry per state, as written
    assert upf.fields["derived"]["n_commands"] == 12

    (saif,) = read(ConstraintConnector(), written(tmp_path / "toggle.saif", SAIF), tmp_path)
    assert saif.fields["saifversion"] == "2.1" and saif.fields["design_name"] == "top_block"
    assert saif.fields["timescale"] == "1 ns" and saif.fields["duration"] == "1000.00"
    assert saif.fields["derived"] == {"n_instances": 2, "n_nets": 1, "n_ports": 1}


def test_a_vcd_is_read_up_to_its_end_of_definitions_and_never_beyond(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    (dump,) = read(ConstraintConnector(), written(tmp_path / "run.vcd", VCD), tmp_path)
    assert dump.fields["format"] == "vcd" and dump.fields["date"] == "Nov 26, 2026 10:00:00"
    assert dump.fields["version"] == "Example Simulator" and dump.fields["timescale"] == "1ns"
    assert dump.fields["scopes"] == ["top", "sub"]
    assert dump.fields["variables"] == ["clk", "counter[3:0]", "data[7:0]"]
    assert dump.fields["definitions_complete"] is True
    assert dump.fields["derived"] == {"n_scopes": 2, "n_vars": 3, "var_types": {"wire": 2, "reg": 1}}
    assert "dumpvars" not in json.dumps(dump.fields) + dump.text  # value changes are not read

    source = written(tmp_path / "run.vcd", VCD)
    monkeypatch.setattr(hdl, "VCD_HEAD_BYTES", 150)  # a dump far larger than its declarations
    (cut,) = read(ConstraintConnector(), source, tmp_path)
    assert cut.fields["definitions_complete"] is False
    assert cut.fields["derived"]["n_vars"] < 3 and cut.fields["note"].startswith("definitions run past")
    monkeypatch.setattr(hdl, "VCD_HEAD_BYTES", 4 << 20)
    blob = tmp_path / "blob.vcd"
    blob.write_bytes(b"\x00\x00\x00")
    with pytest.raises(ValueError, match="VCD file could not be read: not a text file"):
        read(ConstraintConnector(), blob, tmp_path)


def test_layout_files_are_registered_and_a_format_without_its_marker_is_reported(tmp_path: Path) -> None:
    dates = bytes(24)
    library = tmp_path / "top.gds"
    # Each record opens with four bytes: its length, its type, its data type.
    library.write_bytes(b"\x00\x1c\x01\x02" + dates + b"\x00\x06\x00\x02\x03\xe8")  # BGNLIB, then HEADER
    (entry,) = read(ConstraintConnector(), library, tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert entry.fields["header_version"] == 1000 and "GDS II" in entry.fields["note"]

    plain = tmp_path / "cell.gds2"
    plain.write_bytes(b"\x00\x06\x00\x02\x02\x58")  # a HEADER record first, as most files have it
    (entry,) = read(ConstraintConnector(), plain, tmp_path)
    assert entry.fields["header_version"] == 600  # as written; what release it means is not decided here
    (oasis,) = read(ConstraintConnector(), written(tmp_path / "cell.oas", "not really binary"), tmp_path)
    assert "OASIS" in oasis.fields["note"] and "header_version" not in oasis.fields

    # A record that says one length and holds another is not guessed at: the file is still registered.
    odd = tmp_path / "odd.gds"
    odd.write_bytes(b"\x00\x1c\x00\x01\x00\x02" + dates + b"\x00\x06\x00\x02\x03\xe8")
    (entry,) = read(ConstraintConnector(), odd, tmp_path)
    assert "GDS II" in entry.fields["note"] and "header_version" not in entry.fields

    with pytest.raises(ValueError, match="SDF file could not be read: no SDFVERSION found"):
        read(ConstraintConnector(), written(tmp_path / "odd.sdf", "(DELAYFILE)\n"), tmp_path)
    with pytest.raises(ValueError, match="DEF file could not be read: no DESIGN statement found"):
        read(ConstraintConnector(), written(tmp_path / "odd.def", "UNITS DISTANCE MICRONS 1000 ;\n"), tmp_path)
    assert read(ConstraintConnector(), written(tmp_path / "empty.sdc", "# only a comment\n"), tmp_path) == []
