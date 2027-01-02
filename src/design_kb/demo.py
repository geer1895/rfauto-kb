"""A demo that needs nothing but the package: sample files, a library, a scored evaluation.

    dkb demo [--folder <a new folder>] [--library <a folder for its own library>]

It writes a small, deliberately mixed set of files (notes, a datasheet page,
tables, a recipe, S-parameters, a netlist, an HDL module, CAD, a board, a
picture, a script) into the folder, registers it as the root ``demo`` of a
library of its own, scans it, and scores the retrieval evaluation set that was
written next to the files. The library is the point: the demo never adds
anything to the one you keep your own material in. To try it and throw it away
is to delete two folders.

What it prints is what the package does on those files with whatever optional
extras are installed. Cases that need an extra that is missing are reported as
skipped, never as passed. Everything in the folder is synthetic and says so;
nothing is taken from a real project.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Any

from .config import LibraryConfig, RootConfig
from .connectors import default_registry
from .eval import evaluate, load_cases
from .pipeline import Ingestor
from .store import Store

README = """# design-kb demo folder

Everything here is synthetic sample material written by `dkb demo`. It was indexed
into a library of its own (the folder next to this one, named like it with
`-library` appended); your own library was not touched.

- `handbook/`: two pages of notes. `dividers.md` is the subject; `couplers.md`
  uses many of the same words about something else, so that a search which only
  matches words is caught.
- `datasheets/`: a datasheet as HTML (a table, a figure with a caption) and a
  page of measurement notes.
- `data/`: a CSV table of limits and a YAML recipe.
- `rf/`: a two-port Touchstone file (`DB`), a complex `RI` Touchstone file
  (for Smith chart and waveform search), a SPICE netlist and a Verilog module.
- `runs/`: a synthetic `wilkinson_power_divider` run folder with an `eval_point`
  trajectory (for `prior`, `find-design` and `convergence`).
- `knowledge/`: a synthetic troubleshooting `rule` and `sensitivity_ranking`.
- `cad/`: the same bracket as STEP, STL and DXF.
- `board/`: a KiCad board with its Gerber and drill files.
- `images/`: the same label as SVG and as PNG.
- `scripts/`: a Python script.
- `eval.yaml`: the retrieval evaluation set. Run `dkb eval --set eval.yaml`.
"""

DIVIDERS = """# A Short Handbook of Power Dividers

Sample text written by `dkb demo`.

## The isolation resistor

The 100 ohm resistor between the output ports absorbs the odd mode. Place it
within 0.5 mm of the output ports to keep the isolation above 20 dB.

## Choosing the arms

Each arm is a quarter wavelength long at the centre frequency with an impedance
of 70.7 ohm. On FR-4 with a height of 1.6 mm that is about 1.9 mm wide.

## Measurements

Measure the divider after a full two-port calibration at the ends of the cables.
The through standard defines the reference plane.
"""

COUPLERS = """# Branchline Couplers: Sample Notes

Sample text written by `dkb demo`.

## The isolated port

The isolated port of a branchline coupler is terminated in 50 ohm. Isolation
above 20 dB needs equal arm lengths.

## Choosing the arms

Each arm is a quarter wavelength long at the centre frequency. On FR-4 the
width follows the impedance.
"""

DATASHEET = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>WD-2242 power divider datasheet</title>
<meta name="author" content="demo"></head><body>
<h1>WD-2242 power divider</h1>
<p>Sample datasheet written by dkb demo. A two-way divider for the 2.4 GHz band.</p>
<h2 id="ratings">Absolute maximum ratings</h2>
<p>Input power 10 W continuous. Operating temperature -40 to +85 degrees Celsius.</p>
<h2 id="specs">Electrical specifications</h2>
<table id="specs-table"><tr><th>Parameter</th><th>Min</th><th>Max</th><th>Unit</th></tr>
<tr><td>Frequency range</td><td>2.3</td><td>2.5</td><td>GHz</td></tr>
<tr><td>Output isolation</td><td>20</td><td></td><td>dB</td></tr>
<tr><td>Input return loss</td><td>15</td><td></td><td>dB</td></tr></table>
<figure id="dim"><img src="../images/label.svg" alt="Package outline" width="120" height="60">
<figcaption>Figure 1. Dimension drawing: 10.0 mm by 5.0 mm.</figcaption></figure>
</body></html>
"""

NOTES = """Evaluation notes for the WD-2242 divider (sample, written by dkb demo).

The board is Rogers RO4350B, 0.508 mm thick. On the first prototype the measured
centre frequency was 2.42 GHz and the input return loss -19 dB. The isolation
resistor was moved 0.3 mm closer to the ports on the second prototype.
"""

LIMITS = """parameter,limit,unit
return_loss_db,15,dB
isolation_db,20,dB
amplitude_balance_db,0.2,dB
"""

RECIPE = """# Sample recipe written by dkb demo.
model: wilkinson_power_divider
params:
  arm_len_mm: {value: 18.3}
  series_w_mm: {value: 0.42}
  substrate: rogers4350b_h0.508
setup:
  freq_range_ghz: [2.0, 3.0]
  points: 21
"""

S2P = """!Sample two-port data written by dkb demo. Not a measurement.
!S-parameter file for the WD-2242 divider
# GHz S DB R 50
2.0  -9.90  120  -3.12  75  -3.10  -80  -14.2  10
2.4  -19.30  -40  -3.05  70  -3.02  -85  -23.8  -15
2.8  -11.40  150  -3.18  60  -3.14  -95  -15.1  30
"""

NETLIST = """* Sample low-pass filter written by dkb demo
.subckt LOWPASS IN OUT PARAMS: FC=1G
R1 IN N1 50
C1 N1 0 {1/(6.28*FC*50)}
E1 OUT 0 N1 0 1
.ends LOWPASS
.model DMOD D
"""

VERILOG = """// Sample counter written by dkb demo
module counter #(parameter WIDTH = 8) (
    input  wire             clk,
    input  wire             reset,
    output reg [WIDTH-1:0]  count
);
    always @(posedge clk) begin
        if (reset) count <= {WIDTH{1'b0}};
        else       count <= count + 1'b1;
    end
endmodule
"""

STEP = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('Sample bracket written by dkb demo'),'demo');
FILE_NAME('bracket.step','2026-01-01T00:00:00',('demo'),('demo'),'dkb demo','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));
ENDSEC;
DATA;
#1=PRODUCT('Demo bracket','BR-001','An L-shaped sample bracket');
#2=SI_UNIT(.MILLI.,.METRE.);
#3=CARTESIAN_POINT('',(0.0,0.0,0.0));
#4=CARTESIAN_POINT('',(30.0,20.0,2.0));
#5=CARTESIAN_POINT('',(-0.5,0.0,0.0));
#6=MANIFOLD_SOLID_BREP('Bracket body',#20);
#7=ADVANCED_FACE('',(#21),#22,.F.);
#8=ADVANCED_FACE('',(#23),#24,.T.);
#9=ADVANCED_FACE('',(#25),#26,.T.);
ENDSEC;
END-ISO-10303-21;
"""

STL = """solid demo_bracket
facet normal 0 0 1
  outer loop
    vertex 0 0 0
    vertex 30 0 0
    vertex 0 20 0
  endloop
endfacet
facet normal 0 0 1
  outer loop
    vertex 0 0 2
    vertex 30 0 2
    vertex 0 20 2
  endloop
endfacet
endsolid demo_bracket
"""

DXF = """  0
SECTION
  2
HEADER
  9
$ACADVER
  1
AC1032
  9
$INSUNITS
 70
     4
  0
ENDSEC
  0
SECTION
  2
TABLES
  0
TABLE
  2
LAYER
  0
LAYER
  2
OUTLINE
  0
ENDTAB
  0
ENDSEC
  0
SECTION
  2
ENTITIES
  0
LINE
  8
OUTLINE
 10
0.0
 20
0.0
 11
30.0
 21
0.0
  0
LINE
  8
OUTLINE
 10
30.0
 20
0.0
 11
30.0
 21
20.0
  0
CIRCLE
  8
OUTLINE
 10
5.0
 20
5.0
 40
2.0
  0
ENDSEC
  0
EOF
"""

KICAD = """(kicad_pcb (version 20221018) (generator "demo")
  (title_block (title "Demo divider board") (rev "A") (company "demo"))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "VCC")
  (net 2 "OUT1")
  (footprint "Resistor_SMD:R_0603"
    (layer "F.Cu")
    (at 105 50)
    (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS"))
    (property "Value" "100" (at 0 1.5 0) (layer "F.Fab"))
    (pad "1" smd rect (at -0.4 0) (size 0.4 0.4) (layers "F.Cu") (net 1 "VCC"))
    (pad "2" smd rect (at 0.4 0) (size 0.4 0.4) (layers "F.Cu") (net 2 "OUT1"))
  )
  (gr_line (start 95 40) (end 115 40) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 115 40) (end 115 60) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 115 60) (end 95 60) (layer "Edge.Cuts") (width 0.1))
  (gr_line (start 95 60) (end 95 40) (layer "Edge.Cuts") (width 0.1))
)
"""

GERBER = """G04 Sample copper layer written by dkb demo*
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.200*%
%ADD11R,1.500X1.500*%
%TF.FileFunction,Copper,L1,Top*%
%TF.FilePolarity,Positive*%
G01*
G75*
D10*
X95000000Y40000000D02*
X115000000Y40000000D01*
X115000000Y60000000D01*
D11*
X105000000Y50000000D03*
M02*
"""

DRILL = """M48
;DRILL file {written by dkb demo} (sample board)
;FORMAT={-:-/ absolute / metric / decimal}
;FILE_FORMAT=3.3
METRIC
T1C0.800
T2C1.600
%
G90
G05
T1
X95.0Y40.0
X115.0Y40.0
T2
X100.0Y50.0
T0000
M30
"""

SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="120mm" height="60mm" viewBox="0 0 120 60">
<title>Divider layout label</title><desc>Sample label written by dkb demo.</desc>
<g id="copper" inkscape:label="Top copper" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape">
<path id="arm-a" d="M10 30 L45 10 L110 10" stroke="#b87333" stroke-width="3" fill="none"/>
<path id="arm-b" d="M10 30 L45 50 L110 50" stroke="#b87333" stroke-width="3" fill="none"/>
<rect id="resistor" x="104" y="12" width="3" height="36" fill="#c9a000"/>
</g>
<text x="2" y="34">PORT 1</text><text x="100" y="8">PORT 2</text><text x="100" y="58">PORT 3</text>
<text x="40" y="30">R = 100 ohm</text>
</svg>
"""

SCRIPT = '''"""Sample analysis script written by dkb demo."""


def load_s2p(path):
    """Read a two-port Touchstone file and return its frequencies in GHz."""
    frequencies = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.startswith(("!", "#")):
                continue
            frequencies.append(float(line.split()[0]))
    return frequencies


class Divider:
    """A two-way power divider with its measured data."""

    def __init__(self, name, arm_len_mm):
        self.name = name
        self.arm_len_mm = arm_len_mm

    def is_within_band(self, low_ghz, high_ghz):
        return low_ghz <= 2.4 <= high_ghz


if __name__ == "__main__":
    print(load_s2p("divider.s2p"))
'''

EVAL = """# Retrieval evaluation set for the demo folder. Run: dkb eval --set eval.yaml
# couplers.md repeats many of the words of dividers.md about another subject:
# a case answered by couplers.md is not answered.
- query: isolation resistor placement
  expect: {file: handbook/dividers.md, kind: section, text: "0.5 mm"}
- query: width of the 70.7 ohm arm on FR-4
  expect: {file: handbook/dividers.md, text: "1.9 mm"}
- query: isolated port terminated in 50 ohm
  expect: {file: handbook/couplers.md, not_file: handbook/dividers.md}
- query: two-port calibration reference plane
  expect: {file: handbook/dividers.md, text: "reference plane"}
- query: absolute maximum input power WD-2242
  extras: [bs4]
  expect: {file: datasheets/divider_datasheet.html, text: "10 W"}
- query: output isolation specification frequency range
  extras: [bs4]
  expect: {file: datasheets/divider_datasheet.html, kind: table}
- query: dimension drawing 10.0 mm by 5.0
  extras: [bs4]
  expect: {file: datasheets/divider_datasheet.html, kind: figure}
- query: measured centre frequency RO4350B second prototype
  expect: {file: datasheets/review_notes.txt, text: "2.42 GHz"}
- query: return loss limit table
  expect: {file: data/limits.csv, kind: table, text: "return_loss_db"}
- query: recipe wilkinson_power_divider arm_len_mm
  expect: {file: data/recipe.yaml, kind: recipe}
- query: WD-2242 divider S-parameter file
  expect: {file: rf/divider.s2p, kind: s_param}
- query: LOWPASS subcircuit
  expect: {file: rf/lowpass.sp, text: "LOWPASS"}
- query: counter module verilog
  expect: {file: rf/counter.v}
- query: demo bracket STEP units
  expect: {file: cad/bracket.step, kind: cad}
- query: demo_bracket facets
  expect: {file: cad/bracket.stl, kind: cad}
- query: OUTLINE layer circle DXF
  expect: {file: cad/outline.dxf, kind: cad, text: "OUTLINE"}
- query: R1 100 ohm VCC footprint
  expect: {file: board/board.kicad_pcb}
- query: drill tools 0.800
  expect: {file: board/board.drl}
- query: Divider layout label PORT 1
  expect: {file: images/label.svg, kind: vector}
- query: load_s2p function
  expect: {file: scripts/analyze.py, text: "load_s2p"}
"""

S2P_RI = """!Sample complex RI two-port data written by dkb demo. Not a measurement.
!Passive reciprocal sweep across 2.0-2.8 GHz for Smith chart and waveform demos
# GHz S RI R 50
2.0  -0.220  0.240  -0.420  0.560  -0.420  0.560  -0.180  0.120
2.2  -0.120  0.140  -0.180  0.680  -0.180  0.680  -0.100  0.090
2.4   0.080 -0.070   0.240  0.660   0.240  0.660   0.050 -0.040
2.6   0.140  0.090   0.560  0.410   0.560  0.410   0.100  0.060
2.8   0.240 -0.150   0.680  0.080   0.680  0.080   0.160 -0.100
"""

DEMO_RUN_META = """{
  "run_id": "demo_wilkinson_001",
  "study_name": "demo_wilkinson",
  "model": "wilkinson_power_divider",
  "adapter": "openems",
  "status": "done",
  "algorithm": "synthetic_demo_sweep",
  "seed": 42,
  "timestamp": "2026-01-01T00:00:00Z"
}
"""

DEMO_RUN_RECIPE = """# Synthetic run recipe written by dkb demo.
model: wilkinson_power_divider
params:
  arm_len_mm: {value: 18.4, unit: mm}
  series_w_mm: {value: 0.36, unit: mm}
  shunt_w_mm: {value: 1.08, unit: mm}
  substrate: ro4350b
objectives:
  - name: s11_db_max_in_band
    band: [2.3, 2.5]
optimization:
  params:
    arm_len_mm: {low: 16.5, high: 21.5}
    series_w_mm: {low: 0.25, high: 0.50}
    shunt_w_mm: {low: 0.90, high: 1.30}
setup:
  solver: openems
  freq_range_ghz: [2.0, 2.8]
  points: 5
"""

DEMO_RUN_METRICS = """{
  "cost": 0.18,
  "band_ghz": [2.3, 2.5],
  "params": {
    "arm_len_mm": 18.4,
    "series_w_mm": 0.36,
    "shunt_w_mm": 1.08
  },
  "metrics": {
    "s11_db_max_in_band": -19.3,
    "s21_db_mean_in_band": -3.12
  }
}
"""

DEMO_TRIAL_0 = """{
  "trial_number": 0,
  "params": {"arm_len_mm": 20.6, "series_w_mm": 0.45, "shunt_w_mm": 1.22},
  "metrics": {"s11_db_max_in_band": -9.8, "s21_db_mean_in_band": -3.55},
  "cost": 1.45,
  "state": "COMPLETE"
}
"""

DEMO_TRIAL_1 = """{
  "trial_number": 1,
  "params": {"arm_len_mm": 19.5, "series_w_mm": 0.40, "shunt_w_mm": 1.15},
  "metrics": {"s11_db_max_in_band": -13.1, "s21_db_mean_in_band": -3.31},
  "cost": 0.82,
  "state": "COMPLETE"
}
"""

DEMO_TRIAL_2 = """{
  "trial_number": 2,
  "params": {"arm_len_mm": 18.8, "series_w_mm": 0.38, "shunt_w_mm": 1.10},
  "metrics": {"s11_db_max_in_band": -16.2, "s21_db_mean_in_band": -3.19},
  "cost": 0.41,
  "state": "COMPLETE"
}
"""

DEMO_TRIAL_3 = """{
  "trial_number": 3,
  "params": {"arm_len_mm": 18.4, "series_w_mm": 0.36, "shunt_w_mm": 1.08},
  "metrics": {"s11_db_max_in_band": -19.3, "s21_db_mean_in_band": -3.12},
  "cost": 0.18,
  "state": "COMPLETE"
}
"""

DEMO_RULES = """# Synthetic design rules written by dkb demo.
rules:
  - id: DEMO-R001
    category: tuning
    applicable_models: [wilkinson_power_divider]
    description: If the centre frequency sits too high, lengthen arm_len_mm proportionally to f_meas / f_target.
    formula: "L_new = L_old * (f_meas / f_target)"
    hint: Adjust arm_len_mm before modifying shunt_w_mm.
"""

DEMO_SENSITIVITY = """# Synthetic sensitivity ranking written by dkb demo.
schema: sensitivity.v1
batch_id: demo_batch_01
templates:
  wilkinson_power_divider:
    method: sobol
    target_quantity: s11_db_max_in_band
    n_samples: 32
    seed: 42
    source_run: demo_wilkinson_001
    ranking:
      - {param: arm_len_mm, elasticity: 0.72, score: 0.72}
      - {param: series_w_mm, elasticity: 0.24, score: 0.24}
      - {param: shunt_w_mm, elasticity: 0.05, score: 0.05}
"""

FILES = {
    "README.md": README, "eval.yaml": EVAL,
    "handbook/dividers.md": DIVIDERS, "handbook/couplers.md": COUPLERS,
    "datasheets/divider_datasheet.html": DATASHEET, "datasheets/review_notes.txt": NOTES,
    "data/limits.csv": LIMITS, "data/recipe.yaml": RECIPE,
    "rf/divider.s2p": S2P, "rf/divider_ri.s2p": S2P_RI, "rf/lowpass.sp": NETLIST, "rf/counter.v": VERILOG,
    "runs/wilkinson_demo/meta.json": DEMO_RUN_META,
    "runs/wilkinson_demo/recipe.snapshot.yaml": DEMO_RUN_RECIPE,
    "runs/wilkinson_demo/results/metrics.json": DEMO_RUN_METRICS,
    "runs/wilkinson_demo/trials/trial_0.json": DEMO_TRIAL_0,
    "runs/wilkinson_demo/trials/trial_1.json": DEMO_TRIAL_1,
    "runs/wilkinson_demo/trials/trial_2.json": DEMO_TRIAL_2,
    "runs/wilkinson_demo/trials/trial_3.json": DEMO_TRIAL_3,
    "knowledge/rules.yaml": DEMO_RULES,
    "knowledge/sensitivity.yaml": DEMO_SENSITIVITY,
    "cad/bracket.step": STEP, "cad/bracket.stl": STL, "cad/outline.dxf": DXF,
    "board/board.kicad_pcb": KICAD, "board/board.top.gbr": GERBER, "board/board.drl": DRILL,
    "images/label.svg": SVG, "scripts/analyze.py": SCRIPT,
}


def png(path: Path, width: int = 96, height: int = 48) -> None:
    """A small picture with the standard library only: a label with three bars."""
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

    rows = bytearray()
    for y in range(height):
        rows.append(0)  # no filter
        for x in range(width):
            on = (12 <= x < 84 and 8 <= y < 14) or (12 <= x < 60 and 20 <= y < 26) or (12 <= x < 72 and 32 <= y < 38)
            rows += b"\x20\x20\x20" if on else b"\xf0\xf0\xf0"
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(rows)))
                     + chunk(b"IEND", b""))


def write_samples(folder: Path) -> list[str]:
    """Write the demo files. The folder must be new or empty, so nothing is ever overwritten."""
    if folder.exists() and any(folder.iterdir()):
        raise ValueError(f"{folder} is not empty: the demo writes into a new or empty folder")
    written = []
    for name, text in FILES.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        written.append(name)
    (folder / "images").mkdir(exist_ok=True)
    png(folder / "images" / "label.png")
    written.append("images/label.png")
    return written


def run_demo(config: LibraryConfig, folder: Path, *, k: int = 5, min_recall: float = 0.9) -> dict[str, Any]:
    """Write the samples, index them as the root ``demo``, score the evaluation set, and say whether it passed."""
    folder = folder.resolve()
    written = write_samples(folder)
    config.home.mkdir(parents=True, exist_ok=True)
    root = RootConfig(name="demo", path=folder, exclude=["eval.yaml"])  # the questions are not material
    config.roots = [item for item in config.roots if item.name != "demo"] + [root]
    config.save()
    store = Store.open(config.home / "dkb.sqlite3")
    try:
        scan = Ingestor(store, default_registry(config.connectors_disabled), config.home, config.ingest,
                        guard=True).scan(root)
        scored = evaluate(store, load_cases(folder / "eval.yaml"), k=k)
    finally:
        store.close()
    from .connectors import MODULE_TO_EXTRA, install_hint_for_extras

    recall = scored["recall_at_k"]
    scanned = scan.to_dict()
    skipped_reasons: list[str] = []
    missing_extras: set[str] = set()
    for item in scored.get("results") or []:
        if item.get("status") != "skipped":
            continue
        reason = str(item.get("reason") or "")
        if reason and reason not in skipped_reasons:
            skipped_reasons.append(reason)
        if reason.startswith("needs:"):
            for mod in reason[len("needs:"):].split(","):
                mod_name = mod.strip()
                if mod_name in MODULE_TO_EXTRA:
                    missing_extras.add(MODULE_TO_EXTRA[mod_name])
    return {
        "folder": str(folder), "library": str(config.home), "files_written": len(written),
        "scan": {key: scanned[key] for key in ("seen", "ok", "empty", "degraded", "failed", "seconds")},
        "evaluation": scored,
        "skipped_reasons": skipped_reasons,
        "missing_extras": sorted(missing_extras),
        "missing_extras_hint": install_hint_for_extras(missing_extras),
        "passed": recall is not None and recall >= min_recall,
        "min_recall": min_recall,
    }
