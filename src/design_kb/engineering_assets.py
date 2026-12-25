"""Standardized public/synthetic engineering asset tables (Schema v14, pure stdlib).

Manages four read-friendly reference tables:
- ``substrates_dispersion``: nominal dielectric & dispersion parameters
- ``stackups``: layered PCB/RF stackup definitions aligned with StackupIR
- ``vendor_components``: generic/synthetic passive & active RF component specs
- ``pdk_tech_nodes``: public open-source & synthetic BEOL/PDK reference nodes

All built-in seed entries are strictly public textbook/open-PDK nominal values
or explicitly tagged synthetic demo records (zero private or NDA data). All
query results explicitly mark ``derived=True``, ``not_a_solver_result=True``,
and ``is_health_verdict=False``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from .store import Store

SCHEMA_VERSION = "dkb.engineering_assets.v1"

_PUBLIC_SUBSTRATES: tuple[dict[str, Any], ...] = (
    {
        "substrate_id": "sub_fr4_generic",
        "name": "FR-4 (generic)",
        "vendor": "generic_reference",
        "er_nominal": 4.4,
        "tan_delta_nominal": 0.02,
        "ref_freq_ghz": 1.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 1.2,
        "thickness_min_mm": 0.1,
        "thickness_max_mm": 3.2,
        "notes": "Textbook nominal FR-4 glass-epoxy laminate parameters.",
        "source_ref": "textbook_nominal:ipc_generic_fr4",
        "license_or_origin": "textbook_reference",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_ro4350b",
        "name": "RO4350B",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 3.48,
        "tan_delta_nominal": 0.0037,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.6,
        "thickness_min_mm": 0.101,
        "thickness_max_mm": 1.524,
        "notes": "Public datasheet design Dk (10 GHz) for hydrocarbon/ceramic laminate.",
        "source_ref": "public_datasheet_nominal:ro4350b",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_ro4003c",
        "name": "RO4003C",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 3.38,
        "tan_delta_nominal": 0.0027,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.5,
        "thickness_min_mm": 0.203,
        "thickness_max_mm": 1.524,
        "notes": "Public datasheet design Dk (10 GHz) low-loss woven glass laminate.",
        "source_ref": "public_datasheet_nominal:ro4003c",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_rt5880",
        "name": "RT/duroid 5880",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 2.2,
        "tan_delta_nominal": 0.0009,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "constant",
        "roughness_rq_um": 0.3,
        "thickness_min_mm": 0.127,
        "thickness_max_mm": 3.175,
        "notes": "Public datasheet nominal PTFE microfiber composite (mmWave reference).",
        "source_ref": "public_datasheet_nominal:rt5880",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_alumina_995",
        "name": "Alumina 99.5%",
        "vendor": "generic_reference",
        "er_nominal": 9.8,
        "tan_delta_nominal": 0.0002,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "constant",
        "roughness_rq_um": 0.15,
        "thickness_min_mm": 0.127,
        "thickness_max_mm": 1.27,
        "notes": "Textbook thin-film ceramic substrate nominal parameters.",
        "source_ref": "textbook_nominal:alumina_995",
        "license_or_origin": "textbook_reference",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_hr_si",
        "name": "High-Resistivity Silicon",
        "vendor": "generic_reference",
        "er_nominal": 11.7,
        "tan_delta_nominal": 0.001,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "debye",
        "roughness_rq_um": 0.05,
        "thickness_min_mm": 0.1,
        "thickness_max_mm": 0.725,
        "notes": "Synthetic high-resistivity silicon reference for mmWave/IC demos.",
        "source_ref": "synthetic_demo:hr_si",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "substrate_id": "sub_ro3003",
        "name": "RO3003",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 3.0,
        "tan_delta_nominal": 0.001,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.4,
        "thickness_min_mm": 0.127,
        "thickness_max_mm": 1.524,
        "notes": "Public nominal ceramic-filled PTFE composite parameters (10 GHz).",
        "source_ref": "public_datasheet_nominal:ro3003",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_ro3010",
        "name": "RO3010",
        "vendor": "Rogers (public nominal)",
        "er_nominal": 10.2,
        "tan_delta_nominal": 0.0022,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.45,
        "thickness_min_mm": 0.127,
        "thickness_max_mm": 1.27,
        "notes": "Public nominal high-Dk ceramic-filled PTFE laminate parameters (10 GHz).",
        "source_ref": "public_datasheet_nominal:ro3010",
        "license_or_origin": "public_datasheet_nominal",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_isola_astra_mt77_class",
        "name": "Astra MT77-class (Synthetic)",
        "vendor": "Isola-class (synthetic template)",
        "er_nominal": 3.0,
        "tan_delta_nominal": 0.0017,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.5,
        "thickness_min_mm": 0.076,
        "thickness_max_mm": 1.524,
        "notes": "Desensitized synthetic ultra-low-loss mmWave/high-speed laminate template.",
        "source_ref": "synthetic_template:isola_astra_mt77_class",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "substrate_id": "sub_isola_fr408hr_class",
        "name": "FR408HR-class (Synthetic)",
        "vendor": "Isola-class (synthetic template)",
        "er_nominal": 3.68,
        "tan_delta_nominal": 0.0092,
        "ref_freq_ghz": 10.0,
        "dispersion_model": "djordjevic_sarkar",
        "roughness_rq_um": 0.8,
        "thickness_min_mm": 0.076,
        "thickness_max_mm": 1.524,
        "notes": "Desensitized synthetic mid-loss high-speed digital/RF laminate template.",
        "source_ref": "synthetic_template:isola_fr408hr_class",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "substrate_id": "sub_sapphire_10mk",
        "name": "Sapphire Al2O3 @ 10mK",
        "vendor": "cryo_reference",
        "er_nominal": 11.5,
        "tan_delta_nominal": 1.0e-7,
        "ref_freq_ghz": 5.0,
        "dispersion_model": "constant",
        "roughness_rq_um": 0.002,
        "thickness_min_mm": 0.33,
        "thickness_max_mm": 0.65,
        "notes": "Textbook cryogenic sapphire substrate (temp_regime=10mK, c-axis nominal TLS tan_delta).",
        "source_ref": "literature_nominal:cryo_sapphire_10mk",
        "license_or_origin": "textbook_reference",
        "is_synthetic": 0,
    },
    {
        "substrate_id": "sub_hr_si_10mk",
        "name": "High-Resistivity Silicon @ 10mK",
        "vendor": "cryo_reference",
        "er_nominal": 11.45,
        "tan_delta_nominal": 2.0e-7,
        "ref_freq_ghz": 5.0,
        "dispersion_model": "constant",
        "roughness_rq_um": 0.002,
        "thickness_min_mm": 0.28,
        "thickness_max_mm": 0.725,
        "notes": "Synthetic cryogenic high-resistivity silicon reference (temp_regime=10mK, TLS tan_delta).",
        "source_ref": "synthetic_demo:cryo_hr_si_10mk",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)

_SUBSTRATE_MATERIAL_META: dict[str, dict[str, Any]] = {
    "sub_fr4_generic": {"foil_type": "ED", "glass_style": "1080/2116", "solder_mask_er": 3.8, "solder_mask_tan_delta": 0.025},
    "sub_ro4350b": {"foil_type": "ED", "glass_style": "1080", "solder_mask_er": 3.5, "solder_mask_tan_delta": 0.02},
    "sub_ro4003c": {"foil_type": "ED", "glass_style": "1080", "solder_mask_er": 3.5, "solder_mask_tan_delta": 0.02},
    "sub_rt5880": {"foil_type": "RTF", "glass_style": "PTFE_microfiber", "solder_mask_er": None, "solder_mask_tan_delta": None},
    "sub_ro3003": {"foil_type": "RTF", "glass_style": "ceramic_PTFE", "solder_mask_er": None, "solder_mask_tan_delta": None},
    "sub_ro3010": {"foil_type": "RTF", "glass_style": "ceramic_PTFE", "solder_mask_er": None, "solder_mask_tan_delta": None},
    "sub_isola_astra_mt77_class": {"foil_type": "HVLP", "glass_style": "1035_low_dk", "solder_mask_er": 3.3, "solder_mask_tan_delta": 0.015},
    "sub_isola_fr408hr_class": {"foil_type": "RTF", "glass_style": "2116", "solder_mask_er": 3.7, "solder_mask_tan_delta": 0.022},
}


_PUBLIC_STACKUPS: tuple[dict[str, Any], ...] = (
    {
        "stackup_id": "stk_2l_fr4_ms",
        "name": "2-Layer FR-4 Microstrip (1.6 mm)",
        "layer_count": 2,
        "total_thickness_mm": 1.67,
        "layers": [
            {"name": "L1_TOP", "kind": "conductor", "thickness_mm": 0.035, "material": "copper", "foil_type": "ED"},
            {"name": "CORE_FR4", "kind": "dielectric", "thickness_mm": 1.6, "substrate_id": "sub_fr4_generic", "glass_style": "1080/2116", "solder_mask_er": 3.8, "solder_mask_tan_delta": 0.025},
            {"name": "L2_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper", "foil_type": "ED"},
        ],
        "freq_min_ghz": 0.1,
        "freq_max_ghz": 6.0,
        "notes": "Standard synthetic 2-layer microstrip teaching stackup.",
        "source_ref": "synthetic_demo:stk_2l_fr4",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "stackup_id": "stk_4l_ro4350b_hybrid",
        "name": "4-Layer RO4350B/FR-4 Hybrid RF Stackup",
        "layer_count": 4,
        "total_thickness_mm": 1.54,
        "layers": [
            {"name": "L1_RF", "kind": "conductor", "thickness_mm": 0.035, "material": "copper", "foil_type": "HVLP"},
            {"name": "DIEL_RF", "kind": "dielectric", "thickness_mm": 0.254, "substrate_id": "sub_ro4350b", "glass_style": "1080", "solder_mask_er": 3.5, "solder_mask_tan_delta": 0.02},
            {"name": "L2_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper", "foil_type": "RTF"},
            {"name": "CORE_FR4", "kind": "dielectric", "thickness_mm": 0.9, "substrate_id": "sub_fr4_generic", "glass_style": "2116"},
            {"name": "L3_PWR", "kind": "conductor", "thickness_mm": 0.035, "material": "copper", "foil_type": "ED"},
            {"name": "PP_FR4", "kind": "dielectric", "thickness_mm": 0.246, "substrate_id": "sub_fr4_generic", "glass_style": "1080"},
            {"name": "L4_BOT", "kind": "conductor", "thickness_mm": 0.035, "material": "copper", "foil_type": "ED"},
        ],
        "freq_min_ghz": 1.0,
        "freq_max_ghz": 40.0,
        "notes": "Hybrid 4-layer RF carrier reference stackup compatible with StackupIR.",
        "source_ref": "synthetic_demo:stk_4l_ro4350b_hybrid",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "stackup_id": "stk_6l_hs_sipi",
        "name": "6-Layer High-Speed SI/PI Reference Stackup",
        "layer_count": 6,
        "total_thickness_mm": 1.2,
        "layers": [
            {"name": "L1_SIG", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D1", "kind": "dielectric", "thickness_mm": 0.127, "substrate_id": "sub_ro4003c"},
            {"name": "L2_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D2", "kind": "dielectric", "thickness_mm": 0.25, "substrate_id": "sub_ro4003c"},
            {"name": "L3_SIG", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D3", "kind": "dielectric", "thickness_mm": 0.236, "substrate_id": "sub_fr4_generic"},
            {"name": "L4_PWR", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D4", "kind": "dielectric", "thickness_mm": 0.25, "substrate_id": "sub_ro4003c"},
            {"name": "L5_GND", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
            {"name": "D5", "kind": "dielectric", "thickness_mm": 0.127, "substrate_id": "sub_ro4003c"},
            {"name": "L6_SIG", "kind": "conductor", "thickness_mm": 0.035, "material": "copper"},
        ],
        "freq_min_ghz": 0.01,
        "freq_max_ghz": 56.0,
        "notes": "Synthetic 6-layer 112G/224G channel and PDN demonstration stackup.",
        "source_ref": "synthetic_demo:stk_6l_hs_sipi",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)

_PUBLIC_COMPONENTS: tuple[dict[str, Any], ...] = (
    {
        "component_id": "cmp_cap_0402_1pf_ref",
        "part_number": "REF-CAP-0402-1P0",
        "vendor": "generic_reference",
        "category": "capacitor",
        "package": "0402",
        "nominal_value": 1.0,
        "nominal_unit": "pF",
        "srf_ghz": 8.5,
        "parasitics": {"esr_ohm": 0.12, "esl_nh": 0.35},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.1, 20.0]},
        "notes": "Synthetic 0402 RF MLCC lumped equivalent for matching/PDN tests.",
        "source_ref": "synthetic_demo:cmp_cap_0402_1pf",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_ind_0402_2n2_ref",
        "part_number": "REF-IND-0402-2N2",
        "vendor": "generic_reference",
        "category": "inductor",
        "package": "0402",
        "nominal_value": 2.2,
        "nominal_unit": "nH",
        "srf_ghz": 9.2,
        "parasitics": {"dcr_ohm": 0.15, "cp_pf": 0.09},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.1, 18.0]},
        "notes": "Synthetic 0402 RF inductor lumped equivalent for L-match tests.",
        "source_ref": "synthetic_demo:cmp_ind_0402_2n2",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_res_0402_100r_ref",
        "part_number": "REF-RES-0402-100R",
        "vendor": "generic_reference",
        "category": "resistor",
        "package": "0402",
        "nominal_value": 100.0,
        "nominal_unit": "Ohm",
        "srf_ghz": 15.0,
        "parasitics": {"esl_nh": 0.18, "cp_pf": 0.04},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.01, 20.0]},
        "notes": "Synthetic Wilkinson isolation resistor reference model.",
        "source_ref": "synthetic_demo:cmp_res_0402_100r",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_lna_mmwave_ref",
        "part_number": "REF-LNA-28G-DEMO",
        "vendor": "generic_reference",
        "category": "amplifier",
        "package": "QFN-16",
        "nominal_value": 18.0,
        "nominal_unit": "dB",
        "srf_ghz": None,
        "parasitics": {"nf_db": 2.4, "iip3_dbm": -5.0, "p1db_dbm": -15.0},
        "sparam_summary": {"n_ports": 2, "band_ghz": [24.0, 32.0]},
        "notes": "Synthetic 28 GHz LNA link-budget placeholder.",
        "source_ref": "synthetic_demo:cmp_lna_28g",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_murata_class_0201_100nf",
        "part_number": "SYN-MLCC-0201-100N",
        "vendor": "Murata-class (synthetic template)",
        "category": "capacitor",
        "package": "0201",
        "nominal_value": 100.0,
        "nominal_unit": "nF",
        "srf_ghz": 0.05,
        "parasitics": {"esr_ohm": 0.04, "esl_nh": 0.18, "temp_regime": "room"},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.001, 6.0]},
        "notes": "Desensitized synthetic 0201 PDN decoupling MLCC template.",
        "source_ref": "synthetic_template:murata_class_0201_100nf",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_murata_class_0402_1uf",
        "part_number": "SYN-MLCC-0402-1U0",
        "vendor": "Murata-class (synthetic template)",
        "category": "capacitor",
        "package": "0402",
        "nominal_value": 1.0,
        "nominal_unit": "uF",
        "srf_ghz": 0.012,
        "parasitics": {"esr_ohm": 0.02, "esl_nh": 0.32, "temp_regime": "room"},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.001, 3.0]},
        "notes": "Desensitized synthetic 0402 PDN bulk decoupling MLCC template.",
        "source_ref": "synthetic_template:murata_class_0402_1uf",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_murata_class_0603_10pf",
        "part_number": "SYN-MLCC-0603-10P",
        "vendor": "Murata-class (synthetic template)",
        "category": "capacitor",
        "package": "0603",
        "nominal_value": 10.0,
        "nominal_unit": "pF",
        "srf_ghz": 3.2,
        "parasitics": {"esr_ohm": 0.08, "esl_nh": 0.45, "temp_regime": "room"},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.1, 12.0]},
        "notes": "Desensitized synthetic 0603 RF matching MLCC template.",
        "source_ref": "synthetic_template:murata_class_0603_10pf",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_coilcraft_class_0402_4n7",
        "part_number": "SYN-IND-0402-4N7",
        "vendor": "Coilcraft-class (synthetic template)",
        "category": "inductor",
        "package": "0402",
        "nominal_value": 4.7,
        "nominal_unit": "nH",
        "srf_ghz": 6.5,
        "parasitics": {"dcr_ohm": 0.14, "q_typ": 65.0, "cp_pf": 0.08, "temp_regime": "room"},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.1, 12.0]},
        "notes": "Desensitized synthetic 0402 wirewound RF inductor template.",
        "source_ref": "synthetic_template:coilcraft_class_0402_4n7",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_coilcraft_class_0603_18n",
        "part_number": "SYN-IND-0603-18N",
        "vendor": "Coilcraft-class (synthetic template)",
        "category": "inductor",
        "package": "0603",
        "nominal_value": 18.0,
        "nominal_unit": "nH",
        "srf_ghz": 3.1,
        "parasitics": {"dcr_ohm": 0.11, "q_typ": 92.0, "cp_pf": 0.11, "temp_regime": "room"},
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.05, 8.0]},
        "notes": "Desensitized synthetic 0603 air-core high-Q RF inductor template.",
        "source_ref": "synthetic_template:coilcraft_class_0603_18n",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_cryo_cpw_nb_5g",
        "part_number": "CRYO-CPW-NB-5G0",
        "vendor": "cryo_reference",
        "category": "resonator",
        "package": "on_chip_cpw",
        "nominal_value": 5.0,
        "nominal_unit": "GHz",
        "srf_ghz": None,
        "parasitics": {
            "temp_regime": "10mK",
            "material": "Nb",
            "tc_k": 9.25,
            "lk_nh_per_sq": 0.045,
            "q_int_typ": 1.0e6,
        },
        "sparam_summary": {"n_ports": 2, "band_ghz": [4.0, 6.0]},
        "notes": "Synthetic Nb superconducting CPW readout resonator template at 10 mK.",
        "source_ref": "synthetic_demo:cryo_cpw_nb_5g",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_cryo_cpw_al_6g",
        "part_number": "CRYO-CPW-AL-6G0",
        "vendor": "cryo_reference",
        "category": "resonator",
        "package": "on_chip_cpw",
        "nominal_value": 6.0,
        "nominal_unit": "GHz",
        "srf_ghz": None,
        "parasitics": {
            "temp_regime": "10mK",
            "material": "Al",
            "tc_k": 1.19,
            "lk_nh_per_sq": 0.08,
            "q_int_typ": 5.0e5,
        },
        "sparam_summary": {"n_ports": 2, "band_ghz": [5.0, 7.0]},
        "notes": "Synthetic Al superconducting CPW resonator template at 10 mK.",
        "source_ref": "synthetic_demo:cryo_cpw_al_6g",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_cryo_cpw_ta_5g5",
        "part_number": "CRYO-CPW-TA-5G5",
        "vendor": "cryo_reference",
        "category": "resonator",
        "package": "on_chip_cpw",
        "nominal_value": 5.5,
        "nominal_unit": "GHz",
        "srf_ghz": None,
        "parasitics": {
            "temp_regime": "10mK",
            "material": "Ta",
            "tc_k": 4.47,
            "lk_nh_per_sq": 0.065,
            "q_int_typ": 2.0e6,
        },
        "sparam_summary": {"n_ports": 2, "band_ghz": [4.5, 6.5]},
        "notes": "Synthetic Ta superconducting CPW resonator template at 10 mK.",
        "source_ref": "synthetic_demo:cryo_cpw_ta_5g5",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_cryo_hemt_lna_4k",
        "part_number": "CRYO-HEMT-4K-4TO8G",
        "vendor": "cryo_reference",
        "category": "amplifier",
        "package": "cryo_module",
        "nominal_value": 40.0,
        "nominal_unit": "dB",
        "srf_ghz": None,
        "parasitics": {
            "temp_regime": "4K",
            "material": "InP_HEMT",
            "noise_temp_k": 2.2,
            "power_diss_mw": 8.0,
        },
        "sparam_summary": {"n_ports": 2, "band_ghz": [4.0, 8.0]},
        "notes": "Synthetic 4K cryogenic HEMT LNA readout stage template.",
        "source_ref": "synthetic_demo:cryo_hemt_lna_4k",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_cryo_twpa_10mk",
        "part_number": "CRYO-TWPA-10MK-4TO8G",
        "vendor": "cryo_reference",
        "category": "amplifier",
        "package": "cryo_shielded",
        "nominal_value": 20.0,
        "nominal_unit": "dB",
        "srf_ghz": None,
        "parasitics": {
            "temp_regime": "10mK",
            "material": "Al/Nb",
            "noise_temp_k": 0.22,
            "power_diss_mw": 0.001,
        },
        "sparam_summary": {"n_ports": 2, "band_ghz": [4.0, 8.0]},
        "notes": "Synthetic 10 mK near-quantum-limited TWPA readout amplifier template.",
        "source_ref": "synthetic_demo:cryo_twpa_10mk",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "component_id": "cmp_cryo_att_20db_10mk",
        "part_number": "CRYO-ATT-20DB-10MK",
        "vendor": "cryo_reference",
        "category": "attenuator",
        "package": "sma_cryo",
        "nominal_value": 20.0,
        "nominal_unit": "dB",
        "srf_ghz": None,
        "parasitics": {
            "temp_regime": "10mK",
            "material": "NiCr",
            "atten_db": 20.0,
            "thermal_anchor_k": 0.01,
        },
        "sparam_summary": {"n_ports": 2, "band_ghz": [0.0, 18.0]},
        "notes": "Synthetic cryogenic 20 dB attenuator thermalization template at 10 mK.",
        "source_ref": "synthetic_demo:cryo_att_20db_10mk",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)

_PUBLIC_PDK_NODES: tuple[dict[str, Any], ...] = (
    {
        "node_id": "pdk_ihp_sg13g2_open",
        "name": "IHP SG13G2 (Open PDK Summary)",
        "foundry": "IHP (open PDK)",
        "process_family": "SiGe BiCMOS 130nm",
        "top_metal_thickness_um": 3.0,
        "top_metal_sigma_s_m": 3.7e7,
        "min_line_width_um": 1.0,
        "min_spacing_um": 1.0,
        "beol_stack": [
            {"layer": "TopMetal2", "thickness_um": 3.0, "material": "aluminum"},
            {"layer": "TopMetal1", "thickness_um": 2.0, "material": "aluminum"},
        ],
        "notes": "Publicly documented open-PDK BEOL nominal summary (Apache-2.0 compatible reference).",
        "source_ref": "open_pdk_summary:ihp_sg13g2",
        "license_or_origin": "open_pdk_public_summary",
        "is_synthetic": 0,
    },
    {
        "node_id": "pdk_sky130_open",
        "name": "Sky130 (Open PDK Summary)",
        "foundry": "SkyWater (open PDK)",
        "process_family": "CMOS 130nm",
        "top_metal_thickness_um": 1.26,
        "top_metal_sigma_s_m": 3.5e7,
        "min_line_width_um": 1.6,
        "min_spacing_um": 1.6,
        "beol_stack": [
            {"layer": "met5", "thickness_um": 1.26, "material": "aluminum"},
            {"layer": "met4", "thickness_um": 0.845, "material": "aluminum"},
        ],
        "notes": "Publicly documented open-PDK BEOL nominal summary.",
        "source_ref": "open_pdk_summary:sky130",
        "license_or_origin": "open_pdk_public_summary",
        "is_synthetic": 0,
    },
    {
        "node_id": "pdk_generic_cmos_28nm_demo",
        "name": "Generic 28nm RF CMOS (Synthetic Demo)",
        "foundry": "generic_reference",
        "process_family": "RF CMOS 28nm (synthetic)",
        "top_metal_thickness_um": 3.4,
        "top_metal_sigma_s_m": 5.8e7,
        "min_line_width_um": 0.5,
        "min_spacing_um": 0.5,
        "beol_stack": [
            {"layer": "RDL_CU", "thickness_um": 3.4, "material": "copper"},
            {"layer": "AP_CU", "thickness_um": 2.0, "material": "copper"},
        ],
        "notes": "Synthetic illustrative 28nm BEOL node; NOT derived from any foundry PDK.",
        "source_ref": "synthetic_demo:generic_cmos_28nm",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
    {
        "node_id": "pdk_cryo_supercond_al_nb_demo",
        "name": "Cryo Superconducting Al/Nb 10mK (Synthetic Demo)",
        "foundry": "cryo_reference",
        "process_family": "Superconducting Al/Nb 10mK (synthetic)",
        "top_metal_thickness_um": 0.15,
        "top_metal_sigma_s_m": 1.0e12,
        "min_line_width_um": 2.0,
        "min_spacing_um": 2.0,
        "beol_stack": [
            {"layer": "Al_JJ", "thickness_um": 0.08, "material": "aluminum", "tc_k": 1.19},
            {"layer": "Nb_CPW", "thickness_um": 0.15, "material": "niobium", "tc_k": 9.25},
            {"layer": "Si_HR_10mK", "thickness_um": 500.0, "material": "hr_silicon_10mk"},
        ],
        "notes": "Synthetic 10mK superconducting quantum chip reference node (temp_regime=10mK, material=Al/Nb).",
        "source_ref": "synthetic_demo:pdk_cryo_supercond_al_nb_10mk",
        "license_or_origin": "synthetic_demo",
        "is_synthetic": 1,
    },
)


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _wrap_result(table: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "table": table,
        "count": len(rows),
        "rows": rows,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def seed_public_engineering_assets(store: Store) -> dict[str, Any]:
    """Idempotently seed the 4 Schema v14 tables with public/synthetic reference records."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    counts: dict[str, int] = {}

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO substrates_dispersion (
            substrate_id, name, vendor, er_nominal, tan_delta_nominal, ref_freq_ghz,
            dispersion_model, roughness_rq_um, thickness_min_mm, thickness_max_mm,
            notes, source_ref, license_or_origin, is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["substrate_id"], r["name"], r["vendor"], r["er_nominal"], r["tan_delta_nominal"],
                r["ref_freq_ghz"], r["dispersion_model"], r["roughness_rq_um"],
                r["thickness_min_mm"], r["thickness_max_mm"], r["notes"],
                r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_SUBSTRATES
        ],
    )
    counts["substrates_dispersion"] = len(_PUBLIC_SUBSTRATES)

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO stackups (
            stackup_id, name, layer_count, total_thickness_mm, layers_json,
            freq_min_ghz, freq_max_ghz, notes, source_ref, license_or_origin,
            is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["stackup_id"], r["name"], int(r["layer_count"]), r["total_thickness_mm"],
                json.dumps(r["layers"], ensure_ascii=False), r["freq_min_ghz"], r["freq_max_ghz"],
                r["notes"], r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_STACKUPS
        ],
    )
    counts["stackups"] = len(_PUBLIC_STACKUPS)

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO vendor_components (
            component_id, part_number, vendor, category, package, nominal_value,
            nominal_unit, srf_ghz, parasitics_json, sparam_summary_json,
            notes, source_ref, license_or_origin, is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["component_id"], r["part_number"], r["vendor"], r["category"], r["package"],
                r["nominal_value"], r["nominal_unit"], r["srf_ghz"],
                json.dumps(r["parasitics"], ensure_ascii=False),
                json.dumps(r["sparam_summary"], ensure_ascii=False),
                r["notes"], r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_COMPONENTS
        ],
    )
    counts["vendor_components"] = len(_PUBLIC_COMPONENTS)

    store.conn.executemany(
        """
        INSERT OR REPLACE INTO pdk_tech_nodes (
            node_id, name, foundry, process_family, top_metal_thickness_um,
            top_metal_sigma_s_m, min_line_width_um, min_spacing_um, beol_stack_json,
            notes, source_ref, license_or_origin, is_synthetic, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                r["node_id"], r["name"], r["foundry"], r["process_family"],
                r["top_metal_thickness_um"], r["top_metal_sigma_s_m"],
                r["min_line_width_um"], r["min_spacing_um"],
                json.dumps(r["beol_stack"], ensure_ascii=False), r["notes"],
                r["source_ref"], r["license_or_origin"], int(r["is_synthetic"]), now,
            )
            for r in _PUBLIC_PDK_NODES
        ],
    )
    counts["pdk_tech_nodes"] = len(_PUBLIC_PDK_NODES)
    store.conn.commit()
    return {
        "schema": SCHEMA_VERSION,
        "seeded": counts,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def query_substrates(
    store: Store,
    *,
    name: str | None = None,
    dispersion_model: str | None = None,
    er_min: float | None = None,
    er_max: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "substrates_dispersion"):
        return _wrap_result("substrates_dispersion", [])
    clauses: list[str] = []
    params: list[Any] = []
    if name and name.strip():
        clauses.append("LOWER(name) LIKE ?")
        params.append(f"%{name.strip().lower()}%")
    if dispersion_model and dispersion_model.strip():
        clauses.append("LOWER(dispersion_model) = ?")
        params.append(dispersion_model.strip().lower())
    if er_min is not None:
        clauses.append("er_nominal >= ?")
        params.append(float(er_min))
    if er_max is not None:
        clauses.append("er_nominal <= ?")
        params.append(float(er_max))
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM substrates_dispersion {where_sql} ORDER BY er_nominal ASC, name ASC LIMIT ?",
        params,
    ).fetchall()
    rows = []
    for r in raw:
        item = dict(r) | {"is_synthetic": bool(r["is_synthetic"])}
        ext = _SUBSTRATE_MATERIAL_META.get(str(r["substrate_id"]))
        if ext is not None:
            for k, v in ext.items():
                if v is not None:
                    item.setdefault(k, v)
        rows.append(item)
    return _wrap_result("substrates_dispersion", rows)


def query_stackups(
    store: Store,
    *,
    layer_count: int | None = None,
    freq_ghz: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "stackups"):
        return _wrap_result("stackups", [])
    clauses: list[str] = []
    params: list[Any] = []
    if layer_count is not None:
        clauses.append("layer_count = ?")
        params.append(int(layer_count))
    if freq_ghz is not None:
        clauses.append("freq_min_ghz <= ? AND freq_max_ghz >= ?")
        params.extend([float(freq_ghz), float(freq_ghz)])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM stackups {where_sql} ORDER BY layer_count ASC, name ASC LIMIT ?",
        params,
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for r in raw:
        item = dict(r)
        try:
            item["layers"] = json.loads(item.pop("layers_json", "[]") or "[]")
        except (ValueError, TypeError):
            item["layers"] = []
        item["is_synthetic"] = bool(item.get("is_synthetic"))
        rows.append(item)
    return _wrap_result("stackups", rows)


def query_vendor_components(
    store: Store,
    *,
    category: str | None = None,
    vendor: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "vendor_components"):
        return _wrap_result("vendor_components", [])
    clauses: list[str] = []
    params: list[Any] = []
    if category and category.strip():
        clauses.append("LOWER(category) = ?")
        params.append(category.strip().lower())
    if vendor and vendor.strip():
        clauses.append("LOWER(vendor) LIKE ?")
        params.append(f"%{vendor.strip().lower()}%")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM vendor_components {where_sql} ORDER BY category ASC, part_number ASC LIMIT ?",
        params,
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for r in raw:
        item = dict(r)
        for jcol, out_key in (("parasitics_json", "parasitics"), ("sparam_summary_json", "sparam_summary")):
            try:
                item[out_key] = json.loads(item.pop(jcol, "{}") or "{}")
            except (ValueError, TypeError):
                item[out_key] = {}
        item["is_synthetic"] = bool(item.get("is_synthetic"))
        rows.append(item)
    return _wrap_result("vendor_components", rows)


def query_pdk_tech_nodes(
    store: Store,
    *,
    name: str | None = None,
    foundry: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not _table_exists(store, "pdk_tech_nodes"):
        return _wrap_result("pdk_tech_nodes", [])
    clauses: list[str] = []
    params: list[Any] = []
    if name and name.strip():
        clauses.append("LOWER(name) LIKE ?")
        params.append(f"%{name.strip().lower()}%")
    if foundry and foundry.strip():
        clauses.append("LOWER(foundry) LIKE ?")
        params.append(f"%{foundry.strip().lower()}%")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    raw = store.conn.execute(
        f"SELECT * FROM pdk_tech_nodes {where_sql} ORDER BY name ASC LIMIT ?",
        params,
    ).fetchall()
    rows: list[dict[str, Any]] = []
    for r in raw:
        item = dict(r)
        try:
            item["beol_stack"] = json.loads(item.pop("beol_stack_json", "[]") or "[]")
        except (ValueError, TypeError):
            item["beol_stack"] = []
        item["is_synthetic"] = bool(item.get("is_synthetic"))
        rows.append(item)
    return _wrap_result("pdk_tech_nodes", rows)


def engineering_assets_summary(store: Store) -> dict[str, Any]:
    tables = (
        "substrates_dispersion",
        "stackups",
        "vendor_components",
        "pdk_tech_nodes",
    )
    counts: dict[str, int] = {}
    for tbl in tables:
        if _table_exists(store, tbl):
            row = store.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
            counts[tbl] = int(row[0]) if row else 0
        else:
            counts[tbl] = 0
    return {
        "schema": SCHEMA_VERSION,
        "counts": counts,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _infer_family(vendor: str, name: str, source_ref: str) -> str:
    hay = f"{vendor} {name} {source_ref}".lower()
    if "rogers" in hay or "ro4350" in hay or "ro4003" in hay or "rt5880" in hay or "ro3003" in hay or "ro3010" in hay:
        return "rogers"
    if "isola" in hay or "astra" in hay or "fr408" in hay:
        return "isola"
    if "murata" in hay or "mlcc" in hay:
        return "murata"
    if "coilcraft" in hay:
        return "coilcraft"
    if "ihp" in hay or "sg13g2" in hay:
        return "ihp"
    if "sky130" in hay or "skywater" in hay:
        return "sky130"
    if any(tok in hay for tok in ("cryo", "10mk", "4k", "supercond", "twpa", "hemt", "sapphire")):
        return "cryo"
    return "generic"


def _infer_temp_regime(row: dict[str, Any]) -> str:
    paras = row.get("parasitics") if isinstance(row.get("parasitics"), dict) else {}
    raw = str(paras.get("temp_regime") or "").strip().lower()
    if raw:
        return raw
    txt = f"{row.get('name', '')} {row.get('notes', '')} {row.get('source_ref', '')}".lower()
    if "10mk" in txt or "10 mk" in txt:
        return "10mk"
    if "4k" in txt or "4 k" in txt:
        return "4k"
    return "room"


def query_cryo_priors(
    store: Store,
    *,
    temp_regime: str | None = None,
    material: str | None = None,
    category: str | None = None,
    freq_ghz: float | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Cross-table query for cryogenic and superconducting substrate/component/PDK priors."""
    eff_limit = max(1, min(int(limit), 500))
    tr_filter = temp_regime.strip().lower() if temp_regime and temp_regime.strip() else None
    mat_filter = material.strip().lower() if material and material.strip() else None
    cat_filter = category.strip().lower() if category and category.strip() else None

    def _is_cryo_row(row: dict[str, Any]) -> bool:
        hay = (
            f"{row.get('vendor', '')} {row.get('foundry', '')} {row.get('name', '')} "
            f"{row.get('notes', '')} {row.get('source_ref', '')}"
        ).lower()
        return any(tok in hay for tok in ("cryo", "10mk", "10 mk", "4k", "supercond", "twpa", "hemt"))

    def _matches_filters(row: dict[str, Any], *, is_component: bool = False) -> bool:
        if tr_filter is not None and _infer_temp_regime(row) != tr_filter:
            return False
        if mat_filter is not None:
            paras = row.get("parasitics") if isinstance(row.get("parasitics"), dict) else {}
            m_hay = (
                f"{paras.get('material', '')} {row.get('name', '')} "
                f"{row.get('notes', '')} {row.get('process_family', '')}"
            ).lower()
            if mat_filter not in m_hay:
                return False
        if cat_filter is not None:
            if not is_component:
                return False
            if str(row.get("category") or "").strip().lower() != cat_filter:
                return False
        if freq_ghz is not None:
            f = float(freq_ghz)
            sp = row.get("sparam_summary") if isinstance(row.get("sparam_summary"), dict) else {}
            band = sp.get("band_ghz")
            if isinstance(band, (list, tuple)) and len(band) >= 2:
                if not (float(band[0]) <= f <= float(band[1])):
                    return False
            elif row.get("ref_freq_ghz") is not None:
                rf = float(row["ref_freq_ghz"])
                if abs(rf - f) > max(2.0, 0.5 * rf):
                    return False
        return True

    subs = [
        r
        for r in query_substrates(store, limit=500)["rows"]
        if _is_cryo_row(r) and _matches_filters(r)
    ][:eff_limit]
    comps = [
        r
        for r in query_vendor_components(store, limit=500)["rows"]
        if _is_cryo_row(r) and _matches_filters(r, is_component=True)
    ][:eff_limit]
    pdks = [
        r
        for r in query_pdk_tech_nodes(store, limit=500)["rows"]
        if _is_cryo_row(r) and _matches_filters(r)
    ][:eff_limit]

    total = len(subs) + len(comps) + len(pdks)
    return {
        "schema": SCHEMA_VERSION,
        "substrates": subs,
        "components": comps,
        "pdk_nodes": pdks,
        "counts": {
            "substrates_dispersion": len(subs),
            "vendor_components": len(comps),
            "pdk_tech_nodes": len(pdks),
        },
        "total_count": total,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def query_process_template_catalog(
    store: Store,
    *,
    vendor: str | None = None,
    family: str | None = None,
) -> dict[str, Any]:
    """Aggregate desensitized process templates across Rogers/Isola/Murata/Coilcraft/IHP/Sky130/Cryo."""
    vend_filter = vendor.strip().lower() if vendor and vendor.strip() else None
    fam_filter = family.strip().lower() if family and family.strip() else None

    families: dict[str, list[dict[str, Any]]] = {}

    def _add(tbl: str, row: dict[str, Any]) -> None:
        v_str = str(row.get("vendor") or row.get("foundry") or "")
        n_str = str(row.get("name") or row.get("part_number") or "")
        src_str = str(row.get("source_ref") or "")
        fam = _infer_family(v_str, n_str, src_str)
        if vend_filter is not None and vend_filter not in v_str.lower():
            return
        if fam_filter is not None and fam != fam_filter:
            return
        families.setdefault(fam, []).append({"table": tbl, **row})

    for r in query_substrates(store, limit=500)["rows"]:
        _add("substrates_dispersion", r)
    for r in query_stackups(store, limit=500)["rows"]:
        _add("stackups", r)
    for r in query_vendor_components(store, limit=500)["rows"]:
        _add("vendor_components", r)
    for r in query_pdk_tech_nodes(store, limit=500)["rows"]:
        _add("pdk_tech_nodes", r)

    fam_sorted = {k: families[k] for k in sorted(families)}
    counts = {k: len(v) for k, v in fam_sorted.items()}
    return {
        "schema": SCHEMA_VERSION,
        "families": fam_sorted,
        "family_counts": counts,
        "total_count": sum(counts.values()),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


__all__ = [
    "SCHEMA_VERSION",
    "engineering_assets_summary",
    "query_cryo_priors",
    "query_pdk_tech_nodes",
    "query_process_template_catalog",
    "query_stackups",
    "query_substrates",
    "query_vendor_components",
    "seed_public_engineering_assets",
]
