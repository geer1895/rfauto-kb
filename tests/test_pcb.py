from __future__ import annotations

import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from design_kb.connectors import pcb, pcb_exchange
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.formats import family_of
from design_kb.store import asset_id_for

CONNECTORS = (pcb.KicadConnector(), pcb.EagleConnector(), pcb_exchange.GerberConnector(),
              pcb_exchange.ExcellonConnector(), pcb_exchange.Ipc356Connector(), pcb_exchange.OdbConnector())

# ------------------------------------------------------------------- source files
# Every file below is written here, in the shape its tool writes it. None comes from a project.
KICAD_BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")
	(general (thickness 1.6))
	(paper "A4")
	(title_block
		(title "LNA stage")
		(date "2026-11-20")
		(rev "B")
		(company "Examples Inc")
		(comment 1 "first pass")
	)
	(layers
		(0 "F.Cu" signal)
		(31 "B.Cu" signal)
		(36 "B.SilkS" user "B.Silkscreen")
		(44 "Edge.Cuts" user)
	)
	(setup
		(stackup
			(layer "F.SilkS" user "Top Silk Screen")
			(layer "F.Cu" signal)
			(layer "dielectric 1" core material "FR4" thickness 0.5 epsilon_r 4.2 loss_tangent 0.02)
			(layer "B.Cu" signal)
			(copper_finish "None")
		)
	)
	(net 0 "")
	(net 1 "GND")
	(net 2 "VCC")
	(footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu")
		(at 100 50 90)
		(uuid "0e7c1b1a-0000-4000-8000-000000000001")
		(property "Reference" "R1" (at 0 -1.43 0) (layer "F.SilkS"))
		(property "Value" "10k" (at 0 1.43 0) (layer "F.Fab"))
		(pad "1" smd roundrect (at -0.75 0 90) (size 0.8 0.75) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))
		(pad "2" smd roundrect (at 0.75 0 90) (size 0.8 0.75) (layers "F.Cu" "F.Paste" "F.Mask") (net 2 "VCC"))
	)
	(footprint "Capacitor_SMD:C_0402_1005Metric" (layer "B.Cu")
		(at 102 52)
		(property "Reference" "C3" (at 0 -1 0) (layer "B.SilkS"))
		(property "Value" "100n" (at 0 1 0) (layer "B.Fab"))
		(pad "1" smd rect (at -0.5 0) (size 0.5 0.6) (layers "B.Cu") (net 2 "VCC"))
		(pad "2" smd rect (at 0.5 0) (size 0.5 0.6) (layers "B.Cu") (net 1 "GND"))
	)
	(footprint "MountingHole:MountingHole_3mm" (layer "F.Cu")
		(at 110 60)
		(property "Reference" "" (at 0 -3 0) (layer "F.Fab"))
		(property "Value" "MountingHole" (at 0 3 0) (layer "F.Fab"))
		(pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))
	)
	(gr_line (start 100 50) (end 150 50) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
	(gr_line (start 150 50) (end 150 120) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
	(gr_line (start 150 120) (end 100 120) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
	(gr_line (start 100 120) (end 100 50) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
	(gr_arc (start 150 100) (mid 151 101) (end 150 102) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))
	(gr_rect (start 300 300) (end 320 320) (stroke (width 0.1) (type solid)) (fill none) (layer "F.SilkS"))
	(segment (start 100 50) (end 100 60) (width 0.25) (layer "F.Cu") (net 1))
	(via (at 100 60) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
)
"""
# Before KiCad 6 the words were bare, a footprint was a "module" and its reference an fp_text, and the
# sections stood inside one pair of brackets that opened with the first word and never closed on its own line.
LEGACY_BOARD = """kicad_pcb (version 20171130) (page A4)
	(title_block (title "Legacy filter") (date "2018-01-01") (rev "1") (company "Old Works") (comment 1 "first pass"))
	(layers
		(0 F.Cu signal)
		(31 B.Cu signal)
		(44 Edge.Cuts user)
	)
	(setup
		(last_trace_width 0.25)
	)
	(net 0 "")
	(net 1 GND)
	(module Resistor_SMD:R_0603 (layer F.Cu) (tedit 5A1F0000)
		(at 20 30 180)
		(fp_text reference R2 (at 0 -1.4) (layer F.SilkS))
		(fp_text value 4k7 (at 0 1.4) (layer F.Fab))
		(pad 1 smd rect (at -0.75 0) (size 0.8 0.75) (layers F.Cu F.Paste F.Mask) (net 1 GND))
		(pad 2 smd rect (at 0.75 0) (size 0.8 0.75) (layers F.Cu F.Paste F.Mask))
	)
	(gr_line (start 10 20) (end 40 20) (layer Edge.Cuts) (width 0.1))
	(gr_line (start 40 20) (end 40 50) (layer Edge.Cuts) (width 0.1))
	(segment (start 20 30) (end 30 30) (width 0.25) (layer F.Cu) (net 1))
"""
UNANNOTATED = r'''(kicad_pcb (version 20240108) (generator "pcbnew")
	(net 0 "") (net 1 "GND")
	(footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (at 10 10)
		(property "Reference" "R?" (at 0 -1 0)) (property "Value" "10k" (at 0 1 0))
		(pad "1" smd roundrect (at -0.75 0) (net 1 "GND")) (pad "2" smd roundrect (at 0.75 0)))
	(footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (at 20 10)
		(property "Reference" "R?" (at 0 -1 0)) (property "Value" "22k" (at 0 1 0))
		(pad "1" smd roundrect (at -0.75 0) (net 1 "GND")) (pad "2" smd roundrect (at 0.75 0)))
)
'''
# Since KiCad 7 a character outside ASCII travels as \U+XXXX, and a quote inside a string is escaped.
ESCAPED = r'''(kicad_sch (version 20231120) (generator "eeschema")
	(title_block (title "R\U+00E9seau \"alpha\"") (date "2026-11-01"))
)
'''
KICAD_SCHEMATIC = """(kicad_sch (version 20231120) (generator "eeschema") (generator_version "8.0")
	(paper "A4")
	(title_block (title "Sensor front end") (date "2026-11-01") (rev "A") (company "Examples Inc"))
	(lib_symbols
		(symbol "Device:R" (pin_names (offset 0))
			(property "Reference" "R" (at 0 0 0)) (property "Value" "R" (at 0 0 0))
			(symbol "R_0_1" (rectangle (start -1 0) (end 1 2.54)))
			(symbol "R_1_1" (pin passive line (at 0 3.81 270) (length 1.27) (number "1")) (pin passive line (number "2")))
		)
	)
	(junction (at 50 50) (diameter 0) (color 0 0 0 0) (uuid "j1"))
	(junction (at 60 50) (diameter 0) (color 0 0 0 0) (uuid "j2"))
	(wire (pts (xy 50 50) (xy 60 50)) (stroke (width 0) (type default)) (uuid "w1"))
	(wire (pts (xy 60 50) (xy 70 50)) (stroke (width 0) (type default)) (uuid "w2"))
	(wire (pts (xy 70 50) (xy 80 50)) (stroke (width 0) (type default)) (uuid "w3"))
	(symbol (lib_id "Device:R") (at 100 50 0) (unit 1)
		(property "Reference" "R12" (at 100 48 0)) (property "Value" "47k" (at 100 52 0))
		(pin "1" (uuid "p1")) (pin "2" (uuid "p2"))
	)
	(symbol (lib_id "power:GND") (at 120 50 0) (unit 1)
		(property "Reference" "#PWR01" (at 120 54 0)) (property "Value" "GND" (at 120 56 0))
	)
	(sheet (at 150 50) (size 30 20) (stroke (width 0.1524) (type solid)) (fill (color 0 0 0 0.0000)) (uuid "s1")
		(property "Sheetname" "power" (at 165 49 0))
		(property "Sheetfile" "power.kicad_sch" (at 165 71 0))
	)
	(sheet_instances (path "/" (page "1")))
)
"""
KICAD_SYMBOLS = """(kicad_symbol_lib (version 20231120) (generator "kicad_symbol_editor") (generator_version "8.0")
	(symbol "Device:R" (pin_numbers hide)
		(property "Reference" "R" (at 2.032 0 90)) (property "Value" "R" (at 0 0 90))
		(symbol "R_0_1" (rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none))))
		(symbol "R_1_1"
			(pin passive line (at 0 3.81 270) (length 1.27) (name "~" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
			(pin passive line (at 0 -3.81 90) (length 1.27) (name "~") (number "2"))
		)
	)
	(symbol "Amplifier:AMP" (pin_names (offset 1.016))
		(property "Reference" "U" (at 0 0 0)) (property "Value" "AMP" (at 0 0 0))
		(symbol "AMP_1_1" (pin input line (at -5.08 0 0) (length 2.54) (name "+") (number "1")) (pin input line (name "-") (number "2")) (pin output line (number "3")))
		(symbol "AMP_2_1" (pin input line (number "5")) (pin output line (number "7")))
		(symbol "AMP_3_1" (pin input line (number "10")) (pin output line (number "8")) (pin power_in line (number "4")))
	)
	(symbol "Single" (property "Reference" "D" ) (property "Value" "D")
		(polyline (pts (xy -1 1) (xy 1 -1)))
		(pin passive line (at 0 2.5 270) (length 1) (number "1"))
		(pin passive line (at 0 -2.5 90) (length 1) (number "2"))
	)
)
"""
KICAD_FOOTPRINT = """(footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (version 20240108) (generator "pcbnew")
	(attr smd)
	(fp_text reference "REF**" (at 0 -1.43 0) (layer "F.SilkS"))
	(property "Value" "R_0603_1608Metric" (at 0 1.43 0) (layer "F.Fab"))
	(pad "1" smd roundrect (at -0.75 0) (size 0.8 0.75) (layers "F.Cu" "F.Paste" "F.Mask"))
	(pad "2" smd roundrect (at 0.75 0) (size 0.8 0.75) (layers "F.Cu" "F.Paste" "F.Mask"))
)
"""
KICAD_WORKSHEET = """(kicad_wks (version 20231108) (generator pl_editor)
	(paper "A4")
	(title_block (title "Frame") (date "2026-01-01") (rev "2") (company "Examples Inc"))
	(line (start 110 15) (end 200 15) (stroke (width 0.1) (type solid)) (fill none))
	(line (start 200 15) (end 200 25) (stroke (width 0.1) (type solid)) (fill none))
	(tbtext "1" (comment 1 "Sheet number") (pos 175 21.75) (font (size 1.5 1.5)))
)
"""
EAGLE_BOARD = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE eagle SYSTEM "eagle.dtd">
<eagle version="9.6.2">
<drawing>
<settings>
<setting alwaysvectorfont="no"/>
</settings>
<grid distance="0.1" unitdist="inch" unit="inch" style="lines" multiple="1" display="no"/>
<layers>
<layer number="1" name="Top" color="4" fill="1" visible="yes" active="yes"/>
<layer number="16" name="Bottom" color="1" fill="1" visible="yes" active="yes"/>
<layer number="20" name="Dimension" color="15" fill="1" visible="yes" active="yes"/>
</layers>
<board>
<plain>
<wire x1="0" y1="0" x2="40" y2="0" width="0.1" layer="20"/>
</plain>
<libraries>
<library name="rcl">
<packages>
<package name="R0603">
<smd name="1" x="-0.85" y="0" dx="1" dy="1.1" layer="1" rot="R90"/>
<smd name="2" x="0.85" y="0" dx="1" dy="1.1" layer="1" rot="R90"/>
<wire x1="-0.8" y1="-0.4" x2="0.8" y2="-0.4" width="0.127" layer="51"/>
</package>
<package name="C0603">
<smd name="1" x="-0.85" y="0" dx="1" dy="1.1" layer="1"/>
<smd name="2" x="0.85" y="0" dx="1" dy="1.1" layer="1"/>
</package>
</packages>
</library>
</libraries>
<attributes/>
<variantdefs/>
<classes>
<class number="0" name="default" width="0" drill="0"/>
</classes>
<designrules>
<param name="layerSetup" value="(1*16)"/>
<param name="mtCopper" value="0.035mm 0.035mm 0.035mm 0.035mm"/>
<param name="mtIsolate" value="1.5mm 0.15mm 0.2mm 0.15mm"/>
<param name="mdWireWire" value="8mil"/>
</designrules>
<autorouter>
<pass name="Default"/>
</autorouter>
<elements>
<element name="R1" library="rcl" package="R0603" value="10k" x="20.32" y="35.56" rot="R90"/>
<element name="R2" library="rcl" package="R0603" value="4k7" x="25.4" y="35.56" smashed="yes"/>
<element name="C1" library="rcl" package="C0603" value="100n" x="30.48" y="35.56"/>
</elements>
<signals>
<signal name="GND">
<contactref element="R1" pad="1"/>
<contactref element="R2" pad="1"/>
<contactref element="C1" pad="1"/>
<wire x1="20.32" y1="34.29" x2="30.48" y2="34.29" width="0.25" layer="1"/>
</signal>
<signal name="VCC">
<contactref element="R1" pad="2"/>
<via x="25.4" y="35.56" extent="1-16" drill="0.6"/>
</signal>
<signal name=""/>
</signals>
</board>
</drawing>
</eagle>
"""
EAGLE_SCHEMATIC = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE eagle SYSTEM "eagle.dtd">
<eagle version="7.7.0">
<drawing>
<layers>
<layer number="91" name="Nets" color="2" fill="1" visible="yes" active="yes"/>
<layer number="94" name="Symbols" color="4" fill="1" visible="yes" active="yes"/>
</layers>
<schematic xreflabel="%F%N/%S.%C%R" xrefpart="/%S.%C%R">
<libraries>
<library name="rcl">
<packages>
<package name="R0603">
<smd name="1" x="-0.85" y="0" dx="1" dy="1.1" layer="1"/>
<smd name="2" x="0.85" y="0" dx="1" dy="1.1" layer="1"/>
</package>
</packages>
<symbols>
<symbol name="R">
<wire x1="-2.54" y1="0" x2="-2.54" y2="0" width="0.254" layer="94" style="dashdot"/>
<pin name="1" x="-5.08" y="0" visible="off" length="short" direction="pas" swaplevel="1"/>
<pin name="2" x="5.08" y="0" visible="off" length="short" direction="pas" swaplevel="1" rot="R180"/>
<text x="-2.54" y="1.27" size="1.778" layer="95">&gt;NAME</text>
</symbol>
</symbols>
</library>
</libraries>
<attributes/>
<variantdefs/>
<classes>
<class number="0" name="default" width="0" drill="0"/>
</classes>
<parts>
<part name="R1" library="rcl" deviceset="R" device="R0603" value="10k"/>
<part name="R2" library="rcl" deviceset="R" device="R0603" value="47k"/>
<part name="X1" library="xtal" deviceset="XTAL" device="">
<attribute name="COLOR" value="BLUE"/>
</part>
</parts>
<sheets>
<sheet>
<plain>
<text x="10" y="10" size="1.778" layer="91">Front end</text>
</plain>
<instances>
<instance part="R1" gate="G$1" x="20.32" y="35.56"/>
<instance part="R2" gate="G$1" x="30.48" y="35.56"/>
</instances>
<busses/>
<nets>
<net name="GND" class="0">
<segment>
<pinref part="R1" gate="G$1" pin="2"/>
<pinref part="R2" gate="G$1" pin="2"/>
<wire x1="20.32" y1="33.02" x2="30.48" y2="33.02" width="0.1524" layer="91"/>
<label x="25.4" y="33.02" size="1.778" layer="95"/>
</segment>
</net>
<net name="N$1" class="0">
<segment>
<pinref part="R1" gate="G$1" pin="1"/>
</segment>
<segment>
<pinref part="R2" gate="G$1" pin="1"/>
</segment>
</net>
</nets>
</sheet>
<sheet>
<instances/>
<nets/>
</sheet>
</sheets>
</schematic>
</drawing>
</eagle>
"""
# A layer as a plotter writes it: several commands on one line, a coordinate word broken across two lines,
# a quoted string with a "*" and a comma in it, an attribute that follows its command without a line break,
# and KiCad's habit of repeating every attribute in a comment that ends like a command. Line ends are CRLF.
GERBER = "\r\n".join([
    r"G04 EasyProtel, it's a demo*",
    r"G04 Plotted from C:\Users\someone\demo\board.kicad_pcb for 10.0.0.8*",
    r"G04 #@! TF.GenerationSoftware,KiCad,Pcbnew,8.0.0*%",
    r"%TF.GenerationSoftware,KiCad,Pcbnew,8.0.0*%%TF.CreationDate,2026-11-20T10:00:00+01:00*%",
    r"G04 #@! TF.FileFunction,Copper,L1,Top*%",
    r"%TF.FileFunction,Copper,L1,Top*%",
    r"%TF.FilePolarity,Positive*%",
    r'%TF.Mfr,"Acme, Inc."*%',
    r'%TF.Mfr.Acme.PartNumber,"123-456"*%',
    r"%FSLAX46Y46*%%MOMM*%",
    r"%TA.AperFunction,SMDPad,CuDef*%",
    r"%ADD10R,1.600000X1.600000*%",
    r"%TA.AperFunction,ComponentPad*%",
    r"%ADD11C,1.600000*%",
    r"%TA.AperFunction,Conductor*%%ADD12C,0.200000*%",
    r"%AMDONUTVAR*1,1,$1,$2,$3*1,0,$1-$4,$2,$3-$4-$5,$3+$4+$5,0*%",
    r"%ADD15DONUTVAR,0.8X0.4*%",
    r"D10*",
    r"%TO.C,R1*%%TO.P,R1,1*%",
    "X1000000\r\n00Y-100000000D03*",
    r'%TO.C,R1,"10k, 1%"*%%TO.P,R1,2*%',
    r"X107000000Y-100000000D03*",
    r"%TD.P*%",
    r"D12*",
    r"%TO.N,GND*%X100000000Y-110000000D02*",
    r"X150000000Y-110000000D01*",
    r"G74*",
    r"%TO.N,VCC*%",
    r"X100000000Y-120000000D02*",
    r"G03X",
    r"150000000Y-120000000I2500000J0D01*",
    r"%LPC*%%LMX*%",
    r"D11*",
    r"X120000000Y-130000000D03*",
    r"%LPD*%%LM0*%",
    r"M02*",
]) + "\r\ntrailing junk after the end"
OLD_GERBER = ("G04 old plotter*\n%DIPPOS*%\n%FSTIX24Y24*%\n%MOIN*%\n%ADD10C,0.01*%\nD10*\nX1234Y5678D03*\n"
              "M02*\n")
DRILL_KICAD = """M48
; DRILL file {KiCad drill file format}
; FORMAT={-:-/ absolute}/{-:-/ metric}/{-:-/ decimal}
; #@! TF.CreationDate,2026-11-20T10:00:00+01:00*%
; #@! TF.GenerationSoftware,KiCad,Pcbnew,8.0.0*%
; #@! TF.FileFunction,Plated,1,2,PTH
METRIC,TZ
T01C0.800
T02C1.000
%
G90
G05
T01
X10.0Y20.0
X30.0Y20.0
X30.0Y40.0
T02
X50.0Y60.0
X50.0Y60.0G85X60.0Y60.0
M30
X99.0Y99.0
"""
DRILL_ALTIUM = """M48
;FILE_FORMAT=2:4
;TYPE=NON_PLATED
;UNITS=MM
;CREATION_DATE=18:52:31 (11/20/26)
;LAYER=TOP ;LAYER=BOTTOM ;LAYER=MID1
INCH,LZ
T1 C0.0236
T2 F00 S00 C0.0354
%
G90
G05
T1
X123456Y654321
Y111111
T3
X222222Y222222
M30
"""
ODB_FILES = {  # an ODB++ job: a folder of steps, each with layers, packed into one archive
    "demo/misc/info": "ODB++ Job 1.1\n\nJOB  demo\nUNITS MM\nSNAP  1000\nATTRIBUTES 0\n",
    "demo/misc/attrlist": ".0\n",
    "demo/steps/pcblayer/profile": "OBJ VG 0 0 4000000\nSEC BG 0 0\n",
    "demo/steps/pcblayer/eda/data": "NET 0 1 GND\n",
    "demo/steps/pcblayer/layers/top/features": "OBJ VG 0 0\nSEC CG 0 0\n5000 5000 r200\nSEC END\n",
    "demo/steps/pcblayer/layers/top/attrlist": ".0\n",
    "demo/steps/pcblayer/layers/top/symbols/round": "VE 0.0 0.0 0 1.0 0\n",
    "demo/steps/pcblayer/layers/bottom/features": "SEC CG 0 0\nSEC END\n",
    "demo/steps/array/eda/data": "NET 0 1 VCC\n",
    "demo/symbols/round": "VE 0.0 0.0 0 1.0 0\n",
}


def ipc_record(pad_type: str, net: str, reference: str, pin: str, hole: str = "D0000") -> str:
    """One test record as the netlist dialect of IPC-D-356 writes it: fixed columns, 80 characters wide."""
    return (f"3{pad_type}7{net:<14}   {reference:<6}-{pin:<4} {hole}PA00"
            f"X+0100000Y+0100000X+000Y+000R000 S0      ")


IPC = "\n".join([
    "C  IPC-D-356A Netlist",
    "C",
    "P  JOB demo",
    "P  UNITS CUST 1",
    "P  REV 02",
    "P  TITLE Front end",
    "C",
    "C  Net name mapping:",
    "C",
    "P  NNAME0 /Analog/Supply rail 3V3",
    "C",
    ipc_record("1", "GND", "R1", "A01", "D0080"),
    ipc_record("1", "GND", "R1", "A02"),
    ipc_record("2", "VCC", "C1", "1"),
    ipc_record("2", "NNAME0", "C1", "2"),
    ipc_record("1", "N/C", "J1", "1"),
    ipc_record("1", "VCC", "VIA", "00", "D0060"),
    "378GND   L01 X+0100000Y+0100000X+0200000Y+0100000*",
    "9",
]) + "\n"


# ------------------------------------------------------------------------ helpers
def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path, **settings) -> list:
    drafts = list(connector.extract(context(path, home, **settings)))
    assert not (home / "tmp").exists()  # the source was only read: no scratch folder was ever asked for
    for draft in drafts:
        assert json.loads(json.dumps(draft.fields, allow_nan=False)) == draft.fields
        json.dumps(draft.evidence, allow_nan=False)
    return drafts


def written(path: Path, content: str | bytes, *, crlf: bool = False, bom: bool = False) -> Path:
    """A source file as a tool may write it on any platform: with CRLF line ends, with a byte order mark."""
    raw = content.encode("utf-8") if isinstance(content, str) else content
    if crlf:
        raw = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xef\xbb\xbf" + raw if bom else raw)
    return path


def odb_archive(kind: str, files: dict[str, str] = ODB_FILES) -> bytes:
    """An ODB++ job packed in memory: a compressed tar, as ODB++ is packed, or else a zip."""
    buffer = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, text in files.items():
                archive.writestr(name, text)
    else:
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, text in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(text.encode("utf-8"))
                archive.addfile(info, io.BytesIO(text.encode("utf-8")))
    return buffer.getvalue()


def job_with(file_count: int) -> dict[str, str]:
    files = {"demo/misc/info": "ODB++ Job 1.1\nJOB  huge\n"}
    files.update({f"demo/steps/p/layers/lyr{index // 5}/file{index % 5}": "" for index in range(file_count - 1)})
    return files


# ------------------------------------------------------------------------- KiCad
def test_a_kicad_board_is_read_for_its_parts_its_nets_its_layers_and_its_outline(tmp_path: Path) -> None:
    home = tmp_path / "home"
    source = written(tmp_path / "source" / "demo.kicad_pcb", KICAD_BOARD, crlf=True, bom=True)
    board, *parts = read(pcb.KicadConnector(), source, home)

    assert board.kind == "pcb" and board.locator == "root" and board.level == Level.PARSED
    assert board.method == "deterministic" and board.tags == ["pcb", "kicad_pcb"]
    assert board.title == "demo.kicad_pcb · LNA stage"
    assert board.fields["title_block"] == {"title": "LNA stage", "date": "2026-11-20", "rev": "B",
                                           "company": "Examples Inc", "comment 1": "first pass"}
    assert board.fields["version"] == 20240108 and board.fields["generator"] == "pcbnew"
    assert board.fields["paper"] == "A4"
    assert board.fields["layers"] == [
        {"id": 0, "name": "F.Cu", "type": "signal", "alias": None},
        {"id": 31, "name": "B.Cu", "type": "signal", "alias": None},
        {"id": 36, "name": "B.SilkS", "type": "user", "alias": "B.Silkscreen"},
        {"id": 44, "name": "Edge.Cuts", "type": "user", "alias": None},
    ]
    assert board.fields["stackup"][2] == {"name": "dielectric 1", "type": "core", "material": "FR4",
                                          "thickness": "0.5", "epsilon_r": "4.2", "loss_tangent": "0.02"}
    assert board.fields["nets"] == ["GND", "VCC"]
    assert board.fields["footprints"] == [{"reference": "R1", "value": "10k"}, {"reference": "C3", "value": "100n"}]

    derived = board.fields["derived"]
    assert "endpoints of Edge.Cuts items, arcs not interpolated" in derived["method"]
    assert (derived["n_footprints"], derived["n_pads"], derived["n_nets"]) == (3, 5, 2)
    assert derived["outline_bbox_mm"] == [100, 50, 151, 120]
    assert (derived["outline_width_mm"], derived["outline_height_mm"]) == (51, 70)
    assert board.evidence["derived"] == derived["method"]

    assert [(part.kind, part.locator, part.parent) for part in parts] == [
        ("component", "ref:R1", "root"), ("component", "ref:C3", "root")]
    resistor = parts[0]
    assert resistor.title == "R1 · 10k · Resistor_SMD:R_0603_1608Metric"
    assert {key: resistor.fields[key] for key in ("reference", "value", "footprint", "layer", "at")} == {
        "reference": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric", "layer": "F.Cu",
        "at": [100, 50, 90]}
    assert resistor.fields["file"] == "demo.kicad_pcb" and "siblings" not in resistor.fields
    assert resistor.evidence == {"source": "footprint"}
    assert "R1 10k" in board.text and "C3 100n" in board.text and "GND" in board.text and "F.Cu" in board.text
    assert [item.name for item in source.parent.iterdir()] == [source.name]  # nothing was written next to it


def test_boards_as_an_older_kicad_or_a_damaged_file_writes_them_are_still_read(tmp_path: Path) -> None:
    home = tmp_path / "home"
    connector = pcb.KicadConnector()

    old, resistor = read(connector, written(tmp_path / "old.kicad_pcb", LEGACY_BOARD), home)
    assert old.kind == "pcb" and "note" not in old.fields  # the form has no outer pair: nothing is missing
    assert old.fields["title_block"]["comment 1"] == "first pass" and old.fields["version"] == 20171130
    assert old.fields["footprints"] == [{"reference": "R2", "value": "4k7"}] and old.fields["nets"] == ["GND"]
    assert [(layer["id"], layer["name"]) for layer in old.fields["layers"]] == [(0, "F.Cu"), (31, "B.Cu"), (44, "Edge.Cuts")]
    assert old.fields["derived"]["outline_bbox_mm"] == [10, 20, 40, 50]
    assert (resistor.locator, resistor.fields["at"], resistor.fields["footprint"]) == (
        "ref:R2", [20, 30, 180], "Resistor_SMD:R_0603")

    cut, *cut_parts = read(connector, written(tmp_path / "cut.kicad_pcb", KICAD_BOARD[:KICAD_BOARD.index("(gr_line")]), home)
    assert cut.kind == "pcb" and "1 closing brackets are missing" in cut.fields["note"]
    assert cut.fields["footprints"] == [{"reference": "R1", "value": "10k"}, {"reference": "C3", "value": "100n"}]
    assert "outline_bbox_mm" not in cut.fields["derived"] and [part.locator for part in cut_parts] == [
        "ref:R1", "ref:C3"]  # the parts that were still complete are found

    drafts = read(connector, written(tmp_path / "unannotated.kicad_pcb", UNANNOTATED), home)
    assert [draft.locator for draft in drafts] == ["root", "ref:R?", "ref:R?#2"]  # one reference, two parts
    ids = [asset_id_for(draft, "kicad", "1", "hash") for draft in drafts]
    assert len(set(ids)) == len(ids)
    assert [draft.fields["value"] for draft in drafts[1:]] == ["10k", "22k"]

    (escaped,) = read(connector, written(tmp_path / "t.kicad_sch", ESCAPED), home)
    assert escaped.fields["title_block"] == {"title": 'Réseau "alpha"', "date": "2026-11-01"}
    assert escaped.title == 't.kicad_sch · Réseau "alpha"'


def test_a_schematic_a_symbol_library_a_footprint_and_a_worksheet_are_read_for_what_they_hold(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    connector = pcb.KicadConnector()

    sheet, *parts = read(connector, written(tmp_path / "front.kicad_sch", KICAD_SCHEMATIC), home)
    assert sheet.kind == "schematic" and sheet.tags == ["schematic", "kicad_sch"]
    assert len(parts) == 2 and all(part.kind == "component" for part in parts)
    assert {part.fields["reference"] for part in parts} == {"R12", "#PWR01"}
    assert sheet.fields["symbols"] == [{"reference": "R12", "value": "47k", "lib_id": "Device:R"},
                                       {"reference": "#PWR01", "value": "GND", "lib_id": "power:GND"}]
    assert {key: value for key, value in sheet.fields["derived"].items() if key != "method"} == {
        "n_symbols": 2, "n_wires": 3, "n_junctions": 2, "n_sheets": 1}
    assert sheet.fields["title_block"]["title"] == "Sensor front end" and "R12 47k" in sheet.text

    (library,) = read(connector, written(tmp_path / "demo.kicad_sym", KICAD_SYMBOLS), home)
    assert library.kind == "symbol_library" and library.tags == ["symbol_library", "kicad_sym"]
    assert library.fields["symbols"] == [{"name": "Device:R", "reference": "R", "value": "R"},
                                         {"name": "Amplifier:AMP", "reference": "U", "value": "AMP"},
                                         {"name": "Single", "reference": "D", "value": "D"}]
    assert library.fields["derived"]["pins"] == {"Device:R": 2, "Amplifier:AMP": 8, "Single": 2}
    assert "Amplifier:AMP" in library.text

    (footprint,) = read(connector, written(tmp_path / "r_0603.kicad_mod", KICAD_FOOTPRINT), home)
    assert footprint.kind == "symbol_library" and footprint.fields["format"] == "KiCad footprint"
    assert footprint.fields["name"] == "Resistor_SMD:R_0603_1608Metric" and footprint.fields["attr"] == ["smd"]
    assert (footprint.fields["reference"], footprint.fields["value"]) == ("REF**", "R_0603_1608Metric")
    assert footprint.fields["derived"] == {"method": "counts of the items found in the parsed file", "n_pads": 2}

    (frame,) = read(connector, written(tmp_path / "a4.kicad_wks", KICAD_WORKSHEET), home)
    assert frame.kind == "worksheet" and frame.fields["derived"]["items"] == {"line": 2, "tbtext": 1}


def test_an_empty_board_is_still_a_board_and_what_is_not_kicad_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    connector = pcb.KicadConnector()
    (board,) = read(connector, written(tmp_path / "empty.kicad_pcb", "(kicad_pcb)"), home)
    assert board.kind == "pcb" and board.level == Level.PARSED and board.fields["derived"]["n_footprints"] == 0

    for content in ("", "   \n", "just words", '<eagle version="9">\n</eagle>', b"\x00\x01\x02(kicad_pcb"):
        with pytest.raises(ValueError, match="KiCad file could not be read"):
            read(connector, written(tmp_path / "x.kicad_pcb", content), home)

    # A string that is never closed: what comes before it is still reported, and the file says where it tore.
    (torn,) = read(connector, written(tmp_path / "torn.kicad_sch", '(kicad_sch (title_block (title "never'), home)
    assert torn.kind == "schematic" and "quoted string is never closed" in torn.fields["note"]
    assert "closing brackets are missing" not in torn.fields["note"]

    monkeypatch.setattr(pcb, "MAX_FILE_MB", 0)
    (cataloged,) = read(connector, written(tmp_path / "big.kicad_pcb", "(kicad_pcb)"), home)
    assert cataloged.level == Level.CATALOG and cataloged.kind == "file"
    assert cataloged.fields["note"] == "larger than 0 MB: registered, not parsed"


# ------------------------------------------------------------------------- Eagle
def test_an_eagle_board_is_read_and_each_placed_part_becomes_an_asset(tmp_path: Path) -> None:
    home = tmp_path / "home"
    board, *parts = read(pcb.EagleConnector(), written(tmp_path / "demo.brd", EAGLE_BOARD, crlf=True), home)

    assert board.kind == "pcb" and board.title == "demo.brd" and board.tags == ["pcb", "brd"]
    assert board.fields["format"] == "Eagle board" and board.fields["version"] == "9.6.2"
    assert board.fields["layers"] == [{"number": 1, "name": "Top"}, {"number": 16, "name": "Bottom"},
                                      {"number": 20, "name": "Dimension"}]
    assert board.fields["parts"] == [{"reference": "R1", "value": "10k", "package": "R0603"},
                                     {"reference": "R2", "value": "4k7", "package": "R0603"},
                                     {"reference": "C1", "value": "100n", "package": "C0603"}]
    assert board.fields["nets"] == ["GND", "VCC"] and board.fields["design_rules"]["layerSetup"] == "(1*16)"
    assert board.fields["derived"]["n_parts"] == 3 and board.fields["derived"]["pads"] == {"GND": 3, "VCC": 1}

    assert [(part.locator, part.parent) for part in parts] == [("part:R1", "root"), ("part:R2", "root"),
                                                               ("part:C1", "root")]
    assert parts[0].title == "R1 · 10k · R0603" and parts[0].evidence == {"source": "element"}
    assert {key: parts[0].fields[key] for key in ("reference", "value", "library", "package", "x", "y", "rotation")} == {
        "reference": "R1", "value": "10k", "library": "rcl", "package": "R0603", "x": 20.32, "y": 35.56,
        "rotation": "R90"}
    assert "rotation" not in parts[1].fields  # Eagle writes no angle for a part that was not turned
    assert "R1 10k" in board.text and "GND" in board.text and "Top" in board.text


def test_an_eagle_schematic_counts_the_pins_of_each_net_and_its_sheets(tmp_path: Path) -> None:
    home = tmp_path / "home"
    schematic, *parts = read(
        pcb.EagleConnector(), written(tmp_path / "front.schdoc", EAGLE_SCHEMATIC, crlf=True, bom=True), home)

    assert schematic.kind == "schematic" and schematic.tags == ["schematic", "schdoc"]
    assert schematic.fields["format"] == "Eagle schematic" and schematic.fields["nets"] == ["GND", "N$1"]
    assert schematic.fields["parts"][0] == {"reference": "R1", "value": "10k", "device": "R0603"}
    assert {key: value for key, value in schematic.fields["derived"].items() if key != "method"} == {
        "n_parts": 3, "n_nets": 2, "n_sheets": 2, "pins": {"GND": 2, "N$1": 2}}
    assert [(part.locator, part.title) for part in parts] == [
        ("part:R1", "R1 · 10k · R0603"), ("part:R2", "R2 · 47k · R0603"), ("part:X1", "X1")]


@pytest.mark.parametrize(("name", "content", "note"), [
    ("main.PcbDoc", pcb.OLE_MAGIC + bytes(64), "a binary Altium document (OLE compound file)"),
    ("main.SchDoc", pcb.OLE_MAGIC + bytes(8), "a binary Altium document (OLE compound file)"),
    ("demo.PrjPcb", "[Design Explorer]\r\nDocumentCount=1\r\n\r\n[Document1]\r\nDocumentPath=PCB1.PcbDoc\r\n",
     "not an Eagle XML document"),
    ("orcad.brd", b"\x00\x01Board file\x00\x00", "a binary file, not Eagle XML"),
])
def test_altium_documents_are_registered_with_a_note_and_not_reported_broken(
    tmp_path: Path, name: str, content: bytes | str, note: str,
) -> None:
    (draft,) = read(pcb.EagleConnector(), written(tmp_path / name, content), tmp_path / "home")
    assert draft.level == Level.CATALOG and draft.kind == "file" and draft.locator == "root"
    assert note in draft.fields["note"] and draft.fields["note"].endswith("registered, not parsed")


def test_an_eagle_file_that_cannot_be_parsed_is_reported_not_swallowed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    connector = pcb.EagleConnector()
    for content in (b'<eagle version="9"><drawing><board><elements><element name="R1"',
                    b"<html><body>not a board</body></html>",
                    EAGLE_BOARD.replace("</elements>", "</elements></wrongly>").encode("utf-8")):
        with pytest.raises(ValueError, match="Eagle file could not be read"):
            read(connector, written(tmp_path / "broken.brd", content), home)

    # Entities can make a small file expand without end. The file is registered and says why.
    entities = b'<?xml version="1.0"?><!DOCTYPE eagle [<!ENTITY a "aaaa">]><eagle version="9"/>'
    (draft,) = read(connector, written(tmp_path / "entities.brd", entities), home)
    assert draft.level == Level.CATALOG and "declares XML entities" in draft.fields["note"]


# ------------------------------------------------------------------------ Gerber
def test_a_gerber_is_read_for_its_format_its_function_and_its_apertures(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (copper,) = read(pcb_exchange.GerberConnector(), written(tmp_path / "demo-F_Cu.gtl", GERBER, bom=True), home)
    fields = copper.fields

    assert copper.kind == "gerber" and copper.tags == ["gerber", "gtl", "x2"] and copper.level == Level.PARSED
    assert copper.title == "demo-F_Cu.gtl · Copper,L1,Top"
    assert fields["format"] == "Gerber X2" and fields["fs"] == "FSLAX46Y46" and fields["mo"] == "MM"
    assert fields["units"] == "mm" and fields["zero_omission"] == "leading zeros omitted"
    assert fields["notation"] == "absolute" and fields["x_digits"] == [4, 6] and fields["y_digits"] == [4, 6]
    assert fields["file_function"] == ["Copper", "L1", "Top"]
    assert fields["attributes"]["GenerationSoftware"] == ["KiCad", "Pcbnew", "8.0.0"]
    assert fields["attributes"]["Mfr"] == ["Acme, Inc."]  # a quoted field keeps its comma
    assert fields["attributes"]["Mfr.Acme.PartNumber"] == ["123-456"]  # a user's own attribute keeps its owner
    assert fields["apertures"] == [{"code": 10, "template": "R", "modifiers": "1.600000X1.600000"},
                                   {"code": 11, "template": "C", "modifiers": "1.600000"},
                                   {"code": 12, "template": "C", "modifiers": "0.200000"},
                                   {"code": 15, "template": "DONUTVAR", "modifiers": "0.8X0.4"}]
    assert fields["aperture_functions"] == ["SMDPad,CuDef", "ComponentPad", "Conductor"]
    assert fields["components"] == ["R1"] and fields["nets"] == ["GND", "VCC"]

    derived = fields["derived"]
    assert (derived["n_d01"], derived["n_d02"], derived["n_d03"]) == (2, 2, 3)
    assert (derived["n_polarity_changes"], derived["n_mirror_changes"], derived["n_macros"]) == (2, 2, 1)
    assert derived["extents"] == {"unit": "mm", "min": [100.0, -130.0], "max": [150.0, -100.0],
                                  "size": [50.0, 30.0]}
    assert copper.evidence["derived"] == derived["method"]

    assert fields["comments"] == [
        "EasyProtel, it's a demo", "Plotted from <path> for <address>",
        "#@! TF.GenerationSoftware,KiCad,Pcbnew,8.0.0", "#@! TF.FileFunction,Copper,L1,Top"]  # as written
    assert fields["comments_redacted"] is True  # where the plotter's machine kept its files is not indexed
    assert "R1" in copper.text and "GND" in copper.text

    # An older plotter: no attributes, inches, trailing zeros left out, and coordinates that are steps.
    (old,) = read(pcb_exchange.GerberConnector(), written(tmp_path / "old.gbr", OLD_GERBER), home)
    assert old.fields["format"] == "Gerber RS-274X" and old.tags == ["gerber", "gbr"]
    assert (old.fields["zero_omission"], old.fields["notation"], old.fields["units"]) == (
        "trailing zeros omitted", "incremental", "inch")
    assert old.fields["derived"]["n_d03"] == 1
    assert old.fields["derived"]["extents"] == {
        "unit": "inch", "min": [12.34, 56.78], "max": [12.34, 56.78], "size": [0.0, 0.0],
    }
    assert "file_function" not in old.fields and "comments_redacted" not in old.fields


# ---------------------------------------------------------------------- Excellon
@pytest.mark.parametrize(("name", "text", "units", "zeros", "tools", "hits"), [
    ("demo-PTH.drl", DRILL_KICAD, "METRIC", "TZ",
     [{"tool": "T01", "diameter": "0.800", "type": "PLATED"}, {"tool": "T02", "diameter": "1.000", "type": "PLATED"}],
     {"T01": 3, "T02": 2}),
    ("demo-NPTH.drl", DRILL_ALTIUM, "INCH", "LZ",
     [{"tool": "T1", "diameter": "0.0236", "type": "NON_PLATED"},
      {"tool": "T2", "diameter": "0.0354", "type": "NON_PLATED"},
      {"tool": "T3", "diameter": None, "type": "NON_PLATED"}],
     {"T1": 2, "T3": 1}),
])
def test_a_drill_file_lists_its_tools_and_counts_the_holes_of_each(
    tmp_path: Path, name: str, text: str, units: str, zeros: str, tools: list, hits: dict,
) -> None:
    (drill,) = read(pcb_exchange.ExcellonConnector(), written(tmp_path / name, text, crlf=True), tmp_path / "home")
    fields = drill.fields
    assert drill.kind == "drill" and fields["format"] == "Excellon" and drill.tags == ["drill", "drl"]
    assert (fields["units"], fields["zeros"]) == (units, zeros)
    assert fields["tools"] == tools  # as written: the tool number, its diameter, the plating stated for it
    assert fields["derived"]["hits"] == hits and fields["derived"]["n_hits"] == sum(hits.values())
    assert "coordinate lines" in fields["derived"]["method"] and drill.evidence["derived"] == fields["derived"]["method"]
    if "T01" in hits:  # KiCad: the attributes ride in comments, a slot on one line is one hit, M30 ends the file
        assert fields["file_function"] == ["Plated", "1", "2", "PTH"] and fields["type"] == "PLATED"
        assert fields["header"] == {"FORMAT": "{-:-/ absolute}/{-:-/ metric}/{-:-/ decimal}"}
        assert drill.title == "demo-PTH.drl · PLATED" and "T01 0.800" in drill.text
    else:  # Altium: the format and the plating are key = value comments, the tool list uses spaces
        assert fields["number_format"] == "2:4" and fields["type"] == "NON_PLATED"
        assert fields["header"]["FILE_FORMAT"] == "2:4" and fields["header"]["LAYER"].startswith("TOP")


# --------------------------------------------------------------------- IPC-D-356
def test_an_ipc_d_356_file_is_read_for_its_records_and_its_nets(tmp_path: Path) -> None:
    home = tmp_path / "home"
    connector = pcb_exchange.Ipc356Connector()
    (netlist,) = read(connector, written(tmp_path / "demo.ipc356", IPC), home)
    fields = netlist.fields

    assert netlist.kind == "pcb" and fields["format"] == "IPC-D-356" and "netlist" in netlist.tags
    assert fields["job"] == "demo" and fields["parameters"] == {
        "JOB": "demo", "UNITS": "CUST 1", "REV": "02", "TITLE": "Front end"}
    assert fields["nets"] == ["GND", "VCC", "/Analog/Supply rail 3V3"]  # a long net comes in through its alias
    assert fields["references"] == ["R1", "C1", "J1"] and "R1" in netlist.text and "GND" in netlist.text
    assert {key: value for key, value in fields["derived"].items() if key != "method"} == {
        "n_test_points": 6, "n_nets": 3, "n_references": 3,
        "records": {"C": 6, "P": 5, "317": 4, "327": 2, "378": 1, "9": 1}}
    assert netlist.evidence["derived"] == fields["derived"]["method"]

    # The other dialect lays its records out differently. Its records are counted; no column is guessed at.
    pins = ("P 01 R1     A01              -  T  X-0.750 Y-1.000 X0.000 Y0.000 X0.000 Y0.000 S0\n"
            "P 01 GND   R1     A02              -  T  X-0.750 Y-1.000 X0.000 Y0.000 X0.000 Y0.000 S0\n"
            "C  0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
            "Q00000*\n")
    (counted,) = read(connector, written(tmp_path / "pins.ipc356", pins), home)
    assert counted.fields["derived"]["records"] == {"P": 2, "C": 1, "Q": 1}
    assert counted.fields["derived"]["n_test_points"] == 2 and "nets" not in counted.fields


# -------------------------------------------------------------------------- ODB++
@pytest.mark.parametrize("kind", ["tgz", "zip"])
def test_an_odb_job_is_listed_without_being_unpacked(tmp_path: Path, kind: str) -> None:
    source = written(tmp_path / f"demo.{kind}", odb_archive(kind))
    (board,) = read(pcb_exchange.OdbConnector(), source, tmp_path / "home")
    fields = board.fields

    assert board.kind == "pcb" and fields["format"] == "ODB++" and board.level == Level.PARSED
    assert (fields["job"], fields["units"]) == ("demo", "MM") and fields["info"]["header"] == "ODB++ Job 1.1"
    assert fields["steps"] == [
        {"name": "pcblayer", "layers": ["top", "bottom"], "profile": True, "eda_data": True},
        {"name": "array", "layers": [], "eda_data": True}]
    assert {key: value for key, value in fields["derived"].items() if key != "method"} == {
        "n_members": 10, "n_steps": 2, "n_layer_folders": 2, "n_eda_data": 2}
    assert "pcblayer" in board.text and "bottom" in board.text
    assert [item.name for item in source.parent.iterdir()] == [source.name]  # listed in memory, never unpacked


def test_an_archive_with_more_files_than_any_board_job_has_is_registered_and_not_unpacked(
    tmp_path: Path,
) -> None:
    connector = pcb_exchange.OdbConnector()
    limit = pcb_exchange.MAX_MEMBERS
    for kind in ("tgz", "zip"):
        source = written(tmp_path / "bombs" / f"bomb.{kind}", odb_archive(kind, job_with(limit + 1)))
        names = sorted(item.name for item in source.parent.iterdir())
        (draft,) = read(connector, source, tmp_path / "home")
        assert draft.level == Level.CATALOG and draft.kind == "file"
        assert draft.fields["note"] == f"more than {limit} files: registered, not parsed"
        assert sorted(item.name for item in source.parent.iterdir()) == names  # nothing was unpacked

    # The limit itself is not over it.
    (edge,) = read(connector, written(tmp_path / "edge.tgz", odb_archive("tgz", job_with(limit))), tmp_path / "home")
    assert edge.kind == "pcb" and edge.fields["derived"]["n_members"] == limit


def test_a_drill_file_with_more_tools_than_any_program_has_is_counted_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pcb_exchange, "MAX_TOOLS", 3)
    text = "M48\nMETRIC,TZ\n" + "".join(f"T{n:02}C0.5\n" for n in range(1, 6)) + "%\nG90\n"
    text += "".join(f"T{n:02}\nX1.0Y1.0\n" for n in range(1, 6)) + "M30\n"
    (drill,) = read(pcb_exchange.ExcellonConnector(), written(tmp_path / "many.drl", text), tmp_path / "home")
    assert len(drill.fields["tools"]) == 3
    assert drill.fields["derived"]["tools_omitted"] == 2
    assert drill.fields["derived"]["hits"]["(before any tool is selected)"] == 2
    assert drill.fields["derived"]["n_hits"] == 5


def test_an_ipc_file_naming_more_nets_than_the_reader_keeps_apart_counts_them_as_a_lower_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pcb_exchange, "MAX_DISTINCT", 5)
    lines = [ipc_record("1", f"N{n:03}", f"U{n}", "1") for n in range(8)]
    (counted,) = read(pcb_exchange.Ipc356Connector(), written(tmp_path / "wide.ipc356", "\n".join(lines) + "\n"),
                      tmp_path / "home")
    assert counted.fields["nets"] == [f"N{n:03}" for n in range(5)]
    assert counted.fields["derived"]["n_nets"] == 5  # a lower bound, and the method says so
    assert "lower bounds" in counted.fields["derived"]["method"]


# ----------------------------------------------------------------- unreadable files
@pytest.mark.parametrize(("connector", "content", "name"), [
    (pcb.KicadConnector(), "just words", "x.kicad_sym"),
    (pcb.EagleConnector(), b'<eagle version="9"><drawing>', "x.pcbdoc"),
    (pcb_exchange.GerberConnector(), "just words", "x.gbl"),
    (pcb_exchange.ExcellonConnector(), "M48\n%\nM30\n", "x.x2"),
    (pcb_exchange.Ipc356Connector(), "hello\nworld\n", "x.ipc356"),
    (pcb_exchange.OdbConnector(), b"not an archive", "x.odb"),
    (pcb_exchange.OdbConnector(), b"PK\x03\x04 broken zip", "x.odb"),
])
def test_a_file_of_one_of_these_formats_that_cannot_be_read_is_reported_not_swallowed(
    tmp_path: Path, connector, content: str | bytes, name: str,
) -> None:
    with pytest.raises(ValueError, match="could not be read"):
        read(connector, written(tmp_path / name, content), tmp_path / "home")


@pytest.mark.parametrize("connector", [
    pcb.KicadConnector(), pcb_exchange.GerberConnector(), pcb_exchange.ExcellonConnector(),
    pcb_exchange.Ipc356Connector(),  # Eagle keeps a binary file at the catalog with a note: an old board is binary
])
def test_a_text_format_that_holds_binary_data_is_reported_not_swallowed(
    tmp_path: Path, connector, name: str = "x.bin",
) -> None:
    with pytest.raises(ValueError, match="could not be read: it holds binary data"):
        read(connector, written(tmp_path / name, b"\x00\x01\x02\x00"), tmp_path / "home")


def test_a_file_over_the_size_limit_is_registered_by_every_connector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pcb, "MAX_FILE_MB", 0)
    monkeypatch.setattr(pcb_exchange, "MAX_FILE_MB", 0)
    for connector in CONNECTORS:
        source = written(tmp_path / f"source{CONNECTORS.index(connector)}" / "big.bin", "(some content)")
        (draft,) = read(connector, source, tmp_path / "home")
        assert draft.level == Level.CATALOG and draft.kind == "file"
        assert draft.fields["note"] == "larger than 0 MB: registered, not parsed"


# ------------------------------------------------------------------------ pipeline
def test_the_pipeline_stores_what_the_connectors_report_and_only_reads_the_source(tmp_path: Path) -> None:
    from conftest import make_ingestor, snapshot
    from design_kb.config import RootConfig
    from design_kb.connectors.catalog import CatalogConnector
    from design_kb.registry import build_registry

    claimed = [extension for connector in CONNECTORS for extension in connector.extensions]
    assert len(claimed) == len(set(claimed))  # no two connectors answer to the same extension
    assert {family_of(extension) for extension in claimed} == {"pcb"}  # and each belongs to this family

    data = tmp_path / "data"
    written(data / "demo.kicad_pcb", KICAD_BOARD)
    written(data / "demo.brd", EAGLE_BOARD)
    written(data / "demo-F_Cu.gtl", GERBER)
    written(data / "demo-PTH.drl", DRILL_KICAD)
    written(data / "demo.ipc356", IPC)
    written(data / "demo.odb", odb_archive("tgz"))
    written(data / "demo.PcbDoc", pcb.OLE_MAGIC + bytes(16))
    written(data / "broken.gbr", "just words")
    before = snapshot(data)

    home = tmp_path / "home"
    store, ingestor = make_ingestor(home, build_registry([*CONNECTORS, CatalogConnector()]))
    report = ingestor.scan(RootConfig(name="demo", path=data))

    assert report.ok == 7 and report.degraded == 1 and (report.empty, report.failed, report.missing) == (0, 0, 0)
    board = dict(store.get_file("demo", "demo.kicad_pcb"))
    assert board["status"] == "ok" and board["level"] == 1 and board["n_assets"] == 3
    assert board["connector_id"] == "kicad"
    kinds = [row[0] for row in store.conn.execute(
        "SELECT a.kind FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id WHERE fa.file_id = ? "
        "ORDER BY fa.ordinal", (board["file_id"],))]
    assert kinds == ["pcb", "component", "component"]
    altium = dict(store.get_file("demo", "demo.PcbDoc"))
    assert altium["status"] == "ok" and altium["level"] == 0 and altium["n_assets"] == 1
    broken = dict(store.get_file("demo", "broken.gbr"))
    assert broken["status"] == "degraded" and "Gerber file could not be read" in broken["error"]
    assert snapshot(data) == before  # the source tree was only read
    assert not (home / "tmp").exists() or not any((home / "tmp").iterdir())
