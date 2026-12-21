"""End-to-end English RF/Microwave retrieval evaluation (42 queries, 7 categories).

Builds a deterministic, 100% synthetic zero-NDA corpus spanning Markdown notes,
YAML datasheets, CSV spec matrix, Touchstone 2.0 ``.s2p``, STEP ``.step``,
IPC-2581 ``.cvg``, IBIS ``.ibs``, and HFSS ``.ffd`` files, scans it through the
real :class:`~design_kb.pipeline.Ingestor`, and scores
``examples/eval_english_rf.yaml`` via pure-core :func:`hybrid_search`.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

from design_kb.config import RootConfig
from design_kb.connectors import default_registry
from design_kb.pipeline import Ingestor
from design_kb.search import SearchQuery, hybrid_search
from design_kb.store import Store

EVAL_YAML = Path(__file__).resolve().parents[1] / "examples" / "eval_english_rf.yaml"
MIN_QUERIES = 40
MIN_RECALL_AT_5 = 0.95
MIN_MRR_AT_5 = 0.88


def _build_synthetic_ffd() -> str:
    """Valid HFSS far-field .ffd pattern centered at theta=0 deg (2.4 GHz)."""
    lines = [
        "0 180 19",
        "0 180 3",
        "Frequency 2.4GHz",
        "AcceptedPower 1.0",
    ]
    for i in range(19):
        theta_deg = i * 10.0
        th_rad = math.radians(theta_deg)
        # Broadside directive lobe with realistic sidelobe floor
        co_mag = max(0.05, abs(math.cos(th_rad)) ** 2.2)
        if theta_deg >= 120.0:
            co_mag = 0.10
        cross_mag = co_mag * 0.04
        for _j in range(3):
            lines.append(f"{co_mag:.5f} 0.00000 {cross_mag:.5f} 0.00000")
    return "\n".join(lines) + "\n"


def _build_synthetic_corpus(root: Path) -> dict[str, str]:
    """Return relative-path -> file-content map for 30 zero-NDA RF artifacts."""
    files: dict[str, str] = {
        # -------------------------------------------------- notes/ (IEEE-style Markdown)
        "notes/siw_bandpass_filter.md": """# X-Band SIW Bandpass Filter Design Note

A four-pole substrate-integrated waveguide (SIW) bandpass filter is synthesized for
10.0 GHz operation with an inductive iris coupling topology. The cavity width is
14.2 mm with 0.6 mm metallized via posts at a 1.1 mm center-to-center pitch to
suppress electromagnetic leakage between adjacent cavities.

## Key Metrics
- Center frequency: 10.0 GHz
- Fractional bandwidth: 6.5%
- Passband insertion loss: 1.8 dB typical
- Stopband rejection at 11.2 GHz: 38 dB
- Return loss across passband: better than 16 dB
""",
        "notes/hairpin_microstrip_filter.md": """# Hairpin Microstrip Filter at 2.4 GHz

This fifth-order Chebyshev hairpin microstrip filter uses folded half-wavelength
coupled resonators printed on a low-loss hydrocarbon substrate. Tap-feed points
are tuned along the outer resonators to match the 50 ohm source and load ports
without requiring quarter-wave matching sections.

## Performance Summary
- Operating center frequency: 2.4 GHz
- Fractional bandwidth: 8.0%
- Second harmonic spurious suppression: 32 dB with stepped-impedance spurs
- Midband insertion loss: 1.4 dB
""",
        "notes/wilkinson_power_divider.md": """# Equal-Split Wilkinson Power Divider

A single-section planar Wilkinson power divider splits input energy evenly into
two in-phase output ports. Each branch uses a 70.7 ohm quarter-wavelength
transmission line connecting the common node to the output ports, bridged by a
100 ohm thin-film isolation resistor.

## Design Targets
- Operating frequency: 2.4 GHz
- Port impedance: 50 ohm nominal
- Amplitude balance: within 0.15 dB
- Phase balance: within 1.2 degrees
- Output port isolation: 23 dB minimum
""",
        "notes/branchline_quadrature_coupler.md": """# Quadrature Branch-Line Coupler (90-Degree Hybrid)

The single-section quadrature branch-line coupler forms a four-port 90-degree
hybrid fabricated on a 0.508 mm dielectric core. Series arms are set to
35.35 ohm while shunt arms remain at 50 ohm to obtain an equal 3 dB power split
with 90-degree relative phase between the through and coupled ports.

## Measured Expectations
- Nominal split: 3 dB per output port
- Phase imbalance across band: +/- 2.0 degrees
- Directivity and isolation: 22 dB typical
- Dielectric thickness: 0.508 mm
""",
        "notes/rat_race_hybrid_ring.md": """# Rat-Race Hybrid Ring Coupler (5.8 GHz)

This 180-degree rat-race hybrid ring coupler uses a 1.5-wavelength circular
transmission line with characteristic impedance of 70.7 ohm. Feeding the sum
port yields equal in-phase outputs, while exciting the difference port creates
two outputs 180 degrees out of phase.

## Band Targets
- Operating center frequency: 5.8 GHz
- Sum-to-difference port isolation: greater than 28 dB
- Insertion loss beyond ideal 3 dB split: 0.45 dB
""",
        "notes/patch_antenna_design.md": """# Rectangular Microstrip Patch Antenna Design

An inset-fed rectangular microstrip patch antenna driven by the
`MicrostripPatchFeed` feed-line transition is designed for broadside radiation
at a resonant frequency of 2.4 GHz. The inset depth adjusts the input edge
impedance down to match the 50 ohm microstrip feed line.

## Radiation Characteristics
- Resonant frequency (f0): 2.4 GHz
- Input return loss: S11 below -20 dB at resonance
- Peak realized gain: 7.1 dBi
- Half-power beamwidth (HPBW): 78 deg E-plane, 82 deg H-plane
- Sidelobe level (SLL): -18 dB relative to main beam
- Cross-polarization discrimination (XPD): 24 dB on boresight
""",
        "notes/vna_trl_calibration.md": """# Vector Network Analyzer TRL Calibration Procedure

Accurate fixture de-embedding on a vector network analyzer requires a
thru-reflect-line calibration kit built on the exact same substrate and trace
cross-section as the device under test. The calibration shifts the measurement
reference plane directly to the device ports and removes launch parasitics.

## Kit Requirements
- Zero-length thru standard for port alignment
- Symmetric short or open reflect standard
- Quarter-wave line standard covering 20 to 160 degrees electrical length
- Post-calibration dynamic range: greater than 95 dB
""",
        "notes/center_frequency_drift.md": """# Center Frequency Shift and Thermal Drift Analysis

Printed resonant filters exhibit a measurable center frequency shift across
industrial temperature extremes (-40 C to +85 C). Both copper trace expansion
and the substrate dielectric temperature coefficient contribute to the resonant
drift, with moisture ingress shifting the band downward.

## Mitigation
- Select low-TCDk hydrocarbon ceramic laminates
- Seal exposed resonant edges against humidity
- Leave capacitive trim pads for post-assembly tuning
""",
        "notes/stub_length_optimization.md": """# Open-Circuited Stub Length Optimization

This note documents the gradient-free optimization of open-circuited matching
stub length and shunt position to widen the matched bandwidth of a single-stage
amplifier input network. Sensitivity sweeps verify that a +/- 0.05 mm etch
tolerance maintains acceptable passband reflection.

## Workflow
- Baseline stub length: 7.42 mm
- Final length after optimization: 6.95 mm
- Target bandwidth: 500 MHz centered at 3.5 GHz
""",
        "notes/substrate_dispersion_modeling.md": """# Microstrip Substrate Dispersion Modeling

Full-wave electromagnetic modeling of microstrip dispersion compares the
Kirschning-Jansen closed-form equation with finite-element simulations from
1 GHz to 40 GHz. At higher frequencies the effective permittivity climbs toward
the bulk substrate value as fields concentrate inside the dielectric.

## Summary
- Modeling frequency range: 1 to 40 GHz
- Effective permittivity shift on 0.508 mm core: +4.8% at 30 GHz
- Copper surface roughness correction included in loss budget
""",
        "notes/mmwave_transition_loss.md": """# Millimeter-Wave GCPW-to-Microstrip Transition Loss

Vertical coaxial-to-planar launches operating at millimeter-wave frequencies
(28 GHz and 60 GHz) rely on grounded coplanar waveguide sections flanked by a
dense via fence. Tight via spacing pushes parallel-plate waveguide modes above
the operating band and suppresses radiation leakage along the launch.

## Geometry Guidelines
- Via fence pitch: less than lambda/10 at 60 GHz
- Transition loss per launch: 0.35 dB at 28 GHz, 0.72 dB at 60 GHz
- Anti-pad clearance optimized to cancel shunt pad capacitance
""",
        "notes/tdr_impedance_discontinuity.md": """# Time-Domain Reflectometry of Launch Discontinuities

Time-domain reflectometry isolates capacitive and inductive impedance
discontinuities caused by edge-launch connectors and SMD coupling capacitors.
With a 35 ps rise-time step pulse, features separated by 3 mm along a 50 ohm
reference microstrip line are clearly resolved.

## Compensation
- Ground cutout beneath wide launch pad restores 50 ohm profile
- Observed peak impedance dip reduced from 41 ohm to 47.8 ohm
""",
        "notes/fr4_high_freq_tradeoffs.md": """# FR-4 High-Frequency Trade-Offs Above 2 GHz

Standard epoxy-glass FR-4 remains attractive for low-cost control planes, but
high-frequency trade-offs limit its use above 2 GHz. Glass fiber weave skew
causes differential phase errors and periodic permittivity ripples, while the
elevated dissipation factor drives steep insertion loss per inch.

## Comparison Highlights
- Typical relative permittivity: 4.2 to 4.6 depending on resin content
- Typical loss tangent: 0.020 at 2.4 GHz
- Fiber weave spreading recommended for multi-gigabit differential pairs
""",
        "notes/lambda4_transformer_notes.md": """# Quarter-Wave Transformer Matching Equations

A single-section quarter-wave transformer matches a real load resistance to a
50 ohm microstrip reference line when its characteristic impedance equals the
geometric mean of source and load impedances. Multi-section binomial and
Chebyshev stepped transformers widen fractional bandwidth at the cost of length.

## Example Calculation
- Reference microstrip impedance: Z0 = 50 ohm
- Load impedance: 100 ohm
- Required quarter-wave transformer impedance: 70.71 ohm
""",
        "notes/return_loss_matching_5g8.md": """# Broadband 5.8 GHz Matching and Attenuator Pad Verification

An L-section reactive matching network evaluated at 5.8 GHz is verified behind
a precision 3 dB attenuator pad to improve source-load isolation during bench
sweeps. The attenuator reduces standing-wave ripple caused by cable mismatch.
""",
        "notes/polarization_purity_array.md": """# Cross-Polarization Purity of a Dual-Polarized Patch Array

An anechoic range evaluation characterizes the polarization purity and axial
ratio of a 2x2 dual-polarized patch array. Symmetry in the corporate feed
network minimizes spurious orthogonal currents and improves beam isolation.
""",
        # -------------------------------------------- datasheets/ (YAML, MD, CSV)
        "datasheets/ro4350b_laminate.yaml": """material: RO4350B
family: hydrocarbon ceramic woven-glass laminate
dielectric_constant: 3.48
test_frequency_ghz: 10.0
dissipation_factor: 0.0037
thickness_mm: 0.508
copper_cladding_oz: 1.0
tg_celsius: 280
cte_z_ppm_c: 32
moisture_absorption_pct: 0.06
notes: Low-loss RF laminate with tight permittivity tolerance across thermal cycles.
""",
        "datasheets/ro4003c_laminate.yaml": """material: RO4003C
family: hydrocarbon ceramic laminate
dielectric_constant: 3.38
test_frequency_ghz: 10.0
loss_tangent: 0.0027
dissipation_factor: 0.0027
thickness_mm: 0.254
thermal_conductivity_w_mk: 0.71
notes: Non-brominated low loss tangent substrate suited for microwave filters and couplers.
""",
        "datasheets/rt_duroid_5880.yaml": """material: RT/duroid 5880
family: glass microfiber reinforced PTFE composite
dielectric_constant: 2.20
test_frequency_ghz: 10.0
dissipation_factor: 0.0009
thickness_mm: 0.787
notes: Ultra-low-Dk PTFE laminate with uniform electrical properties for millimeter-wave circuits.
""",
        "datasheets/lna_qfn16_datasheet.yaml": """part_number: LNA-2416-S
device_type: low-noise amplifier
package: QFN-16
frequency_band_ghz: [2.3, 2.5]
gain_db: 18.5
noise_figure_db: 0.95
iip3_dbm: 14.0
p1db_out_dbm: 4.0
supply_voltage_v: 3.3
supply_current_ma: 42
impedance_ohm: 50
notes: Internally matched 50 ohm low-noise amplifier in a compact QFN-16 footprint.
""",
        "datasheets/gan_pa_module.yaml": """part_number: PA-3520-G
device_type: GaN power amplifier module
frequency_band_ghz: [3.4, 3.6]
psat_dbm: 43.0
p1db_dbm: 40.5
pae_pct: 58.0
evm_pct_256qam: 1.8
drain_bias_v: 28.0
thermal_resistance_c_w: 1.9
notes: High-efficiency GaN power amplifier delivering strong PAE and linear EVM at 28 V drain bias.
""",
        "datasheets/wd_2242_datasheet.md": """# WD-2242 Two-Way Wilkinson Power Divider Datasheet

The **WD-2242** is a surface-mount planar Wilkinson power divider operating at
2.4 GHz on a 0.508 mm hydrocarbon laminate. Place the 100 ohm isolation resistor
within 0.5 mm of the output ring junction to preserve high-frequency isolation.

| Parameter | Specification |
| --- | --- |
| Part code | WD-2242 |
| Frequency | 2.4 GHz |
| Insertion loss | 3.3 dB max |
| Port isolation | 24 dB min |
| Return loss | 21 dB typ |
""",
        "datasheets/bpf_xband_spec.md": """# X-Band Bandpass Filter Procurement Specification

Procurement specification for a cavity-coupled bandpass filter targeting
radar front-end preselection. Required fractional bandwidth is 6.0% to 7.0%
with passband ripple below 0.3 dB and stopband attenuation above 40 dB at
+/- 1.0 GHz offsets. Maximum group delay variation across the middle 80% of
the passband shall not exceed 0.6 ns.
""",
        "datasheets/substrate_comparison_matrix.csv": """material,dk_10ghz,df_10ghz,thickness_mm,cte_ppm_c,relative_cost,notes
RO4350B,3.48,0.0037,0.508,32,medium,hydrocarbon ceramic balanced cost and loss
RO4003C,3.38,0.0027,0.254,46,medium,low loss tangent microwave laminate
RT/duroid 5880,2.20,0.0009,0.787,237,high,low-Dk PTFE microfiber for mmWave
FR-4,4.40,0.0200,1.600,70,low,fiber weave skew and high loss above 2 GHz
""",
        # ---------------------------------------- models/ (real parsed CAD/EDA/S-param/antenna)
        "models/bpf_2g4_measured.s2p": """! Synthetic Touchstone 2.0 2-port measurement for bandpass filter
! Insertion loss S21 passband check at 2.4 GHz
[Version] 2.0
# GHz S DB R 50
[Number of Ports] 2
[Two-Port Data Order] 21_12
[Number of Frequencies] 5
[Reference] 50 50
[Network Data]
2.00 -1.2 15.0 -26.4 -110.0 -26.4 -110.0 -1.3 14.0
2.20 -4.8 40.0 -9.6 -85.0 -9.6 -85.0 -4.9 38.0
2.40 -22.5 85.0 -1.2 -45.0 -1.2 -45.0 -22.3 83.0
2.60 -5.1 -35.0 -9.2 -10.0 -9.2 -10.0 -5.0 -36.0
2.80 -1.4 -12.0 -25.1 25.0 -25.1 25.0 -1.4 -12.0
[End]
""",
        "models/divider_s2p_ref.s2p": """! Synthetic 2-port through path measurement of a 5.8 GHz divider arm
# GHz S DB R 50
5.40 -14.0 10.0 -3.5 -30.0 -3.5 -30.0 -14.2 11.0
5.80 -21.0 20.0 -3.4 -45.0 -3.4 -45.0 -20.8 19.0
6.20 -15.5 30.0 -3.6 -60.0 -3.6 -60.0 -15.3 28.0
""",
        "models/rf_cavity_housing.step": """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('RF shielding cavity housing assembly'),'2;1');
FILE_NAME('rf_cavity_housing.step','2026-01-15T10:00:00',(''),(''),'ExampleCAD','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#10=SI_UNIT(.MILLI.,.METRE.);
#20=PRODUCT('RF_Cavity_Housing','H-100','Machined aluminum shielding housing');
#21=PRODUCT('RF_Gasket_Lid','H-101','EMI cover lid with conductive gasket');
#30=CARTESIAN_POINT('',(0.0,0.0,0.0));
#31=CARTESIAN_POINT('',(48.0,26.0,12.0));
#40=MANIFOLD_SOLID_BREP('HousingBody',#50);
#50=CLOSED_SHELL('',());
ENDSEC;
END-ISO-10303-21;
""",
        "models/rf_evb_stackup.cvg": """<?xml version="1.0" encoding="UTF-8"?>
<IPC-2581 revision="B">
  <Content roleRef="Owner">
    <FunctionMode mode="ASSEMBLY" level="1"/>
  </Content>
  <Ecad name="RF_EVB_4L">
    <CadData>
      <Layer name="L1_RF_TOP" layerFunction="SIGNAL"/>
      <Layer name="D1_CORE" layerFunction="DIELECTRIC"/>
      <Layer name="L2_GND" layerFunction="PLANE"/>
      <Layer name="D2_PREPREG" layerFunction="DIELECTRIC"/>
      <Layer name="L3_PWR" layerFunction="PLANE"/>
      <Layer name="L4_CTRL" layerFunction="SIGNAL"/>
      <Spec name="SPEC_RO4350B">
        <Dielectric material="RO4350B" er="3.48" tan_delta="0.0037" thickness="0.508"/>
      </Spec>
      <Spec name="SPEC_IMP_50">
        <Impedance type="SINGLE_ENDED" value="50" tolerance="5" unit="ohm" layerRef="L1_RF_TOP"/>
      </Spec>
      <Stackup>
        <StackupLayer layerOrGroupRef="L1_RF_TOP" thickness="0.035"/>
        <StackupLayer layerOrGroupRef="D1_CORE" material="RO4350B" thickness="0.508" er="3.48" tan_delta="0.0037">
          <SpecRef id="SPEC_RO4350B"/>
        </StackupLayer>
        <StackupLayer layerOrGroupRef="L2_GND" thickness="0.035"/>
        <StackupLayer layerOrGroupRef="D2_PREPREG" material="FR-4" thickness="0.200"/>
        <StackupLayer layerOrGroupRef="L3_PWR" thickness="0.035"/>
        <StackupLayer layerOrGroupRef="L4_CTRL" thickness="0.035"/>
      </Stackup>
      <Step name="RF_EVB_4L">
        <Component refDes="U1" part="LNA-2416-S" packageRef="QFN-16" layerRef="L1_RF_TOP"/>
        <Component refDes="J1" part="SMA_EDGE" layerRef="L1_RF_TOP"/>
        <LogicalNet name="RF_IN"/>
        <LogicalNet name="RF_OUT"/>
        <LogicalNet name="GND"/>
      </Step>
    </CadData>
  </Ecad>
</IPC-2581>
""",
        "models/lna_pkg_model.ibs": """[IBIS Ver] 5.1
[File Name] lna_pkg_model.ibs
[Date] January 15, 2026
[Component] LNA_QFN16_BUF
[Manufacturer] ExampleRF
[Notes]
Synthetic IBIS behavioral buffer model with QFN-16 package RLC parasitics
(R_pkg, L_pkg, C_pkg) for signal integrity simulations.
[Package]
R_pkg 0.120 0.095 0.150
L_pkg 1.45nH 1.15nH 1.80nH
C_pkg 0.32pF 0.25pF 0.40pF
[Pin] signal_name model_name R_pin L_pin C_pin
1 RF_IN RF_IO_50OHM 0.10 1.2nH 0.30pF
2 RF_OUT RF_IO_50OHM 0.11 1.3nH 0.31pF
3 GND GND NA NA NA
[Model] RF_IO_50OHM
Model_type I/O
C_comp 0.45pF 0.38pF 0.52pF
Rref 50
Vref 1.65
[End]
""",
        "models/patch_2g4_pattern.ffd": _build_synthetic_ffd(),
    }
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return files


def _load_suite() -> list[dict[str, Any]]:
    raw = yaml.safe_load(EVAL_YAML.read_text(encoding="utf-8"))
    assert isinstance(raw, dict) and isinstance(raw.get("queries"), list)
    return raw["queries"]


def _hit_rel_paths(hit: dict[str, Any]) -> list[str]:
    return [item["rel_path"].replace("\\", "/") for item in (hit.get("files") or [])]


def _format_report(rows: list[dict[str, Any]], recall: float, mrr: float) -> str:
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_cat[row["category"]].append(row)
    lines = [f"English RF eval summary: n={len(rows)} Recall@5={recall:.4f} MRR@5={mrr:.4f}"]
    for cat, items in by_cat.items():
        c_rec = sum(1 for r in items if r["rank"] is not None) / len(items)
        c_mrr = sum(1.0 / r["rank"] for r in items if r["rank"] is not None) / len(items)
        lines.append(f"  {cat:<26} n={len(items)} Recall@5={c_rec:.3f} MRR@5={c_mrr:.3f}")
        for r in items:
            if r["rank"] != 1:
                got = ", ".join(r["top_files"][:3]) or "<no hits>"
                lines.append(
                    f"    - [{r['id']}] rank={r['rank']} query={r['query']!r} "
                    f"expect={r['expect_files']} got=[{got}]"
                )
    return "\n".join(lines)


def test_english_rf_eval_suite(tmp_path: Path) -> None:
    queries = _load_suite()
    assert len(queries) >= MIN_QUERIES, f"expected >= {MIN_QUERIES} queries, got {len(queries)}"

    # Verify balanced 7-category structure and valid file declarations
    corpus_root = tmp_path / "corpus"
    corpus_files = _build_synthetic_corpus(corpus_root)
    assert len(corpus_files) >= 28
    for entry in queries:
        for rel in entry["expect_files"]:
            assert rel in corpus_files, f"query {entry['id']} references unknown file {rel}"

    # Scan corpus with the real default connector registry into a fresh Store
    lib_home = tmp_path / "library"
    lib_home.mkdir()
    store = Store.open(lib_home / "dkb.sqlite3")
    try:
        ingestor = Ingestor(store, default_registry(), lib_home)
        scan_report = ingestor.scan(RootConfig(name="rf_en", path=corpus_root))
        assert scan_report.failed == 0, f"unexpected scan failures: {scan_report.errors}"

        rows: list[dict[str, Any]] = []
        for entry in queries:
            hits, _total = hybrid_search(
                store,
                SearchQuery(text=entry["query"], limit=5),
                mode="word",
            )
            expected = set(entry["expect_files"])
            rank: int | None = None
            top_files: list[str] = []
            for pos, hit in enumerate(hits[:5], start=1):
                rels = _hit_rel_paths(hit)
                top_files.append(rels[0] if rels else "<no file>")
                if rank is None and expected.intersection(rels):
                    rank = pos
            rows.append({
                "id": entry["id"],
                "category": entry["category"],
                "query": entry["query"],
                "expect_files": entry["expect_files"],
                "rank": rank,
                "top_files": top_files,
            })

        n = len(rows)
        recall = sum(1 for r in rows if r["rank"] is not None) / n
        mrr = sum(1.0 / r["rank"] for r in rows if r["rank"] is not None) / n
        report_text = _format_report(rows, recall, mrr)
        print("\n" + report_text)

        assert recall >= MIN_RECALL_AT_5, f"Recall@5 {recall:.4f} < {MIN_RECALL_AT_5}\n{report_text}"
        assert mrr >= MIN_MRR_AT_5, f"MRR@5 {mrr:.4f} < {MIN_MRR_AT_5}\n{report_text}"
    finally:
        store.close()
