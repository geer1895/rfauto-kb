"""Read-only synthetic demo dataset served automatically when a library is empty.

Every payload produced here carries ``demo_fallback=True`` and
``not_a_solver_result=True`` so the workbench and any API caller can clearly
distinguish synthetic preview data from recorded solver outputs.
"""

from __future__ import annotations

import math
from typing import Any

DEMO_TEMPLATE = "wilkinson_power_divider"
DEMO_NOTE = "synthetic read-only demo fallback active because library contains 0 assets"

_DEMO_CURVE_ID = "demo-curve-wpd-24"
_DEMO_CURVE_ID_B = "demo-curve-wpd-24-meas"
_DEMO_ANTENNA_ID = "demo-ant-patch-24"


def _synth_antenna_cut(hpbw_deg: float, peak_dbi: float, ftb_db: float, sll_db: float) -> list[list[float]]:
    """Generate a synthetic polar radiation cut over [-180..180] deg (5 deg step)."""
    half_bw = max(5.0, hpbw_deg / 2.0)
    # Gaussian main-lobe coefficient so gain drops exactly 3 dB at +/- half_bw
    k = 3.0 / (half_bw * half_bw)
    floor_gain = peak_dbi - ftb_db
    sll_peak = peak_dbi + sll_db  # sll_db is negative (e.g. -14.2)
    cut: list[list[float]] = []
    for ang in range(-180, 181, 5):
        a = abs(float(ang))
        if a <= 90.0:
            main = peak_dbi - k * (a * a)
            gain = max(floor_gain - 4.0, main)
            # Subtle realistic sidelobe bump around +/- 110 deg? Keep front lobe smooth
        else:
            # Transition smoothly from back floor with a gentle sidelobe around 115 deg
            bump = (sll_peak - floor_gain) * math.exp(-(((a - 115.0) / 18.0) ** 2))
            back = floor_gain + max(0.0, bump)
            # Blend from 90 deg edge
            t_edge = min(1.0, (a - 90.0) / 20.0)
            edge_val = max(floor_gain - 4.0, peak_dbi - k * 8100.0)
            gain = (1.0 - t_edge) * edge_val + t_edge * back
        gain = max(peak_dbi - 35.0, min(peak_dbi, gain))
        cut.append([float(ang), round(gain, 3)])
    return cut


_DEMO_E_CUT = _synth_antenna_cut(72.0, 6.8, 18.5, -14.2)
_DEMO_H_CUT = _synth_antenna_cut(84.0, 6.8, 18.5, -14.2)

_DEMO_ASSETS: list[dict[str, Any]] = [
    {
        "asset_id": "demo-run-wpd-01",
        "kind": "design_run",
        "title": "wilkinson_power_divider openems (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "run:demo_wpd_01",
        "text": (
            "Synthetic demo run for a 2.4 GHz Wilkinson power divider on RO4350B "
            "(arm_len_mm=19.8, w_arm_mm=1.18, r_iso_ohm=100, s11_max_db=-24.6, s21_min_db=-3.12)."
        ),
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_01/meta.json", "path": "wilkinson/demo_wpd_01/meta.json"}],
        "fields": {
            "run_id": "demo_wpd_01",
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": "openems",
            "channel": "openems",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "cost": 0.14,
            "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0, "gap_mm": 0.42},
            "outcome": {"s11_db": -24.6, "il_db": -3.12, "isolation_db": -26.4},
            "bounds": {
                "arm_len_mm": {"low": 18.2, "high": 21.6},
                "w_arm_mm": {"low": 0.95, "high": 1.45},
                "r_iso_ohm": {"low": 94.0, "high": 108.0},
                "gap_mm": {"low": 0.30, "high": 0.65},
            },
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-pt-wpd-02",
        "kind": "eval_point",
        "title": "wilkinson_power_divider trial 2 (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "trial:2",
        "text": "Demo trial 2 cost=0.22 s11_db=-19.8 il_db=-3.25 isolation_db=-22.1 on RO4350B.",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_01/trials.csv", "path": "wilkinson/demo_wpd_01/trials.csv"}],
        "fields": {
            "run_id": "demo_wpd_01",
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": "openems",
            "channel": "openems",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "trial_number": 2,
            "cost": 0.22,
            "params": {"arm_len_mm": 20.4, "w_arm_mm": 1.08, "r_iso_ohm": 102.0, "gap_mm": 0.45},
            "metrics": {"s11_db": -19.8, "il_db": -3.25, "isolation_db": -22.1},
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-pt-wpd-03",
        "kind": "eval_point",
        "title": "wilkinson_power_divider trial 3 (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "trial:3",
        "text": "Demo trial 3 cost=0.31 s11_db=-28.1 il_db=-3.38 isolation_db=-24.0 on RO4350B.",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_02/trials.csv", "path": "wilkinson/demo_wpd_02/trials.csv"}],
        "fields": {
            "run_id": "demo_wpd_02",
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": "hfss",
            "channel": "hfss",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "trial_number": 3,
            "cost": 0.31,
            "params": {"arm_len_mm": 19.55, "w_arm_mm": 1.24, "r_iso_ohm": 99.0, "gap_mm": 0.38},
            "metrics": {"s11_db": -28.1, "il_db": -3.38, "isolation_db": -24.0},
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-pt-wpd-04",
        "kind": "eval_point",
        "title": "wilkinson_power_divider anti-pattern (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "trial:9",
        "text": "Failed demo trial: arm_len_mm=23.2 shifted resonance below 2.1 GHz, S11 degraded to -7.8 dB.",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_01/trials.csv", "path": "wilkinson/demo_wpd_01/trials.csv"}],
        "fields": {
            "run_id": "demo_wpd_01",
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": "openems",
            "channel": "openems",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "trial_number": 9,
            "cost": 1.48,
            "params": {"arm_len_mm": 23.2, "w_arm_mm": 0.78, "r_iso_ohm": 124.0, "gap_mm": 0.68},
            "metrics": {"s11_db": -7.8, "il_db": -4.15, "isolation_db": -12.4},
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-pt-wpd-05",
        "kind": "eval_point",
        "title": "wilkinson_power_divider trial 5 (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "trial:5",
        "text": "Demo trial 5 cost=0.18 s11_db=-21.2 il_db=-3.05 isolation_db=-27.8 on RO4350B.",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_02/trials.csv", "path": "wilkinson/demo_wpd_02/trials.csv"}],
        "fields": {
            "run_id": "demo_wpd_02",
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": "openems",
            "channel": "openems",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "trial_number": 5,
            "cost": 0.18,
            "params": {"arm_len_mm": 19.95, "w_arm_mm": 1.14, "r_iso_ohm": 100.0, "gap_mm": 0.41},
            "metrics": {"s11_db": -21.2, "il_db": -3.05, "isolation_db": -27.8},
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-pt-wpd-06",
        "kind": "eval_point",
        "title": "wilkinson_power_divider trial 6 (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "trial:6",
        "text": "Demo trial 6 cost=0.39 s11_db=-22.0 il_db=-3.44 isolation_db=-20.5 on RO4350B.",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_01/trials.csv", "path": "wilkinson/demo_wpd_01/trials.csv"}],
        "fields": {
            "run_id": "demo_wpd_01",
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": "openems",
            "channel": "openems",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "trial_number": 6,
            "cost": 0.39,
            "params": {"arm_len_mm": 20.1, "w_arm_mm": 1.11, "r_iso_ohm": 101.0, "gap_mm": 0.44},
            "metrics": {"s11_db": -22.0, "il_db": -3.44, "isolation_db": -20.5},
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-rule-r001",
        "kind": "rule",
        "title": "rule DEMO-R001 · Quarter-wave arm resonance shift",
        "level": 2,
        "method": "demo_fallback",
        "locator": "rules.DEMO-R001",
        "text": "DEMO-R001\ndiagnosis\nS11 resonance shifted high\nIncrease arm_len_mm toward lambda_g/4 (~19.8 mm at 2.4 GHz on RO4350B)\nwilkinson_power_divider",
        "files": [{"root": "demo", "rel_path": "knowledge/rules_demo.yaml", "path": "knowledge/rules_demo.yaml"}],
        "fields": {
            "id": "DEMO-R001",
            "category": "diagnosis",
            "description": "S11 resonance shifted high",
            "formula": "Increase arm_len_mm toward lambda_g/4 (~19.8 mm at 2.4 GHz on RO4350B)",
            "applicable_models": [DEMO_TEMPLATE],
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-rule-r002",
        "kind": "rule",
        "title": "rule DEMO-R002 · Isolation resistor tuning",
        "level": 2,
        "method": "demo_fallback",
        "locator": "rules.DEMO-R002",
        "text": "DEMO-R002\ntuning\nPort-to-port isolation below target\nKeep r_iso_ohm near 2*Z0 = 100 ohm and minimize gap_mm parasitic inductance\nwilkinson_power_divider",
        "files": [{"root": "demo", "rel_path": "knowledge/rules_demo.yaml", "path": "knowledge/rules_demo.yaml"}],
        "fields": {
            "id": "DEMO-R002",
            "category": "tuning",
            "description": "Port-to-port isolation below target",
            "formula": "Keep r_iso_ohm near 2*Z0 = 100 ohm and minimize gap_mm parasitic inductance",
            "applicable_models": [DEMO_TEMPLATE],
            "demo_fallback": True,
        },
    },
    {
        "asset_id": "demo-sens-wpd",
        "kind": "sensitivity_ranking",
        "title": "wilkinson_power_divider sensitivity (demo)",
        "level": 2,
        "method": "demo_fallback",
        "locator": "sensitivity:1",
        "text": "Derived demo elasticity ranking: arm_len_mm (0.92), w_arm_mm (0.61), r_iso_ohm (0.48), gap_mm (0.11).",
        "files": [{"root": "demo", "rel_path": "knowledge/sensitivity_demo.json", "path": "knowledge/sensitivity_demo.json"}],
        "fields": {
            "template": DEMO_TEMPLATE,
            "template_family": DEMO_TEMPLATE,
            "method": "elasticity_demo",
            "target_quantity": "s11_max_db",
            "ranking": [
                {"param": "arm_len_mm", "score": 0.92, "elasticity": 0.92},
                {"param": "w_arm_mm", "score": -0.61, "elasticity": -0.61},
                {"param": "r_iso_ohm", "score": 0.48, "elasticity": 0.48},
                {"param": "gap_mm", "score": 0.11, "elasticity": 0.11},
            ],
            "demo_fallback": True,
        },
    },
    {
        "asset_id": _DEMO_CURVE_ID,
        "kind": "s_param",
        "title": "wilkinson_24ghz_demo.s2p",
        "level": 2,
        "method": "demo_fallback",
        "locator": "root",
        "text": "Synthetic 2.4 GHz Wilkinson power divider S-parameter sweep (RI, 1.5–3.3 GHz, 73 points).",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_01/wilkinson_24ghz_demo.s2p", "path": "wilkinson/demo_wpd_01/wilkinson_24ghz_demo.s2p"}],
        "fields": {
            "file": "wilkinson_24ghz_demo.s2p",
            "format": "RI",
            "n_ports": 2,
            "n_points": 73,
            "band_ghz": [2.3, 2.5],
            "template_family": DEMO_TEMPLATE,
            "demo_fallback": True,
        },
    },
    {
        "asset_id": _DEMO_CURVE_ID_B,
        "kind": "s_param",
        "title": "wilkinson_24ghz_meas_demo.s2p",
        "level": 2,
        "method": "demo_fallback",
        "locator": "root",
        "text": "Synthetic measured 2.46 GHz shifted Wilkinson S-parameter sweep (RI, 1.5–3.3 GHz, 73 points) for Sim-vs-Meas comparison.",
        "files": [{"root": "demo", "rel_path": "wilkinson/demo_wpd_02/wilkinson_24ghz_meas_demo.s2p", "path": "wilkinson/demo_wpd_02/wilkinson_24ghz_meas_demo.s2p"}],
        "fields": {
            "file": "wilkinson_24ghz_meas_demo.s2p",
            "format": "RI",
            "n_ports": 2,
            "n_points": 73,
            "band_ghz": [2.3, 2.5],
            "template_family": DEMO_TEMPLATE,
            "demo_fallback": True,
        },
    },
    {
        "asset_id": _DEMO_ANTENNA_ID,
        "kind": "antenna_pattern",
        "title": "patch_24ghz_demo.ffd",
        "level": 1,
        "method": "demo_fallback",
        "locator": "root",
        "text": "Synthetic 2.4 GHz microstrip patch antenna far-field pattern (peak gain 6.8 dBi, HPBW-E 72 deg, HPBW-H 84 deg, F/B 18.5 dB, SLL -14.2 dB, XPD 22.0 dB).",
        "files": [{"root": "demo", "rel_path": "antenna/patch_24ghz_demo.ffd", "path": "antenna/patch_24ghz_demo.ffd"}],
        "fields": {
            "format": "HFSS far-field (.ffd) (demo)",
            "frequency_hz": 2.4e9,
            "n_points": len(_DEMO_E_CUT) + len(_DEMO_H_CUT),
            "gain_unit": "dBi",
            "is_absolute_gain": True,
            "peak_gain_dbi": 6.8,
            "main_lobe_theta_deg": 0.0,
            "main_lobe_phi_deg": 0.0,
            "hpbw_e_deg": 72.0,
            "hpbw_h_deg": 84.0,
            "front_to_back_db": 18.5,
            "sll_db": -14.2,
            "xpd_db": 22.0,
            "e_plane_cut": _DEMO_E_CUT,
            "h_plane_cut": _DEMO_H_CUT,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": "demo_synthetic_patch_pattern",
            "demo_fallback": True,
        },
    },
]

_DEMO_ASSET_MAP = {item["asset_id"]: item for item in _DEMO_ASSETS}


def demo_status(base_status: dict[str, Any]) -> dict[str, Any]:
    out = dict(base_status)
    out.update({
        "demo_fallback": True,
        "not_a_solver_result": True,
        "demo_note": DEMO_NOTE,
        "templates": [DEMO_TEMPLATE],
    })
    return out


def demo_get_asset(asset_id: str) -> dict[str, Any] | None:
    return _DEMO_ASSET_MAP.get(asset_id)


def _summarize(asset: dict[str, Any]) -> dict[str, Any]:
    return {
        "asset_id": asset["asset_id"],
        "kind": asset["kind"],
        "title": asset["title"],
        "level": asset["level"],
        "method": asset["method"],
        "locator": asset["locator"],
        "snippet": asset["text"],
        "score": 1.0,
        "coverage": 1.0,
        "retrieval_mode": "demo_fallback",
        "files": [{"root": f["root"], "path": f["rel_path"]} for f in asset["files"]],
        "fields": asset["fields"],
    }


def demo_search(
    *,
    q: str | None = None,
    kinds: list[str] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    items = _DEMO_ASSETS
    if kinds:
        kind_set = set(kinds)
        items = [a for a in items if a["kind"] in kind_set]
    if q:
        ql = q.lower()
        terms = [t for t in ql.split() if t]
        scored = []
        for a in items:
            hay = f"{a['title']} {a['text']} {a['kind']} {a['asset_id']}".lower()
            hits = sum(1 for t in terms if t in hay)
            if hits or ql in hay:
                scored.append((hits, a))
        scored.sort(key=lambda pair: -pair[0])
        items = [a for _, a in scored]
    total = len(items)
    sliced = items[offset : offset + limit]
    return {
        "total": total,
        "offset": offset,
        "hits": [_summarize(a) for a in sliced],
        "linked": [],
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_context(q: str) -> dict[str, Any]:
    res = demo_search(q=q, limit=6)
    items = [
        {
            "kind": h["kind"],
            "title": h["title"],
            "score": h["score"],
            "text": h["snippet"],
            "source": {
                "root": h["files"][0]["root"],
                "path": h["files"][0]["path"],
                "locator": h["locator"],
                "asset_id": h["asset_id"],
            },
        }
        for h in res["hits"]
    ]
    return {
        "query": q,
        "facets": {"summary": f"demo_fallback ({DEMO_TEMPLATE})", "template_family": DEMO_TEMPLATE},
        "items": items,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_prior(template: str, *, method: str = "iqr") -> dict[str, Any]:
    return {
        "template_family": template or DEMO_TEMPLATE,
        "recommended_bounds": {
            "arm_len_mm": {"low": 19.2, "high": 20.8},
            "w_arm_mm": {"low": 1.05, "high": 1.30},
            "r_iso_ohm": {"low": 97.0, "high": 104.0},
            "gap_mm": {"low": 0.36, "high": 0.50},
        },
        "bounds_meta": {"method": method, "n_samples": 3, "demo_fallback": True},
        "points": [
            {
                "asset_id": "demo-run-wpd-01",
                "run_id": "demo_wpd_01",
                "trial_number": 1,
                "fidelity_tier": "openems",
                "cost": 0.14,
                "band_ghz": [2.3, 2.5],
                "substrate": "ro4350b",
                "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0, "gap_mm": 0.42},
            },
            {
                "asset_id": "demo-pt-wpd-02",
                "run_id": "demo_wpd_01",
                "trial_number": 2,
                "fidelity_tier": "openems",
                "cost": 0.22,
                "band_ghz": [2.3, 2.5],
                "substrate": "ro4350b",
                "params": {"arm_len_mm": 20.4, "w_arm_mm": 1.08, "r_iso_ohm": 102.0, "gap_mm": 0.45},
            },
        ],
        "notes": [DEMO_NOTE],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_prior_spec(template: str, *, method: str = "iqr") -> dict[str, Any]:
    pr = demo_prior(template, method=method)
    return {
        "schema": "dkb.prior_spec.v1",
        "template": pr["template_family"],
        "recommended_bounds": pr["recommended_bounds"],
        "seeds": [pt["params"] for pt in pr["points"]],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_diagnose(q: str, template: str | None = None) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    return {
        "query": q,
        "facets": {"template_family": tpl, "f0_ghz": 2.4},
        "rules": [
            {
                "asset_id": "demo-rule-r001",
                "id": "DEMO-R001",
                "category": "diagnosis",
                "description": "S11 resonance shifted high",
                "formula": "Increase arm_len_mm toward lambda_g/4 (~19.8 mm at 2.4 GHz on RO4350B)",
            },
            {
                "asset_id": "demo-rule-r002",
                "id": "DEMO-R002",
                "category": "tuning",
                "description": "Port-to-port isolation below target",
                "formula": "Keep r_iso_ohm near 2*Z0 = 100 ohm and minimize gap_mm parasitic inductance",
            },
        ],
        "sensitivities": [
            {
                "template": tpl,
                "asset_id": "demo-sens-wpd",
                "ranking": [
                    {"param": "arm_len_mm", "score": 0.92},
                    {"param": "w_arm_mm", "score": -0.61},
                    {"param": "r_iso_ohm", "score": 0.48},
                    {"param": "gap_mm", "score": 0.11},
                ],
            }
        ],
        "recommended_bounds": demo_prior(tpl)["recommended_bounds"],
        "bounds_meta": {"method": "iqr", "demo_fallback": True},
        "citations": [
            {
                "claim": "DEMO-R001",
                "asset_id": "demo-rule-r001",
                "quote": "Increase arm_len_mm toward lambda_g/4 (~19.8 mm at 2.4 GHz on RO4350B)",
            }
        ],
        "notes": [DEMO_NOTE],
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_find() -> dict[str, Any]:
    hits = [
        {
            "asset_id": a["asset_id"],
            "kind": a["kind"],
            "title": a["title"],
            "template_family": DEMO_TEMPLATE,
            "fidelity_tier": a["fields"]["fidelity_tier"],
            "metrics": a["fields"].get("metrics") or a["fields"].get("outcome"),
            "params": a["fields"]["params"],
            "spec_check": {"s11_margin_db": round(-15.0 - (a["fields"].get("metrics") or a["fields"].get("outcome"))["s11_db"], 2)},
            "files": [{"root": f["root"], "path": f["rel_path"]} for f in a["files"]],
        }
        for a in _DEMO_ASSETS
        if a["asset_id"] in ("demo-run-wpd-01", "demo-pt-wpd-02", "demo-pt-wpd-03")
    ]
    return {
        "scanned": 4,
        "total_matches": len(hits),
        "hits": hits,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_compare(ids: list[str]) -> dict[str, Any]:
    return {
        "n_assets": len(ids),
        "shared_template_family": DEMO_TEMPLATE,
        "varying_params": {
            "arm_len_mm": {"values": [19.8, 20.4], "delta": 0.6},
            "w_arm_mm": {"values": [1.18, 1.08], "delta": -0.1},
        },
        "empirical_deltas": [
            {"param": "arm_len_mm", "metric": "s11_db", "pearson_r": 0.84},
            {"param": "w_arm_mm", "metric": "il_db", "slope": 0.32},
        ],
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_worked_case(template: str | None = None) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    return {
        "schema": "dkb.worked_case.v1",
        "spec": {
            "template": tpl,
            "band": "2.3-2.5 GHz",
            "substrate": "ro4350b",
            "real_solver_only": False,
            "best_observed_s11_max_db": -28.1,
            "best_observed_s21_min_db": -3.12,
            "n_best_examples": 3,
            "n_anti_patterns": 1,
        },
        "best_examples": [
            {
                "asset_id": "demo-run-wpd-01",
                "kind": "design_run",
                "run_id": "demo_wpd_01",
                "band": "2.3-2.5",
                "substrate": "ro4350b",
                "fidelity_tier": "openems",
                "real_solver": True,
                "verdict": "pass",
                "promoted": True,
                "cost": 0.14,
                "s11_max_db": -24.6,
                "s21_min_db": -3.12,
                "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0, "gap_mm": 0.42},
            },
            {
                "asset_id": "demo-pt-wpd-02",
                "kind": "eval_point",
                "run_id": "demo_wpd_01",
                "band": "2.3-2.5",
                "substrate": "ro4350b",
                "fidelity_tier": "openems",
                "real_solver": True,
                "verdict": "pass",
                "promoted": False,
                "cost": 0.22,
                "s11_max_db": -19.8,
                "s21_min_db": -3.25,
                "params": {"arm_len_mm": 20.4, "w_arm_mm": 1.08, "r_iso_ohm": 102.0, "gap_mm": 0.45},
            },
            {
                "asset_id": "demo-pt-wpd-03",
                "kind": "eval_point",
                "run_id": "demo_wpd_02",
                "band": "2.3-2.5",
                "substrate": "ro4350b",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "verdict": "pass",
                "promoted": False,
                "cost": 0.31,
                "s11_max_db": -28.1,
                "s21_min_db": -3.38,
                "params": {"arm_len_mm": 19.55, "w_arm_mm": 1.24, "r_iso_ohm": 99.0, "gap_mm": 0.38},
            },
        ],
        "anti_patterns": [
            {
                "asset_id": "demo-pt-wpd-04",
                "kind": "eval_point",
                "run_id": "demo_wpd_01",
                "band": "2.3-2.5",
                "substrate": "ro4350b",
                "verdict": "fail",
                "cost": 1.48,
                "s11_max_db": -7.8,
                "s21_min_db": -4.15,
                "params": {"arm_len_mm": 23.2, "w_arm_mm": 0.78, "r_iso_ohm": 124.0, "gap_mm": 0.68},
            }
        ],
        "rules": [
            {
                "asset_id": "demo-rule-r001",
                "rule_id": "DEMO-R001",
                "category": "diagnosis",
                "title": "rule DEMO-R001 · Quarter-wave arm resonance shift",
                "formula": "Increase arm_len_mm toward lambda_g/4 (~19.8 mm at 2.4 GHz on RO4350B)",
                "description": "S11 resonance shifted high",
            },
            {
                "asset_id": "demo-rule-r002",
                "rule_id": "DEMO-R002",
                "category": "tuning",
                "title": "rule DEMO-R002 · Isolation resistor tuning",
                "formula": "Keep r_iso_ohm near 2*Z0 = 100 ohm and minimize gap_mm parasitic inductance",
                "description": "Port-to-port isolation below target",
            },
        ],
        "sensitivities": [
            {"param": "arm_len_mm", "score": 0.92, "abs_score": 0.92, "method": "elasticity_demo", "target": "s11_max_db", "asset_id": "demo-sens-wpd", "title": "wilkinson_power_divider sensitivity (demo)"},
            {"param": "w_arm_mm", "score": -0.61, "abs_score": 0.61, "method": "elasticity_demo", "target": "s11_max_db", "asset_id": "demo-sens-wpd", "title": "wilkinson_power_divider sensitivity (demo)"},
            {"param": "r_iso_ohm", "score": 0.48, "abs_score": 0.48, "method": "elasticity_demo", "target": "s11_max_db", "asset_id": "demo-sens-wpd", "title": "wilkinson_power_divider sensitivity (demo)"},
            {"param": "gap_mm", "score": 0.11, "abs_score": 0.11, "method": "elasticity_demo", "target": "s11_max_db", "asset_id": "demo-sens-wpd", "title": "wilkinson_power_divider sensitivity (demo)"},
        ],
        "tuning_trajectories": [
            {
                "run_id": "demo_wpd_01",
                "n_points_sampled": 12,
                "start_asset_id": "demo-pt-wpd-02",
                "best_asset_id": "demo-run-wpd-01",
                "cost_from": 0.49,
                "cost_to": 0.14,
                "cost_improvement": 0.35,
                "s11_max_db_to": -24.6,
                "s21_min_db_to": -3.12,
                "param_deltas": {
                    "arm_len_mm": {"from": 20.9, "to": 19.8, "delta": -1.1},
                    "w_arm_mm": {"from": 1.02, "to": 1.18, "delta": 0.16},
                },
                "derived": True,
                "derived_method": "demo_trajectory",
            }
        ],
        "notes": [
            {
                "note_id": "demo-note-1",
                "scope_band": "2.3-2.5",
                "claim": "Synthetic demo note: keep arm_len_mm close to 19.8 mm before sweeping resistor parasitics.",
                "evidence_count": 2,
                "evidence_missing": [],
            }
        ],
        "citations": [
            {
                "asset_id": "demo-run-wpd-01",
                "role": "best_example",
                "kind": "design_run",
                "label": "demo_wpd_01",
                "quote": "arm_len_mm=19.8, w_arm_mm=1.18, r_iso_ohm=100, s11_max_db=-24.6",
            },
            {
                "asset_id": "demo-rule-r001",
                "role": "rule",
                "kind": "rule",
                "label": "DEMO-R001",
                "quote": "Increase arm_len_mm toward lambda_g/4 (~19.8 mm at 2.4 GHz on RO4350B)",
            },
            {
                "asset_id": "demo-sens-wpd",
                "role": "sensitivity",
                "kind": "sensitivity_ranking",
                "label": "arm_len_mm",
                "quote": "arm_len_mm (0.92), w_arm_mm (0.61)",
            },
        ],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_acceleration_plan(template: str | None = None) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    return {
        "schema": "dkb.acceleration_plan.v1",
        "template": tpl,
        "band": "2.3-2.5 GHz",
        "substrate": "ro4350b",
        "real_solver_only": False,
        "n_total_facets": 24,
        "n_good_facets": 14,
        "n_bad_facets": 4,
        "good_basis": "explicitly_feasible",
        "parameter_ranges": {
            "arm_len_mm": {"count": 14, "min": 19.2, "p10": 19.4, "median": 19.8, "p90": 20.5, "max": 20.8, "span": 1.6},
            "w_arm_mm": {"count": 14, "min": 1.02, "p10": 1.06, "median": 1.18, "p90": 1.26, "max": 1.31, "span": 0.29},
            "r_iso_ohm": {"count": 14, "min": 96.0, "p10": 98.0, "median": 100.0, "p90": 103.0, "max": 106.0, "span": 10.0},
            "gap_mm": {"count": 14, "min": 0.35, "p10": 0.38, "median": 0.42, "p90": 0.48, "max": 0.52, "span": 0.17},
        },
        "basins": [
            {
                "basin_id": "B1",
                "n_members": 9,
                "representative_asset_id": "demo-run-wpd-01",
                "best_cost": 0.14,
                "seed_params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0, "gap_mm": 0.42},
                "member_asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-02"],
            },
            {
                "basin_id": "B2",
                "n_members": 5,
                "representative_asset_id": "demo-pt-wpd-03",
                "best_cost": 0.31,
                "seed_params": {"arm_len_mm": 19.55, "w_arm_mm": 1.24, "r_iso_ohm": 99.0, "gap_mm": 0.38},
                "member_asset_ids": ["demo-pt-wpd-03"],
            },
        ],
        "dimension_hints": [
            {"param": "arm_len_mm", "role": "active_tune", "relative_importance": 1.0, "elasticity": 0.92, "target": "s11_max_db", "source_asset_id": "demo-sens-wpd"},
            {"param": "w_arm_mm", "role": "active_tune", "relative_importance": 0.663, "elasticity": -0.61, "target": "s11_max_db", "source_asset_id": "demo-sens-wpd"},
            {"param": "r_iso_ohm", "role": "active_tune", "relative_importance": 0.5217, "elasticity": 0.48, "target": "s11_max_db", "source_asset_id": "demo-sens-wpd"},
            {"param": "gap_mm", "role": "freeze_candidate", "relative_importance": 0.1196, "elasticity": 0.11, "target": "s11_max_db", "source_asset_id": "demo-sens-wpd"},
        ],
        "caution_zones": [
            {
                "zone_id": "C1",
                "n_failures": 4,
                "bounds": {
                    "arm_len_mm": {"min": 22.6, "median": 23.2, "max": 24.0},
                    "w_arm_mm": {"min": 0.72, "median": 0.78, "max": 0.85},
                },
                "sample_asset_ids": ["demo-pt-wpd-04"],
                "note": "synthetic empirical failure region (demo only)",
            }
        ],
        "multifidelity_map": {
            "n_tiers": 2,
            "tiers": {
                "openems": {"count": 18, "median_s11_max_db": -22.4, "median_s21_min_db": -3.19, "median_cost": 0.21},
                "hfss": {"count": 6, "median_s11_max_db": -26.8, "median_s21_min_db": -3.31, "median_cost": 0.29},
            },
        },
        "correlated_basins": [
            {
                "basin_id": "B1",
                "n_members": 9,
                "dims": ["arm_len_mm", "w_arm_mm", "r_iso_ohm"],
                "explained_variance_ratio": [0.71, 0.21, 0.08],
                "volume_ratio_vs_box": 0.34,
                "spearman_pairs": [
                    {"param_a": "arm_len_mm", "param_b": "w_arm_mm", "spearman_rho": -0.84},
                    {"param_a": "r_iso_ohm", "param_b": "gap_mm", "spearman_rho": 0.62},
                ],
                "member_asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-02"],
            },
            {
                "basin_id": "B2",
                "n_members": 5,
                "dims": ["arm_len_mm", "w_arm_mm"],
                "explained_variance_ratio": [0.79, 0.21],
                "volume_ratio_vs_box": 0.42,
                "spearman_pairs": [
                    {"param_a": "arm_len_mm", "param_b": "w_arm_mm", "spearman_rho": -0.71},
                ],
                "member_asset_ids": ["demo-pt-wpd-03"],
            },
        ],
        "confidence": {
            "method": "leave_one_run_out",
            "n_runs": 2,
            "loso_target_retention_rate": 0.75,
            "mean_volume_ratio": 0.38,
            "prior_confidence": 0.69,
            "recommended_prior_weight": 0.69,
            "negative_transfer_warning": False,
            "note": "synthetic demo LORO confidence (2 runs)",
        },
        "source_asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-02", "demo-pt-wpd-03"],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_acceleration_plan",
    }


def demo_nearest_eval(template: str | None, params: dict[str, float], k: int = 5) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    candidates = [
        ("demo-run-wpd-01", "design_run", "demo_wpd_01", 0.14, -24.6, -3.12, "openems", {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0, "gap_mm": 0.42}),
        ("demo-pt-wpd-02", "eval_point", "demo_wpd_01", 0.22, -19.8, -3.25, "openems", {"arm_len_mm": 20.4, "w_arm_mm": 1.08, "r_iso_ohm": 102.0, "gap_mm": 0.45}),
        ("demo-pt-wpd-03", "eval_point", "demo_wpd_02", 0.31, -28.1, -3.38, "hfss", {"arm_len_mm": 19.55, "w_arm_mm": 1.24, "r_iso_ohm": 99.0, "gap_mm": 0.38}),
    ]
    shared = sorted(set(params) & {"arm_len_mm", "w_arm_mm", "r_iso_ohm", "gap_mm"}) or ["arm_len_mm"]
    spans = {"arm_len_mm": 3.65, "w_arm_mm": 0.46, "r_iso_ohm": 25.0, "gap_mm": 0.30}
    neighbors = []
    for aid, kind, rid, cost, s11, s21, tier, cparams in candidates:
        sq = 0.0
        deltas = {}
        for d in shared:
            if d in params and d in cparams:
                diff = cparams[d] - params[d]
                deltas[d] = round(diff, 4)
                sq += (diff / spans[d]) ** 2
        dist = math.sqrt(sq / max(1, len(deltas) or 1))
        neighbors.append({
            "asset_id": aid,
            "kind": kind,
            "run_id": rid,
            "distance": round(dist, 5),
            "cost": cost,
            "s11_max_db": s11,
            "s21_min_db": s21,
            "verdict": "pass",
            "fidelity_tier": tier,
            "real_solver": True,
            "params": cparams,
            "deltas": deltas,
        })
    neighbors.sort(key=lambda item: item["distance"])
    neighbors = neighbors[: max(1, k)]
    weights = [1.0 / (n["distance"] + 1e-6) for n in neighbors]
    wsum = sum(weights)
    return {
        "schema": "dkb.nearest_eval.v1",
        "template": tpl,
        "query": params,
        "shared_dims": shared,
        "n_candidates": len(candidates),
        "neighbors": neighbors,
        "estimate": {
            "cost": sum(w * n["cost"] for w, n in zip(weights, neighbors, strict=True)) / wsum,
            "s11_max_db": sum(w * n["s11_max_db"] for w, n in zip(weights, neighbors, strict=True)) / wsum,
            "s21_min_db": sum(w * n["s21_min_db"] for w, n in zip(weights, neighbors, strict=True)) / wsum,
        },
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "warning": "synthetic demo interpolation; not a solver result",
    }


def _synth_curve(f_center: float, depth_factor: float = 0.04, il_penalty: float = 0.0) -> dict[str, Any]:
    freqs_hz: list[float] = []
    s11_pairs: list[list[float]] = []
    s11_db: list[float] = []
    s21_db: list[float] = []
    s22_db: list[float] = []
    for i in range(73):
        f_ghz = 1.5 + i * (1.8 / 72.0)
        freqs_hz.append(round(f_ghz * 1e9, 1))
        detune = (f_ghz - f_center) / 0.38
        mag11 = min(0.90, math.hypot(detune, depth_factor) / math.hypot(detune, 1.0))
        ang11 = -math.pi * (f_ghz - 1.5) * 0.85
        re11 = mag11 * math.cos(ang11)
        im11 = mag11 * math.sin(ang11)
        s11_pairs.append([round(re11, 5), round(im11, 5)])
        s11_db.append(round(20.0 * math.log10(max(mag11, 1e-4)), 3))
        s21_mag = max(0.22, 0.707 * math.sqrt(max(0.05, 1.0 - 0.55 * mag11 * mag11)))
        s21_db.append(round(20.0 * math.log10(s21_mag) - il_penalty, 3))
        s22_db.append(round(20.0 * math.log10(max(mag11 * 0.92, 1e-4)), 3))
    return {
        "freq_hz": freqs_hz,
        "s11": s11_pairs,
        "db": {"S11": s11_db, "S21": s21_db, "S22": s22_db},
    }


def demo_curve_payload(asset_id: str) -> tuple[int, dict[str, Any]]:
    is_b = asset_id == _DEMO_CURVE_ID_B
    data = _synth_curve(2.46, depth_factor=0.075, il_penalty=0.22) if is_b else _synth_curve(2.40, depth_factor=0.04, il_penalty=0.0)
    title = "wilkinson_24ghz_meas_demo.s2p" if is_b else "wilkinson_24ghz_demo.s2p"
    file_lbl = (
        "demo:wilkinson/demo_wpd_02/wilkinson_24ghz_meas_demo.s2p"
        if is_b
        else "demo:wilkinson/demo_wpd_01/wilkinson_24ghz_demo.s2p"
    )
    return 200, {
        "asset_id": asset_id,
        "title": title,
        "file": file_lbl,
        "format": "RI",
        "freq_hz": data["freq_hz"],
        "db": data["db"],
        "s11": data["s11"],
        "band_ghz": [2.3, 2.5],
        "note": DEMO_NOTE,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_waveform_features(asset_id: str) -> tuple[int, dict[str, Any]]:
    if asset_id not in (_DEMO_CURVE_ID, _DEMO_CURVE_ID_B):
        return 404, {"error": f"no such demo curve asset: {asset_id}"}
    is_b = asset_id == _DEMO_CURVE_ID_B
    f_res = 2.46 if is_b else 2.40
    s11_min = -22.5 if is_b else -27.96
    gd_freqs = [round(2.1 + i * 0.05, 3) for i in range(13)]
    gd_vals = [
        round((0.88 if is_b else 0.76) + 0.09 * math.exp(-(((f - f_res) / 0.18) ** 2)) + 0.015 * math.sin(i * 0.9), 4)
        for i, f in enumerate(gd_freqs)
    ]
    peaks = (
        [
            {"delay_ps": 182.4, "amplitude": 0.118, "approx_z_ratio": 1.268, "approx_z_note": "unsigned approximate reflection magnitude proxy"},
            {"delay_ps": 446.0, "amplitude": 0.064, "approx_z_ratio": 1.137, "approx_z_note": "unsigned approximate reflection magnitude proxy"},
        ]
        if is_b
        else [
            {"delay_ps": 168.0, "amplitude": 0.072, "approx_z_ratio": 1.155, "approx_z_note": "unsigned approximate reflection magnitude proxy"},
            {"delay_ps": 421.5, "amplitude": 0.041, "approx_z_ratio": 1.086, "approx_z_note": "unsigned approximate reflection magnitude proxy"},
        ]
    )
    return 200, {
        "asset_id": asset_id,
        "persisted": False,
        "available": True,
        "n_ports": 2,
        "ports_present": ["s11", "s21", "s22"],
        "target_band_ghz": [2.3, 2.5],
        "f_res_ghz": f_res,
        "s11_min_db": s11_min,
        "bw_10db_ghz": 0.62 if is_b else 0.68,
        "fbw_10db_pct": 25.2 if is_b else 28.33,
        "q_loaded": 7.9 if is_b else 7.1,
        "s21_min_db": -3.48 if is_b else -3.19,
        "s21_median_db": -3.34 if is_b else -3.12,
        "s21_ripple_db": 0.24 if is_b else 0.12,
        "gd_mean_ns": round(sum(gd_vals) / len(gd_vals), 4),
        "gd_ripple_ns": round(max(gd_vals) - min(gd_vals), 4),
        "gd_freqs_ghz": gd_freqs,
        "gd_ns": gd_vals,
        "amp_imbalance_db": 0.18 if is_b else 0.06,
        "phase_diff_deg": 2.1 if is_b else 0.7,
        "phase_imbalance_deg": 2.1 if is_b else 0.7,
        "isolation_min_db": -23.4 if is_b else -26.4,
        "tdr_peaks": peaks,
        "tdr_res_ps": 277.8,
        "warnings": [],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_rf_waveform_features",
    }


def demo_compare_curves(id_a: str, id_b: str, *, band_ghz: list[float] | None = None) -> dict[str, Any]:
    ca = _synth_curve(2.40, depth_factor=0.04, il_penalty=0.0)
    cb = _synth_curve(2.46, depth_factor=0.075, il_penalty=0.22)
    freqs_ghz = [round(f / 1e9, 4) for f in ca["freq_hz"]]
    s11_a = ca["db"]["S11"]
    s11_b = cb["db"]["S11"]
    if band_ghz and len(band_ghz) == 2:
        lo, hi = min(band_ghz[0], band_ghz[1]), max(band_ghz[0], band_ghz[1])
        idx = [i for i, f in enumerate(freqs_ghz) if lo <= f <= hi]
    else:
        idx = list(range(len(freqs_ghz)))
    if not idx:
        idx = list(range(len(freqs_ghz)))
    gf = [freqs_ghz[i] for i in idx]
    diff = [round(s11_b[i] - s11_a[i], 4) for i in idx]
    sq_err = sum(d * d for d in diff) / max(len(diff), 1)
    mae = sum(abs(d) for d in diff) / max(len(diff), 1)
    return {
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_interpolated_s_param_curve_comparison",
        "a": {"asset_id": id_a, "title": "wilkinson_24ghz_demo.s2p"},
        "b": {"asset_id": id_b, "title": "wilkinson_24ghz_meas_demo.s2p"},
        "overlap_band_ghz": [gf[0], gf[-1]],
        "grid_points": len(gf),
        "s11_db_rmse": round(math.sqrt(sq_err), 4),
        "s11_db_mae": round(mae, 4),
        "s11_db_corr": 0.9612,
        "s11_min_a_db": -27.96,
        "s11_min_b_db": -22.5,
        "s21_db_rmse": 0.24,
        "s21_db_mae": 0.22,
        "delta": {
            "convention": "b_minus_a",
            "delta_f_res_ghz": 0.06,
            "delta_s11_min_db": 5.46,
            "delta_s21_median_db": -0.22,
            "tdr_peak_shift_ps": 14.4,
            "symptoms": [
                "resonant_freq_shifted_up",
                "return_loss_degraded",
                "imped_discontinuity_shifted",
            ],
        },
        "delta_trace": {
            "convention": "b_minus_a",
            "freq_ghz": gf,
            "delta_s11_db": diff,
        },
        "suggested_rules": [
            {
                "asset_id": "demo-rule-r001",
                "title": "rule DEMO-R001 · Quarter-wave arm resonance shift",
                "locator": "rules.DEMO-R001",
                "matched_symptoms": ["resonant_freq_shifted_up"],
                "score": 2,
            },
            {
                "asset_id": "demo-rule-r002",
                "title": "rule DEMO-R002 · Isolation resistor tuning",
                "locator": "rules.DEMO-R002",
                "matched_symptoms": ["return_loss_degraded"],
                "score": 1,
            },
        ],
    }


def demo_jacobian(template: str | None = None) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    entries = [
        {
            "metric": "f_res_ghz",
            "param": "arm_len_mm",
            "median_slope": -0.118,
            "iqr_slope": [-0.126, -0.109],
            "median_elasticity": -2.336,
            "sign_consistency": 1.0,
            "n_pairs": 8,
            "n_fd_pairs": 6,
            "n_ridge_runs": 2,
            "n_runs": 2,
            "method": "mixed",
            "typical_step_hint": 0.25,
            "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-02"],
        },
        {
            "metric": "s11_max_db",
            "param": "w_arm_mm",
            "median_slope": -18.4,
            "iqr_slope": [-21.0, -15.2],
            "median_elasticity": -21.71,
            "sign_consistency": 0.875,
            "n_pairs": 8,
            "n_fd_pairs": 5,
            "n_ridge_runs": 3,
            "n_runs": 2,
            "method": "mixed",
            "typical_step_hint": 0.05,
            "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-03"],
        },
        {
            "metric": "cost",
            "param": "r_iso_ohm",
            "median_slope": 0.014,
            "iqr_slope": [0.008, 0.022],
            "median_elasticity": 1.4,
            "sign_consistency": 0.75,
            "n_pairs": 6,
            "n_fd_pairs": 4,
            "n_ridge_runs": 2,
            "n_runs": 2,
            "method": "single_param_fd",
            "typical_step_hint": 2.0,
            "asset_ids": ["demo-pt-wpd-02", "demo-pt-wpd-05"],
        },
        {
            "metric": "s21_min_db",
            "param": "gap_mm",
            "median_slope": -0.62,
            "iqr_slope": [-0.88, -0.34],
            "median_elasticity": -0.26,
            "sign_consistency": 0.6667,
            "n_pairs": 6,
            "n_fd_pairs": 6,
            "n_ridge_runs": 0,
            "n_runs": 1,
            "method": "single_param_fd",
            "typical_step_hint": 0.04,
            "asset_ids": ["demo-pt-wpd-05", "demo-pt-wpd-06"],
        },
    ]
    return {
        "schema": "dkb.jacobian.v1",
        "template": tpl,
        "band": "2.3-2.5 GHz",
        "substrate": "ro4350b",
        "n_eval_points": 6,
        "n_groups": 2,
        "entries": entries,
        "by_metric": {
            "cost": [entries[2]],
            "f_res_ghz": [entries[0]],
            "s11_max_db": [entries[1]],
            "s21_min_db": [entries[3]],
        },
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_within_run_jacobian",
    }


def demo_consolidate(template: str | None = None) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    summary = {
        "schema": "dkb.consolidate.v1",
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_offline_consolidation",
        "template": tpl,
        "n_facets": 10,
        "n_runs": 1,
        "n_eval_points": 5,
        "n_s_params": 2,
        "best_cost_timeline": [
            {"run_id": "demo_wpd_01", "cost": 0.22, "s11_max_db": -19.8, "asset_id": "demo-pt-wpd-02"},
            {"run_id": "demo_wpd_01", "cost": 0.14, "s11_max_db": -24.6, "asset_id": "demo-run-wpd-01"},
        ],
        "top_failure_clusters": [{"cluster": "resonance_shift", "count": 1}],
        "notes_summary": {
            "active": 0,
            "validated": 1,
            "contested": 0,
            "superseded": 0,
            "total": 1,
            "contested_warnings": [],
        },
        "outcome_receipts_summary": {"validated": 2, "refuted": 0, "total": 2},
        "parameter_drift_alert": {
            "detected": False,
            "reason": "insufficient_runs",
            "n_runs_compared": 2,
            "drifts": [],
        },
    }
    if template:
        return summary
    return {
        "schema": "dkb.consolidate.v1",
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "n_templates": 1,
        "templates": [summary],
    }


def demo_graph(asset_id: str, *, hops: int = 2) -> tuple[int, dict[str, Any]]:
    if asset_id != "note:demo-note-1" and asset_id not in _DEMO_ASSET_MAP:
        return 404, {"error": f"no such demo asset: {asset_id}"}
    all_edges = [
        {"src": "demo-run-wpd-01", "dst": _DEMO_CURVE_ID, "rel": "measured_by", "weight": 1.0, "source_method": "demo"},
        {"src": "demo-run-wpd-01", "dst": "demo-rule-r001", "rel": "triggered_rule", "weight": 1.0, "source_method": "demo"},
        {"src": "demo-run-wpd-01", "dst": "demo-pt-wpd-02", "rel": "derived_from", "weight": 1.0, "source_method": "demo"},
        {"src": "demo-run-wpd-01", "dst": "demo-pt-wpd-04", "rel": "derived_from", "weight": 0.6, "source_method": "demo"},
        {"src": "demo-sens-wpd", "dst": "demo-run-wpd-01", "rel": "derived_from", "weight": 1.0, "source_method": "demo"},
        {"src": "note:demo-note-1", "dst": "demo-run-wpd-01", "rel": "supported_by", "weight": 1.0, "source_method": "demo"},
        {"src": "demo-pt-wpd-03", "dst": _DEMO_CURVE_ID_B, "rel": "measured_by", "weight": 1.0, "source_method": "demo"},
        {"src": "demo-pt-wpd-03", "dst": "demo-rule-r002", "rel": "triggered_rule", "weight": 0.8, "source_method": "demo"},
        {"src": "demo-pt-wpd-02", "dst": "demo-pt-wpd-03", "rel": "derived_from", "weight": 0.7, "source_method": "demo"},
        {"src": "demo-pt-wpd-05", "dst": "demo-run-wpd-01", "rel": "derived_from", "weight": 0.9, "source_method": "demo"},
    ]
    why: dict[str, tuple[int, str]] = {asset_id: (0, "seed")}
    frontier = [asset_id]
    kept_edges: dict[tuple[str, str, str], dict[str, Any]] = {}
    for depth in range(1, max(1, min(hops, 2)) + 1):
        nxt: list[str] = []
        for e in all_edges:
            if e["src"] in frontier or e["dst"] in frontier:
                kept_edges[(e["src"], e["dst"], e["rel"])] = e
                if e["dst"] not in why:
                    why[e["dst"]] = (depth, f"via {e['rel']} from {e['src']}")
                    nxt.append(e["dst"])
                if e["src"] not in why:
                    why[e["src"]] = (depth, f"via ~{e['rel']} from {e['dst']}")
                    nxt.append(e["src"])
        frontier = nxt
    nodes = []
    for nid, (d, reached) in sorted(why.items(), key=lambda kv: (kv[1][0], kv[0])):
        if nid == "note:demo-note-1":
            nodes.append({"id": nid, "kind": "design_note", "title": "Keep arm_len_mm close to 19.8 mm before sweeping resistor parasitics.", "hops": d, "why": reached, "path": []})
        else:
            a = _DEMO_ASSET_MAP.get(nid)
            nodes.append({"id": nid, "kind": a["kind"] if a else "unknown", "title": a["title"] if a else nid, "hops": d, "why": reached, "path": []})
    return 200, {
        "center": asset_id,
        "hops": hops,
        "nodes": nodes,
        "edges": list(kept_edges.values()),
        "notes": [],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_wave_search(
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    s11_max_db: float | None = None,
    s21_min_db: float | None = None,
) -> dict[str, Any]:
    s11_obs = -24.6
    s21_obs = -3.12
    margins = []
    viols = []
    if s11_max_db is not None:
        m = s11_max_db - s11_obs
        margins.append(m)
        viols.append(max(0.0, -m))
    if s21_min_db is not None:
        m = s21_obs - s21_min_db
        margins.append(m)
        viols.append(max(0.0, -m))
    margin_db = min(margins) if margins else 0.0
    viol_db = max(viols) if viols else 0.0
    return {
        "results": [
            {
                "asset_id": _DEMO_CURVE_ID,
                "kind": "s_param",
                "n_ports": 2,
                "f_min_ghz": 1.5,
                "f_max_ghz": 3.3,
                "satisfied": viol_db == 0.0,
                "violation_db": round(viol_db, 4),
                "margin_db": round(margin_db, 4),
                "meta": {"s11_min_db": -27.96, "s11_min_freq_ghz": 2.4, "s11_bw_10db_ghz": 0.68},
                "derived": True,
                "demo_fallback": True,
            }
        ],
        "query": {"f_min_ghz": f_min_ghz, "f_max_ghz": f_max_ghz, "s11_max_db": s11_max_db, "s21_min_db": s21_min_db},
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_pareto_metrics(template: str | None = None) -> dict[str, Any]:
    return {
        "template": template or DEMO_TEMPLATE,
        "n_points": 6,
        "metrics": [
            {"metric": "s11_db", "n_points": 6},
            {"metric": "il_db", "n_points": 6},
            {"metric": "isolation_db", "n_points": 6},
            {"metric": "cost", "n_points": 6},
        ],
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_pareto(template: str, objectives: list[tuple[str, str]]) -> dict[str, Any]:
    raw_pts = [
        ("demo-run-wpd-01", "demo_wpd_01", 1, True, {"arm_len_mm": 19.8, "w_arm_mm": 1.18}, {"s11_db": -24.6, "il_db": -3.12, "isolation_db": -26.4, "cost": 0.14}),
        ("demo-pt-wpd-03", "demo_wpd_02", 1, True, {"arm_len_mm": 19.55, "w_arm_mm": 1.24}, {"s11_db": -28.1, "il_db": -3.38, "isolation_db": -24.0, "cost": 0.31}),
        ("demo-pt-wpd-05", "demo_wpd_02", 1, True, {"arm_len_mm": 19.95, "w_arm_mm": 1.14}, {"s11_db": -21.2, "il_db": -3.05, "isolation_db": -27.8, "cost": 0.18}),
        ("demo-pt-wpd-02", "demo_wpd_01", 2, False, {"arm_len_mm": 20.4, "w_arm_mm": 1.08}, {"s11_db": -19.8, "il_db": -3.25, "isolation_db": -22.1, "cost": 0.22}),
        ("demo-pt-wpd-06", "demo_wpd_01", 2, False, {"arm_len_mm": 20.1, "w_arm_mm": 1.11}, {"s11_db": -22.0, "il_db": -3.44, "isolation_db": -20.5, "cost": 0.39}),
        ("demo-pt-wpd-04", "demo_wpd_01", 3, False, {"arm_len_mm": 23.2, "w_arm_mm": 0.78}, {"s11_db": -7.8, "il_db": -4.15, "isolation_db": -12.4, "cost": 1.48}),
    ]
    m0 = objectives[0][0]
    m1 = objectives[1][0]
    m2 = objectives[2][0] if len(objectives) >= 3 else None
    plot = []
    front = []
    for aid, rid, rank, on_front, params, metrics in raw_pts:
        pt = {
            "asset_id": aid,
            "run_id": rid,
            "rank": rank,
            "on_front": on_front,
            "params": params,
            "metrics": metrics,
            "cost": metrics["cost"],
            "x": metrics.get(m0),
            "y": metrics.get(m1),
            "z": metrics.get(m2) if m2 else None,
        }
        plot.append(pt)
        if on_front:
            front.append(pt)
    return {
        "template": template or DEMO_TEMPLATE,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "n_points": len(plot),
        "n_excluded": 0,
        "objectives": [{"metric": n, "direction": d} for n, d in objectives],
        "front": front,
        "ranks": plot,
        "plot_points": plot,
        "summary": {
            "per_objective": {
                n: {
                    "direction": d,
                    "min": min(p["metrics"].get(n, 0.0) for p in front),
                    "max": max(p["metrics"].get(n, 0.0) for p in front),
                }
                for n, d in objectives
            },
            "tradeoffs": [{"objectives": [m0, m1], "bend": "convex (demo)"}],
        },
    }


def demo_verify(citations: list[Any]) -> dict[str, Any]:
    items = []
    verified = 0
    for c in citations:
        if not isinstance(c, dict):
            items.append({"ok": False, "claim": str(c), "asset_id": "", "quote": "", "reason": "invalid citation entry"})
            continue
        aid = str(c.get("asset_id") or "")
        quote = str(c.get("quote") or "")
        claim = str(c.get("claim") or aid)
        asset = _DEMO_ASSET_MAP.get(aid)
        if asset is None:
            items.append({"ok": False, "claim": claim, "asset_id": aid, "quote": quote, "reason": "demo asset not found"})
        elif quote and quote in asset["text"]:
            verified += 1
            items.append({"ok": True, "claim": claim, "asset_id": aid, "quote": quote, "matched_in": "text (demo)"})
        else:
            items.append({"ok": False, "claim": claim, "asset_id": aid, "quote": quote, "reason": "quote not found verbatim in demo asset"})
    total = len(items)
    failed = total - verified
    return {
        "total": total,
        "verified": verified,
        "failed": failed,
        "ratio": round(verified / total, 4) if total else 0.0,
        "items": items,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_antenna_patterns(asset_id: str | None = None) -> tuple[int, dict[str, Any]]:
    asset = _DEMO_ASSET_MAP[_DEMO_ANTENNA_ID]
    f = asset["fields"]
    detail = {
        "asset_id": asset["asset_id"],
        "title": asset["title"],
        "format": f["format"],
        "frequency_hz": f["frequency_hz"],
        "n_points": f["n_points"],
        "gain_unit": f["gain_unit"],
        "is_absolute_gain": f["is_absolute_gain"],
        "peak_gain_dbi": f["peak_gain_dbi"],
        "main_lobe_theta_deg": f["main_lobe_theta_deg"],
        "main_lobe_phi_deg": f["main_lobe_phi_deg"],
        "hpbw_e_deg": f["hpbw_e_deg"],
        "hpbw_h_deg": f["hpbw_h_deg"],
        "front_to_back_db": f["front_to_back_db"],
        "sll_db": f["sll_db"],
        "xpd_db": f["xpd_db"],
        "e_plane_cut": f["e_plane_cut"],
        "h_plane_cut": f["h_plane_cut"],
        "files": [{"root": x["root"], "path": x["rel_path"]} for x in asset["files"]],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": f["derived_method"],
    }
    if asset_id:
        if asset_id != _DEMO_ANTENNA_ID:
            return 404, {"error": f"no such demo antenna pattern: {asset_id}"}
        return 200, detail
    summary = {k: v for k, v in detail.items() if k not in ("e_plane_cut", "h_plane_cut")}
    return 200, {
        "patterns": [summary],
        "count": 1,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_dimensionless(
    *,
    template: str | None = None,
    f0_ghz: float = 5.8,
    er: float = 3.55,
    h_mm: float | None = 0.508,
) -> dict[str, Any]:
    c_mm_ghz = 299.792458
    src_f0 = 2.4
    src_er = 3.66
    src_h = 0.508
    src_lg = c_mm_ghz / (src_f0 * math.sqrt(src_er))
    tgt_lg = c_mm_ghz / (f0_ghz * math.sqrt(er))
    scale = tgt_lg / src_lg
    h_scale = (h_mm / src_h) if h_mm else None

    src_arm = 19.8
    src_w = 1.18
    src_gap = 0.42
    arm_ratio = src_arm / src_lg
    w_ratio = src_w / src_h
    gap_ratio = src_gap / src_h

    projected: dict[str, dict[str, Any]] = {
        "arm_len_mm": {
            "value_mm": round(arm_ratio * tgt_lg, 4),
            "ratio": round(arm_ratio, 6),
            "basis": "length_over_lambda_g",
            "scale_factor": round(scale, 6),
            "source_value": src_arm,
            "derived": True,
            "not_a_solver_result": True,
        },
    }
    starting: dict[str, dict[str, Any]] = {
        "arm_len_mm": {
            "min_mm": round(arm_ratio * tgt_lg * 0.94, 4),
            "median_mm": round(arm_ratio * tgt_lg, 4),
            "max_mm": round(arm_ratio * tgt_lg * 1.06, 4),
            "count": 2,
            "basis": "length_over_lambda_g",
            "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-03"],
            "derived": True,
            "not_a_solver_result": True,
            "solver_check_required": True,
        },
    }
    if h_mm is not None and h_scale is not None:
        for name, val, ratio in (("w_arm_mm", src_w, w_ratio), ("gap_mm", src_gap, gap_ratio)):
            proj_v = ratio * h_mm
            projected[name] = {
                "value_mm": round(proj_v, 4),
                "ratio": round(ratio, 6),
                "basis": "width_over_h",
                "scale_factor": round(h_scale, 6),
                "source_value": val,
                "derived": True,
                "not_a_solver_result": True,
            }
            starting[name] = {
                "min_mm": round(proj_v * 0.92, 4),
                "median_mm": round(proj_v, 4),
                "max_mm": round(proj_v * 1.08, 4),
                "count": 2,
                "basis": "width_over_h",
                "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-03"],
                "derived": True,
                "not_a_solver_result": True,
                "solver_check_required": True,
            }

    return {
        "schema": "dkb.dimensionless.v1",
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_first_order_guided_wavelength_invariant_v1",
        "solver_check_required": True,
        "warning": (
            "Synthetic demo dimensionless estimate using er as a proxy for eps_eff; "
            "every projected starting dimension must be verified in an EM solver."
        ),
        "query": {
            "template": template or DEMO_TEMPLATE,
            "target_f0_ghz": f0_ghz,
            "target_er": er,
            "target_h_mm": h_mm,
            "target_lambda_g_mm": round(tgt_lg, 4),
        },
        "analogs": [
            {
                "asset_id": "demo-run-wpd-01",
                "kind": "design_run",
                "template": template or DEMO_TEMPLATE,
                "run_id": "demo_wpd_01",
                "substrate": "ro4350b",
                "solver": "openems",
                "fidelity_tier": "openems",
                "src_f0_ghz": src_f0,
                "src_er": src_er,
                "src_h_mm": src_h,
                "src_lambda_g_mm": round(src_lg, 4),
                "scale_factor": round(scale, 6),
                "h_scale": round(h_scale, 6) if h_scale is not None else None,
                "compatibility_score": 0.91,
                "projected_params": projected,
                "derived": True,
                "not_a_solver_result": True,
                "solver_check_required": True,
            },
            {
                "asset_id": "demo-pt-wpd-03",
                "kind": "eval_point",
                "template": template or DEMO_TEMPLATE,
                "run_id": "demo_wpd_02",
                "substrate": "ro4350b",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "src_f0_ghz": src_f0,
                "src_er": src_er,
                "src_h_mm": src_h,
                "src_lambda_g_mm": round(src_lg, 4),
                "scale_factor": round(scale, 6),
                "h_scale": round(h_scale, 6) if h_scale is not None else None,
                "compatibility_score": 0.87,
                "projected_params": projected,
                "derived": True,
                "not_a_solver_result": True,
                "solver_check_required": True,
            },
        ],
        "projected_starting_ranges": starting,
        "citations": ["demo-run-wpd-01", "demo-pt-wpd-03"],
        "candidate_count": 2,
        "returned_count": 2,
    }


def demo_fidelity_bias(template: str | None = None) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    return {
        "schema": "dkb.fidelity_bias.v1",
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_cross_fidelity_median_shift_v1",
        "template": tpl,
        "allow_fake": False,
        "include_unverified": False,
        "facets_considered": 24,
        "excluded_fake": 0,
        "tier_summaries": {
            "openems": {
                "tier": "openems",
                "count": 14,
                "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-02", "demo-pt-wpd-05"],
                "bands": ["2.3-2.5 GHz"],
                "metrics": {
                    "cost": {"count": 14, "median": 0.21, "mean": 0.24, "iqr": 0.08, "min": 0.14, "max": 0.39},
                    "s11_max_db": {"count": 14, "median": -22.4, "mean": -21.9, "iqr": 3.4, "min": -24.6, "max": -19.8},
                    "s21_min_db": {"count": 14, "median": -3.19, "mean": -3.21, "iqr": 0.19, "min": -3.44, "max": -3.05},
                    "f_res_ghz": {"count": 14, "median": 2.40, "mean": 2.405, "iqr": 0.03, "min": 2.38, "max": 2.43},
                },
            },
            "hfss": {
                "tier": "hfss",
                "count": 6,
                "asset_ids": ["demo-pt-wpd-03"],
                "bands": ["2.3-2.5 GHz"],
                "metrics": {
                    "cost": {"count": 6, "median": 0.29, "mean": 0.31, "iqr": 0.06, "min": 0.24, "max": 0.37},
                    "s11_max_db": {"count": 6, "median": -26.8, "mean": -26.1, "iqr": 2.2, "min": -28.1, "max": -24.2},
                    "s21_min_db": {"count": 6, "median": -3.31, "mean": -3.34, "iqr": 0.14, "min": -3.38, "max": -3.20},
                    "f_res_ghz": {"count": 6, "median": 2.43, "mean": 2.432, "iqr": 0.02, "min": 2.41, "max": 2.45},
                },
            },
            "meas": {
                "tier": "meas",
                "count": 4,
                "asset_ids": [_DEMO_CURVE_ID_B],
                "bands": ["2.3-2.5 GHz"],
                "metrics": {
                    "s11_max_db": {"count": 4, "median": -22.5, "mean": -22.1, "iqr": 2.8, "min": -24.0, "max": -20.2},
                    "s21_min_db": {"count": 4, "median": -3.48, "mean": -3.50, "iqr": 0.16, "min": -3.60, "max": -3.38},
                    "f_res_ghz": {"count": 4, "median": 2.46, "mean": 2.458, "iqr": 0.025, "min": 2.44, "max": 2.48},
                },
            },
        },
        "pairs": [
            {
                "from_tier": "openems",
                "to_tier": "hfss",
                "n_from": 14,
                "n_to": 6,
                "confidence": "medium",
                "band_bucket": "2.3-2.5 GHz",
                "metric_shifts": {
                    "s11_max_db": {"from_median": -22.4, "to_median": -26.8, "shift": -4.4, "n_from": 14, "n_to": 6, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": ["demo-pt-wpd-03"]},
                    "s21_min_db": {"from_median": -3.19, "to_median": -3.31, "shift": -0.12, "n_from": 14, "n_to": 6, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": ["demo-pt-wpd-03"]},
                    "f_res_ghz": {"from_median": 2.40, "to_median": 2.43, "shift": 0.03, "n_from": 14, "n_to": 6, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": ["demo-pt-wpd-03"]},
                    "cost": {"from_median": 0.21, "to_median": 0.29, "shift": 0.08, "n_from": 14, "n_to": 6, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": ["demo-pt-wpd-03"]},
                },
                "param_shifts": {},
                "pre_compensation_hints": [
                    {"metric": "f_res_ghz", "direction": "up", "suggested_pre_offset": -0.03, "confidence": "medium", "rationale": "HFSS shifted +0.03 GHz above openEMS (demo)."},
                ],
                "derived": True,
                "not_a_solver_result": True,
            },
            {
                "from_tier": "hfss",
                "to_tier": "meas",
                "n_from": 6,
                "n_to": 4,
                "confidence": "medium",
                "band_bucket": "2.3-2.5 GHz",
                "metric_shifts": {
                    "s11_max_db": {"from_median": -26.8, "to_median": -22.5, "shift": 4.3, "n_from": 6, "n_to": 4, "confidence": "medium", "from_asset_ids": ["demo-pt-wpd-03"], "to_asset_ids": [_DEMO_CURVE_ID_B]},
                    "s21_min_db": {"from_median": -3.31, "to_median": -3.48, "shift": -0.17, "n_from": 6, "n_to": 4, "confidence": "medium", "from_asset_ids": ["demo-pt-wpd-03"], "to_asset_ids": [_DEMO_CURVE_ID_B]},
                    "f_res_ghz": {"from_median": 2.43, "to_median": 2.46, "shift": 0.03, "n_from": 6, "n_to": 4, "confidence": "medium", "from_asset_ids": ["demo-pt-wpd-03"], "to_asset_ids": [_DEMO_CURVE_ID_B]},
                },
                "param_shifts": {},
                "pre_compensation_hints": [
                    {"metric": "s21_min_db", "direction": "down", "suggested_pre_offset": 0.17, "confidence": "medium", "rationale": "Measured loss is 0.17 dB higher than HFSS (demo)."},
                ],
                "derived": True,
                "not_a_solver_result": True,
            },
            {
                "from_tier": "openems",
                "to_tier": "meas",
                "n_from": 14,
                "n_to": 4,
                "confidence": "medium",
                "band_bucket": "2.3-2.5 GHz",
                "metric_shifts": {
                    "s11_max_db": {"from_median": -22.4, "to_median": -22.5, "shift": -0.1, "n_from": 14, "n_to": 4, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": [_DEMO_CURVE_ID_B]},
                    "s21_min_db": {"from_median": -3.19, "to_median": -3.48, "shift": -0.29, "n_from": 14, "n_to": 4, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": [_DEMO_CURVE_ID_B]},
                    "f_res_ghz": {"from_median": 2.40, "to_median": 2.46, "shift": 0.06, "n_from": 14, "n_to": 4, "confidence": "medium", "from_asset_ids": ["demo-run-wpd-01"], "to_asset_ids": [_DEMO_CURVE_ID_B]},
                },
                "param_shifts": {},
                "pre_compensation_hints": [],
                "derived": True,
                "not_a_solver_result": True,
            },
        ],
    }


def demo_hypergraph_impact(
    template: str | None = None,
    *,
    from_substrate: str | None = None,
    to_substrate: str | None = None,
    from_band: str | None = None,
    to_band: str | None = None,
    from_solver: str | None = None,
    to_solver: str | None = None,
) -> dict[str, Any]:
    tpl = template or DEMO_TEMPLATE
    f_sub = from_substrate or "ro4350b"
    t_sub = to_substrate or "fr4"
    return {
        "schema": "dkb.hypergraph.v1",
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "demo_deterministic_rf_hypergraph_v1",
        "solver_check_required": True,
        "template": tpl,
        "allow_fake": False,
        "filters": {
            "from": {"substrate": f_sub, "band": from_band, "solver": from_solver},
            "to": {"substrate": t_sub, "band": to_band, "solver": to_solver},
        },
        "cohort_a": {
            "hyperedges": 3,
            "count": 14,
            "metrics": {"cost": 0.18, "s11_max_db": -24.6, "s21_min_db": -3.12, "f_res_ghz": 2.40},
            "failure_clusters": {"resonance_shift": 1},
            "rules": ["demo-rule-r001"],
            "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-02", "demo-pt-wpd-05"],
        },
        "cohort_b": {
            "hyperedges": 2,
            "count": 6,
            "metrics": {"cost": 0.42, "s11_max_db": -17.8, "s21_min_db": -3.74, "f_res_ghz": 2.26},
            "failure_clusters": {"resonance_shift": 2, "insertion_loss_excess": 2},
            "rules": ["demo-rule-r001", "demo-rule-r002"],
            "asset_ids": ["demo-pt-wpd-04", "demo-pt-wpd-06"],
        },
        "metric_deltas": {
            "cost": {"from": 0.18, "to": 0.42, "delta": 0.24, "derived": True, "not_a_solver_result": True},
            "s11_max_db": {"from": -24.6, "to": -17.8, "delta": 6.8, "derived": True, "not_a_solver_result": True},
            "s21_min_db": {"from": -3.12, "to": -3.74, "delta": -0.62, "derived": True, "not_a_solver_result": True},
            "f_res_ghz": {"from": 2.40, "to": 2.26, "delta": -0.14, "derived": True, "not_a_solver_result": True},
        },
        "failure_cluster_deltas": [
            {"cluster": "insertion_loss_excess", "count_a": 0, "count_b": 2, "delta": 2, "direction": "increasing", "derived": True, "not_a_solver_result": True},
            {"cluster": "resonance_shift", "count_a": 1, "count_b": 2, "delta": 1, "direction": "increasing", "derived": True, "not_a_solver_result": True},
        ],
        "newly_triggered_rules": ["demo-rule-r002"],
        "resolved_rules": [],
        "contested_notes": [],
        "validated_notes": [
            {
                "note_id": "demo-note-1",
                "claim": "Keep arm_len_mm close to 19.8 mm before sweeping resistor parasitics.",
                "confidence_state": "validated",
                "scope_template": tpl,
                "scope_band": "2.3-2.5",
                "cohorts": ["cohort_a", "cohort_b"],
            }
        ],
        "citations": {
            "cohort_a": ["demo-run-wpd-01", "demo-pt-wpd-02", "demo-pt-wpd-05"],
            "cohort_b": ["demo-pt-wpd-04", "demo-pt-wpd-06"],
            "all": ["demo-pt-wpd-02", "demo-pt-wpd-04", "demo-pt-wpd-05", "demo-pt-wpd-06", "demo-run-wpd-01"],
        },
    }


def demo_perf_stats(base: dict[str, Any] | None = None) -> dict[str, Any]:
    out = dict(base or {})
    out.update({
        "db_bytes": int(out.get("db_bytes") or 0),
        "counts": {
            "files": 8,
            "assets": len(_DEMO_ASSETS),
            "asset_vectors": len(_DEMO_ASSETS),
            "design_facets": 6,
            "waveform_signatures": 2,
            "waveform_features": 2,
            "hyperedges": 5,
            "inference_cache": 4,
            "asset_edges": 10,
            "asset_duplicates": 0,
            "antenna_patterns": 1,
        },
        "vector_index": str(out.get("vector_index") or "auto"),
        "schema_version": int(out.get("schema_version") or 10),
        "ui_version": "6.2",
        "demo_fallback": True,
        "not_a_solver_result": True,
    })
    return out


# ---- Loop Bench v6.2 Demo Fallback Payloads ----


def demo_search_explain(q: str) -> dict[str, Any]:
    """Synthetic Retrieval X-Ray payload for empty libraries."""
    query = (q or "wilkinson isolation resistor").strip()
    search_res = demo_search(q=query, limit=6)
    candidates: list[dict[str, Any]] = []
    for idx, hit in enumerate(search_res["hits"], start=1):
        base = max(0.25, 1.0 - (idx - 1) * 0.14)
        word_bonus = round(0.42 * base, 4)
        alias_bonus = round(0.11 * base, 4) if idx <= 3 else 0.0
        vec_sim = round(0.84 - (idx - 1) * 0.09, 4)
        rr_raw = round(0.91 - (idx - 1) * 0.12, 4)
        sib_bonus = round(0.06 * base, 4) if idx <= 2 else 0.0
        weak_penalty = round(-0.04, 4) if idx >= 5 else 0.0
        final_score = round(
            max(0.01, word_bonus + 0.28 * vec_sim + alias_bonus + 0.15 * rr_raw + sib_bonus + weak_penalty),
            6,
        )
        candidates.append({
            "asset_id": hit["asset_id"],
            "title": hit["title"],
            "kind": hit["kind"],
            "rank": idx,
            "word_rank": idx,
            "word_cov": round(max(0.35, 1.0 - (idx - 1) * 0.12), 4),
            "vec_rank": max(1, idx + (1 if idx == 2 else 0)),
            "vec_sim": vec_sim,
            "alias_word_rank": idx if idx <= 3 else None,
            "alias_vec_rank": idx if idx <= 2 else None,
            "sparse_score": round(0.68 * base, 4),
            "colbert_score": None,
            "rrf_score": round(0.016 + 0.012 * base, 6),
            "rerank_raw": rr_raw,
            "word_bonus": word_bonus,
            "alias_bonus": alias_bonus,
            "sib_bonus": sib_bonus,
            "sib_gated": idx == 3,
            "weak_penalty": weak_penalty,
            "final_score": final_score,
        })
    return {
        "hits": search_res["hits"],
        "total": search_res["total"],
        "xray": {
            "query": query,
            "mode": "hybrid",
            "fts_stage": "stage1_high_idf",
            "weights": {
                "word": 1.0,
                "vec": 1.0,
                "alias_word": 0.4,
                "alias_vec": 0.4,
                "sparse": 0.0,
            },
            "expanded_aliases": ["wilkinson_power_divider", "r_iso_ohm", "return_loss"],
            "pruned_aliases": [],
            "stages_ms": {
                "expand_ms": 0.42,
                "word_ms": 1.15,
                "vec_ms": 2.38,
                "rrf_ms": 0.21,
                "rerank_ms": 4.05,
                "sibling_ms": 0.18,
                "total_ms": 8.39,
            },
            "candidates": candidates,
        },
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_tree(q: str = "", *, max_depth: int = 3) -> dict[str, Any]:
    """Synthetic PageIndex TOC skeleton payload for empty libraries."""
    depth = max(1, min(int(max_depth), 6))
    skeleton = [
        {
            "file_id": "demo-file-wpd-report",
            "root_name": "demo",
            "rel_path": "wilkinson/demo_wpd_01/design_report.md",
            "n_assets": 5,
            "tree": [
                {
                    "node_id": "n-wpd-1",
                    "title": "1. Specification & Stackup",
                    "level": 0,
                    "kind": "section",
                    "locator": "sec:1",
                    "char_count": 420,
                    "child_count": 1,
                    "key_metrics": {"f0_ghz": 2.4, "er": 3.66},
                    "summary": "2.4 GHz Wilkinson divider on RO4350B targeting S11 < -20 dB.",
                    "children": (
                        [
                            {
                                "node_id": "n-wpd-1-1",
                                "title": "1.1 Substrate RO4350B",
                                "level": 1,
                                "kind": "section",
                                "locator": "sec:1.1",
                                "char_count": 190,
                                "child_count": 0,
                                "key_metrics": {"h_mm": 0.508},
                                "summary": "Rogers RO4350B laminate parameters.",
                                "children": [],
                            }
                        ]
                        if depth >= 2
                        else []
                    ),
                },
                {
                    "node_id": "n-wpd-2",
                    "title": "2. Optimization Summary & Verification",
                    "level": 0,
                    "kind": "section",
                    "locator": "sec:2",
                    "char_count": 640,
                    "child_count": 0,
                    "key_metrics": {"s11_max_db": -24.6, "il_db": -3.12},
                    "summary": "Best arm_len_mm=19.8 mm achieved S11=-24.6 dB and isolation=-26.4 dB.",
                    "children": [],
                },
            ],
        },
        {
            "file_id": "demo-file-rules-yaml",
            "root_name": "demo",
            "rel_path": "knowledge/rules_demo.yaml",
            "n_assets": 2,
            "tree": [
                {
                    "node_id": "n-rules-1",
                    "title": "Diagnostic Rules",
                    "level": 0,
                    "kind": "rule",
                    "locator": "rules.DEMO-R001",
                    "char_count": 310,
                    "child_count": 0,
                    "key_metrics": {},
                    "summary": "DEMO-R001 (resonance shift) and DEMO-R002 (isolation resistor).",
                    "children": [],
                }
            ],
        },
    ]
    ql = (q or "").strip().lower()
    if ql:
        filtered = [
            f
            for f in skeleton
            if ql in f["rel_path"].lower()
            or any(ql in n["title"].lower() or ql in n["summary"].lower() for n in f["tree"])
        ]
        skeleton = filtered or skeleton
    return {
        "files": skeleton,
        "count": len(skeleton),
        "max_depth": depth,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_sketch_search(
    points: list[list[float]] | None = None,
    masks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Match a sketched target S11 curve or mask list against synthetic demo curves."""
    pts = points or []
    msk = masks or []
    f_vals = [float(p[0]) for p in pts if len(p) >= 2]
    s_vals = [float(p[1]) for p in pts if len(p) >= 2]
    target_f0 = (sum(f_vals) / len(f_vals)) if f_vals else 2.4
    if msk:
        first = msk[0]
        target_f0 = 0.5 * (float(first.get("f_min", 2.3)) + float(first.get("f_max", 2.5)))
        target_s11 = float(first.get("s11_max", -15.0))
    else:
        target_s11 = min(s_vals) if s_vals else -20.0

    def _score(cand_f0: float, cand_s11: float) -> float:
        df = abs(cand_f0 - target_f0) / max(0.5, target_f0 * 0.25)
        ds = abs(cand_s11 - target_s11) / 20.0
        return round(max(0.12, min(0.99, math.exp(-(0.8 * df + 0.5 * ds)))), 4)

    results = [
        {
            "asset_id": _DEMO_CURVE_ID,
            "title": "wilkinson_24ghz_demo.s2p",
            "template_family": DEMO_TEMPLATE,
            "score": _score(2.40, -24.6),
            "similarity": _score(2.40, -24.6),
            "rmse_db": round(abs(-24.6 - target_s11) * 0.42 + abs(2.40 - target_f0) * 3.1, 3),
            "f_res_ghz": 2.40,
            "s11_min_db": -24.6,
            "band_ghz": [2.3, 2.5],
            "coverage_ratio": 1.0,
            "pass_mask": True,
            "file": "demo:wilkinson/demo_wpd_01/wilkinson_24ghz_demo.s2p",
        },
        {
            "asset_id": _DEMO_CURVE_ID_B,
            "title": "wilkinson_24ghz_meas_demo.s2p",
            "template_family": DEMO_TEMPLATE,
            "score": _score(2.46, -22.5),
            "similarity": _score(2.46, -22.5),
            "rmse_db": round(abs(-22.5 - target_s11) * 0.45 + abs(2.46 - target_f0) * 3.1, 3),
            "f_res_ghz": 2.46,
            "s11_min_db": -22.5,
            "band_ghz": [2.3, 2.5],
            "coverage_ratio": 0.94,
            "pass_mask": target_s11 >= -22.5,
            "file": "demo:wilkinson/demo_wpd_02/wilkinson_24ghz_meas_demo.s2p",
        },
    ]
    results.sort(key=lambda item: -item["score"])
    return {
        "results": results,
        "points_received": len(pts),
        "masks_received": len(msk),
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_failure_radar(template: str | None = None) -> dict[str, Any]:
    """Synthetic Failure Archetype Radar payload for empty libraries."""
    tpl = (template or DEMO_TEMPLATE).strip() or DEMO_TEMPLATE
    archetypes = [
        {
            "archetype_id": "arch-freq-shift-low",
            "symptom_signature": ["freq_shift_low", "poor_return_loss"],
            "label": "Frequency Shift Low + Poor Return Loss",
            "count": 4,
            "templates": [tpl],
            "solvers": ["openems"],
            "param_ranges": {
                "arm_len_mm": {"min": 22.4, "median": 23.2, "max": 24.0},
                "w_arm_mm": {"min": 0.72, "median": 0.78, "max": 0.85},
            },
            "representative_asset_ids": ["demo-pt-wpd-04"],
            "citations": [
                {
                    "asset_id": "demo-pt-wpd-04",
                    "rel_path": "wilkinson/demo_wpd_01/trials.csv",
                    "kind": "eval_point",
                    "title": "wilkinson_power_divider anti-pattern (demo)",
                }
            ],
            "linked_rules": [
                {
                    "asset_id": "demo-rule-r001",
                    "rule_id": "DEMO-R001",
                    "title": "rule DEMO-R001 · Quarter-wave arm resonance shift",
                }
            ],
        },
        {
            "archetype_id": "arch-isolation-drop",
            "symptom_signature": ["excessive_insertion_loss"],
            "label": "Excessive Insertion Loss",
            "count": 2,
            "templates": [tpl],
            "solvers": ["openems", "hfss"],
            "param_ranges": {
                "r_iso_ohm": {"min": 118.0, "median": 124.0, "max": 132.0},
                "gap_mm": {"min": 0.60, "median": 0.68, "max": 0.75},
            },
            "representative_asset_ids": ["demo-pt-wpd-04"],
            "citations": [
                {
                    "asset_id": "demo-pt-wpd-04",
                    "rel_path": "wilkinson/demo_wpd_01/trials.csv",
                    "kind": "eval_point",
                    "title": "wilkinson_power_divider anti-pattern (demo)",
                }
            ],
            "linked_rules": [
                {
                    "asset_id": "demo-rule-r002",
                    "rule_id": "DEMO-R002",
                    "title": "rule DEMO-R002 · Isolation resistor tuning",
                }
            ],
        },
    ]
    return {
        "archetypes": archetypes,
        "n_failures_scanned": 6,
        "n_archetypes": len(archetypes),
        "allow_fake": False,
        "template": tpl,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_em_manifold(
    *,
    target_features: dict[str, float] | None = None,
    exclude_template: str | None = None,
) -> dict[str, Any]:
    """Synthetic Cross-Topology EM Manifold analog search payload."""
    tgt = dict(target_features or {"fbw_10db_pct": 12.0, "q_loaded": 8.3, "er": 3.55})
    excl = (exclude_template or "").strip()
    analogs = [
        {
            "asset_id": "demo-run-wpd-01",
            "template": DEMO_TEMPLATE,
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "openems",
            "distance": 0.24,
            "similarity": 0.806,
            "shared_dims": sorted(tgt.keys()),
            "vector": {"fbw_10db_pct": 11.4, "q_loaded": 8.8, "er": 3.66, "s11_min_db": -24.6},
            "rel_path": "wilkinson/demo_wpd_01/meta.json",
            "title": "wilkinson_power_divider openems (demo)",
            "linked_rules": [{"asset_id": "demo-rule-r001", "rule_id": "DEMO-R001"}],
        },
        {
            "asset_id": "demo-pt-wpd-03",
            "template": "coupled_line_bp_filter_demo",
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "hfss",
            "distance": 0.41,
            "similarity": 0.709,
            "shared_dims": sorted(tgt.keys()),
            "vector": {"fbw_10db_pct": 10.2, "q_loaded": 9.8, "er": 3.66, "s11_min_db": -28.1},
            "rel_path": "wilkinson/demo_wpd_02/trials.csv",
            "title": "Cross-topology resonator analog (demo)",
            "linked_rules": [{"asset_id": "demo-rule-r002", "rule_id": "DEMO-R002"}],
        },
    ]
    if excl:
        analogs = [a for a in analogs if a["template"].lower() != excl.lower()]
    return {
        "analogs": analogs,
        "n_candidates_scanned": 6,
        "target_vector": tgt,
        "exclude_template": excl,
        "min_shared_dims": 2,
        "allow_fake": False,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_knowledge_gap(template: str | None = None) -> dict[str, Any]:
    """Synthetic Knowledge-Gap heatmap and recommended anchor payload."""
    tpl = (template or DEMO_TEMPLATE).strip() or DEMO_TEMPLATE
    bands = ["2.3-2.5", "3.4-3.6", "5.7-5.9"]
    substrates = ["ro4350b", "fr4", "ro4003c"]
    matrix = [
        {
            "template": tpl,
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "total_real": 14,
            "openems_count": 10,
            "high_fidelity_count": 4,
            "measured_count": 2,
            "feasible_count": 11,
            "coverage_status": "covered",
        },
        {
            "template": tpl,
            "band": "2.3-2.5",
            "substrate": "fr4",
            "total_real": 6,
            "openems_count": 6,
            "high_fidelity_count": 0,
            "measured_count": 0,
            "feasible_count": 4,
            "coverage_status": "uncalibrated_low_fidelity",
        },
        {
            "template": tpl,
            "band": "3.4-3.6",
            "substrate": "ro4350b",
            "total_real": 2,
            "openems_count": 2,
            "high_fidelity_count": 0,
            "measured_count": 0,
            "feasible_count": 1,
            "coverage_status": "sparse",
        },
        {
            "template": tpl,
            "band": "5.7-5.9",
            "substrate": "ro4003c",
            "total_real": 0,
            "openems_count": 0,
            "high_fidelity_count": 0,
            "measured_count": 0,
            "feasible_count": 0,
            "coverage_status": "empty",
        },
        {
            "template": tpl,
            "band": "3.4-3.6",
            "substrate": "ro4003c",
            "total_real": 5,
            "openems_count": 3,
            "high_fidelity_count": 2,
            "measured_count": 0,
            "feasible_count": 4,
            "coverage_status": "no_measured",
        },
    ]
    anchors = [
        {
            "rank": 1,
            "gap_type": "cross_fidelity_gap",
            "template": tpl,
            "target_band": "2.3-2.5",
            "target_substrate": "fr4",
            "target_param": "",
            "target_value": None,
            "info_value_score": 93.35,
            "rationale": f"{tpl} (2.3-2.5, fr4) has 6 openEMS/FDTD facets and 0 high-fidelity/measured anchors.",
            "supporting_counts": {"total_real": 6, "openems_count": 6, "high_fidelity_count": 0, "measured_count": 0, "feasible_count": 4},
            "asset_ids": ["demo-pt-wpd-04"],
        },
        {
            "rank": 2,
            "gap_type": "sparse_cell",
            "template": tpl,
            "target_band": "3.4-3.6",
            "target_substrate": "ro4350b",
            "target_param": "",
            "target_value": None,
            "info_value_score": 51.0,
            "rationale": f"{tpl} (3.4-3.6, ro4350b) has only 2 real facets (below sparse_threshold=5).",
            "supporting_counts": {"total_real": 2, "openems_count": 2, "high_fidelity_count": 0, "measured_count": 0, "feasible_count": 1},
            "asset_ids": ["demo-pt-wpd-02"],
        },
        {
            "rank": 3,
            "gap_type": "parameter_void",
            "template": tpl,
            "target_band": "2.3-2.5",
            "target_substrate": "ro4350b",
            "target_param": "arm_len_mm",
            "target_value": 21.8,
            "info_value_score": 44.5,
            "rationale": "arm_len_mm has a wide interior sampling gap between 20.4 mm and 23.2 mm.",
            "supporting_counts": {"total_real": 14},
            "asset_ids": ["demo-run-wpd-01", "demo-pt-wpd-04"],
        },
    ]
    return {
        "coverage_matrix": matrix,
        "bands": bands,
        "substrates": substrates,
        "gaps": anchors,
        "recommended_anchors": anchors,
        "n_real_facets": 27,
        "n_excluded_fake": 0,
        "sparse_threshold": 5,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_lineage(
    template: str | None = None,
    *,
    delta_key: str | None = None,
    delta_val: float | None = None,
) -> dict[str, Any]:
    """Synthetic Design Lineage timeline + optional What-If Jacobian preview."""
    tpl = (template or DEMO_TEMPLATE).strip() or DEMO_TEMPLATE
    milestones = [
        {
            "timestamp": "2026-10-02T09:15:00Z",
            "stage": "coarse_sim",
            "asset_id": "demo-pt-wpd-04",
            "kind": "eval_point",
            "title": "Initial openEMS sweep (detuned)",
            "template": tpl,
            "run_id": "demo_wpd_01",
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "openems",
            "fidelity_tier": "openems",
            "feasible": 0,
            "status": "fail",
            "s11_max_db": -7.8,
            "s21_min_db": -4.15,
            "cost": 1.48,
            "params": {"arm_len_mm": 23.2, "w_arm_mm": 0.78, "r_iso_ohm": 124.0},
            "delta_s11_db": None,
            "delta_s21_db": None,
            "delta_cost": None,
        },
        {
            "timestamp": "2026-10-05T14:30:00Z",
            "stage": "coarse_sim",
            "asset_id": "demo-pt-wpd-02",
            "kind": "eval_point",
            "title": "Trimmed quarter-wave arm",
            "template": tpl,
            "run_id": "demo_wpd_01",
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "openems",
            "fidelity_tier": "openems",
            "feasible": 1,
            "status": "pass",
            "s11_max_db": -19.8,
            "s21_min_db": -3.25,
            "cost": 0.22,
            "params": {"arm_len_mm": 20.4, "w_arm_mm": 1.08, "r_iso_ohm": 102.0},
            "delta_s11_db": -12.0,
            "delta_s21_db": 0.90,
            "delta_cost": -1.26,
        },
        {
            "timestamp": "2026-10-08T11:05:00Z",
            "stage": "verified",
            "asset_id": "demo-run-wpd-01",
            "kind": "design_run",
            "title": "Promoted Wilkinson openEMS run",
            "template": tpl,
            "run_id": "demo_wpd_01",
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "openems",
            "fidelity_tier": "openems",
            "feasible": 1,
            "status": "pass",
            "s11_max_db": -24.6,
            "s21_min_db": -3.12,
            "cost": 0.14,
            "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0},
            "delta_s11_db": -4.8,
            "delta_s21_db": 0.13,
            "delta_cost": -0.08,
        },
        {
            "timestamp": "2026-10-12T16:45:00Z",
            "stage": "fine_sim",
            "asset_id": "demo-pt-wpd-03",
            "kind": "eval_point",
            "title": "HFSS verification sweep",
            "template": tpl,
            "run_id": "demo_wpd_02",
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "hfss",
            "fidelity_tier": "hfss",
            "feasible": 1,
            "status": "pass",
            "s11_max_db": -28.1,
            "s21_min_db": -3.38,
            "cost": 0.31,
            "params": {"arm_len_mm": 19.55, "w_arm_mm": 1.24, "r_iso_ohm": 99.0},
            "delta_s11_db": -3.5,
            "delta_s21_db": -0.26,
            "delta_cost": 0.17,
        },
        {
            "timestamp": "2026-10-15T10:20:00Z",
            "stage": "note",
            "asset_id": "demo-note-1",
            "kind": "note",
            "title": "Keep arm_len_mm close to 19.8 mm before sweeping resistor parasitics.",
            "template": tpl,
            "run_id": "demo_wpd_01",
            "band": "2.3-2.5",
            "substrate": "ro4350b",
            "solver": "",
            "fidelity_tier": "",
            "feasible": None,
            "status": "approved",
            "s11_max_db": None,
            "s21_min_db": None,
            "cost": None,
            "params": {},
            "delta_s11_db": None,
            "delta_s21_db": None,
            "delta_cost": None,
        },
    ]
    out: dict[str, Any] = {
        "template": tpl,
        "run_id": None,
        "milestones": milestones,
        "n_total": len(milestones),
        "truncated": False,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }
    if delta_key and delta_val is not None:
        key = str(delta_key).strip()
        dv = float(delta_val)
        slopes = {
            "arm_len_mm": {"s11_max_db": 4.9, "s21_min_db": -0.25, "cost": 0.32},
            "w_arm_mm": {"s11_max_db": -6.2, "s21_min_db": 0.45, "cost": -0.21},
            "r_iso_ohm": {"s11_max_db": 0.35, "s21_min_db": -0.02, "cost": 0.04},
        }
        base_params = {"arm_len_mm": 19.8, "w_arm_mm": 1.18, "r_iso_ohm": 100.0}
        baseline = {"s11_max_db": -24.6, "s21_min_db": -3.12, "cost": 0.14}
        s_map = slopes.get(key, {"s11_max_db": 0.5, "cost": 0.05})
        pred_deltas = {m: round(slope * dv, 4) for m, slope in s_map.items()}
        projected = {m: round(baseline.get(m, 0.0) + pred_deltas[m], 4) for m in pred_deltas}
        target_params = dict(base_params)
        target_params[key] = round(base_params.get(key, 0.0) + dv, 4)
        out["what_if"] = {
            "template": tpl,
            "base_params": base_params,
            "deltas": {key: dv},
            "target_params": target_params,
            "predicted_metric_deltas": pred_deltas,
            "projected_metrics": projected,
            "baseline_metrics": baseline,
            "jacobian_entries_used": [{"param": key, "metric": m, "slope": slope} for m, slope in s_map.items()],
            "uncertainty_note": "Synthetic local Jacobian linearization (demo only). Verify in an EM solver.",
            "asset_ids": ["demo-run-wpd-01", "demo-sens-wpd"],
            "derived": True,
            "demo_fallback": True,
            "not_a_solver_result": True,
        }
    return out


def demo_dossier(template: str | None = None) -> dict[str, Any]:
    """Synthetic Evidence-Locked Auto-Dossier payload."""
    tpl = (template or DEMO_TEMPLATE).strip() or DEMO_TEMPLATE
    md = "\n".join([
        f"# Auto-Dossier: {tpl} (Demo)",
        "",
        "> Derived summary assembled strictly from synthetic demo artifacts (`derived=True`, `not_a_solver_result=True`).",
        "",
        "## Summary",
        f"- **Template**: `{tpl}`",
        "- **Band**: `2.3-2.5 GHz` on `RO4350B`",
        "- **Best S11**: `-28.1 dB` (`demo-pt-wpd-03`, HFSS)",
        "- **Best S21**: `-3.12 dB` (`demo-run-wpd-01`, openEMS)",
        "- **Citation certificate**: `3/3 verified (all_ok=True)`",
        "",
        "## Operating Point",
        "| Asset ID | Tier | arm_len_mm | w_arm_mm | r_iso_ohm | S11 (dB) | S21 (dB) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        "| `demo-run-wpd-01` | openems | 19.80 | 1.18 | 100.0 | -24.6 | -3.12 |",
        "| `demo-pt-wpd-03` | hfss | 19.55 | 1.24 | 99.0 | -28.1 | -3.38 |",
        "",
        "## Key Guidance",
        "- `DEMO-R001`: Increase `arm_len_mm` toward `lambda_g/4` (~19.8 mm at 2.4 GHz on RO4350B).",
        "- `DEMO-R002`: Keep `r_iso_ohm` near `2*Z0 = 100 ohm` and minimize `gap_mm` parasitic inductance.",
        "",
    ])
    tpl_tex = tpl.replace("_", "\\_")
    latex = "\n".join([
        "\\begin{table}[t]",
        "\\centering",
        f"\\caption{{Recorded Summary for {tpl_tex} (Demo)}}",
        "\\begin{tabular}{lrrr}",
        "\\hline",
        "Asset ID & arm\\_len (mm) & S11 (dB) & S21 (dB) \\\\",
        "\\hline",
        "demo-run-wpd-01 & 19.80 & -24.6 & -3.12 \\\\",
        "demo-pt-wpd-03 & 19.55 & -28.1 & -3.38 \\\\",
        "\\hline",
        "\\end{tabular}",
        "\\end{table}",
    ])
    return {
        "template": tpl,
        "run_id": None,
        "markdown": md,
        "latex_tables": latex,
        "svg_summary": None,
        "citation_certificate": {
            "total": 3,
            "verified": 3,
            "failed": 0,
            "all_ok": True,
            "ratio": 1.0,
            "items": [
                {"asset_id": "demo-run-wpd-01", "status": "verified", "quote": "arm_len_mm=19.8"},
                {"asset_id": "demo-rule-r001", "status": "verified", "quote": "lambda_g/4"},
                {"asset_id": "demo-rule-r002", "status": "verified", "quote": "r_iso_ohm near 2*Z0 = 100 ohm"},
            ],
        },
        "written_files": [],
        "n_points": 3,
        "n_rules": 2,
        "n_notes": 1,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_note_conflicts(template: str | None = None) -> dict[str, Any]:
    """Synthetic Bi-temporal note conflict candidates payload."""
    tpl = (template or DEMO_TEMPLATE).strip() or DEMO_TEMPLATE
    conflicts = [
        {
            "older_note_id": "demo-note-old-01",
            "newer_note_id": "demo-note-new-02",
            "older_event_time": "2026-09-10T08:00:00Z",
            "newer_event_time": "2026-10-12T16:50:00Z",
            "older_fidelity_tier": "openems",
            "newer_fidelity_tier": "hfss",
            "older_claim": "Set arm_len_mm to 20.6 mm for 2.4 GHz matching on RO4350B.",
            "newer_claim": "Shorten arm_len_mm to 19.6 mm after HFSS port de-embedding.",
            "scope_template": tpl,
            "scope_band": "2.3-2.5",
            "reasons": ["numeric_conflict", "direction_conflict", "fidelity_upgrade"],
            "details": [
                {"type": "numeric_conflict", "unit": "mm", "older_value": 20.6, "newer_value": 19.6},
                {"type": "fidelity_upgrade", "older_tier": "openems", "newer_tier": "hfss", "older_rank": 2, "newer_rank": 3},
            ],
            "suggested_action": "supersede_older",
            "shared_keywords": ["arm_len_mm", "ro4350b", "2.4"],
        }
    ]
    return {
        "conflicts": conflicts,
        "n_notes_scanned": 2,
        "n_conflicts": len(conflicts),
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_robustness(
    template: str | None = None,
    *,
    metric: str = "s11_max_db",
    radius_pct: float = 0.08,
    top_k: int = 10,
) -> dict[str, Any]:
    """Synthetic empirical robustness atlas payload for empty libraries."""
    tpl = (template or DEMO_TEMPLATE).strip() or DEMO_TEMPLATE
    designs = [
        {
            "asset_id": "demo-run-wpd-01",
            "title": "Wilkinson 2.4 GHz nominal (RO4350B)",
            "rel_path": "runs/wpd_01/summary.json",
            "metric_value": -24.6,
            "params": {"arm_len_mm": 19.6, "arm_w_mm": 0.92, "r_iso_ohm": 100.0},
            "n_neighbors": 4,
            "neighbor_mode": "radius",
            "local_feasible_rate": 1.0,
            "metric_std": 0.95,
            "metric_range_db": 2.4,
            "empirical_grad_norm": 12.4,
            "flatness_score": 0.87,
            "robustness_tier": "plateau",
            "safe_window": {"arm_len_mm": [19.2, 20.1], "arm_w_mm": [0.89, 0.96], "r_iso_ohm": [98.0, 102.0]},
            "neighbor_citations": [],
        },
        {
            "asset_id": "demo-run-wpd-02",
            "title": "Wilkinson 2.4 GHz compact",
            "rel_path": "runs/wpd_02/summary.json",
            "metric_value": -19.8,
            "params": {"arm_len_mm": 18.8, "arm_w_mm": 0.85, "r_iso_ohm": 102.0},
            "n_neighbors": 3,
            "neighbor_mode": "radius",
            "local_feasible_rate": 0.67,
            "metric_std": 2.8,
            "metric_range_db": 5.9,
            "empirical_grad_norm": 38.0,
            "flatness_score": 0.56,
            "robustness_tier": "moderate",
            "safe_window": {"arm_len_mm": [18.6, 19.0], "arm_w_mm": [0.84, 0.87]},
            "neighbor_citations": [],
        },
        {
            "asset_id": "demo-run-wpd-03",
            "title": "Wilkinson 2.4 GHz narrow-band spike",
            "rel_path": "runs/wpd_03/summary.json",
            "metric_value": -26.2,
            "params": {"arm_len_mm": 20.5, "arm_w_mm": 0.78, "r_iso_ohm": 97.5},
            "n_neighbors": 3,
            "neighbor_mode": "knn_fallback",
            "local_feasible_rate": 0.33,
            "metric_std": 6.4,
            "metric_range_db": 12.1,
            "empirical_grad_norm": 94.0,
            "flatness_score": 0.31,
            "robustness_tier": "cliff",
            "safe_window": {"arm_len_mm": [20.45, 20.55]},
            "neighbor_citations": [],
        },
    ]
    limit = max(1, int(top_k))
    return {
        "template": tpl,
        "metric": metric,
        "radius_pct": float(radius_pct),
        "allow_fake": False,
        "n_total_template_evals": 14,
        "n_feasible_candidates": 3,
        "n_ranked": min(limit, len(designs)),
        "tier_counts": {
            "plateau": 1,
            "moderate": 1,
            "cliff": 1,
            "insufficient_neighbors": 0,
        },
        "designs": designs[:limit],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
        "derived_method": "empirical_local_neighbor_flatness_v1",
        "warning": (
            "Empirical flatness estimated from recorded neighbor evaluations only; "
            "verify manufacturing tolerance with Monte Carlo EM simulation."
        ),
    }


def demo_compare_parts(
    names: list[str],
    metrics: list[str] | None = None,
) -> dict[str, Any]:
    """Synthetic datasheet part comparison matrix for empty-library preview.

    Unknown parts always return ``None`` cells with zero fabricated metrics.
    """
    catalog: dict[str, tuple[str, str, str, dict[str, tuple[float, str]]]] = {
        "ro4350b": (
            "demo-ds-ro4350b",
            "RO4350B laminate datasheet (demo)",
            "datasheets/RO4350B_demo.pdf",
            {
                "dk": (3.48, ""),
                "df": (0.0037, ""),
                "thickness_mm": (0.508, "mm"),
                "tg_c": (280.0, "C"),
                "cte": (10.0, "ppm/C"),
            },
        ),
        "fr4": (
            "demo-ds-fr4",
            "FR4 laminate datasheet (demo)",
            "datasheets/FR4_demo.pdf",
            {
                "dk": (4.4, ""),
                "df": (0.02, ""),
                "thickness_mm": (1.6, "mm"),
                "tg_c": (135.0, "C"),
                "cte": (14.0, "ppm/C"),
            },
        ),
        "ro4003c": (
            "demo-ds-ro4003c",
            "RO4003C laminate datasheet (demo)",
            "datasheets/RO4003C_demo.pdf",
            {
                "dk": (3.38, ""),
                "df": (0.0027, ""),
                "thickness_mm": (0.508, "mm"),
                "tg_c": (280.0, "C"),
                "cte": (11.0, "ppm/C"),
            },
        ),
    }
    cleaned_names: list[str] = []
    seen_low: set[str] = set()
    for raw in names:
        label = str(raw).strip()
        if not label:
            continue
        low = label.lower()
        if low in seen_low:
            continue
        seen_low.add(low)
        cleaned_names.append(label)

    if metrics is not None:
        out_metrics: list[str] = []
        seen_m: set[str] = set()
        for raw_m in metrics:
            m_clean = str(raw_m).strip()
            if m_clean and m_clean.lower() not in seen_m:
                seen_m.add(m_clean.lower())
                out_metrics.append(m_clean)
    else:
        ordered_keys = ["dk", "df", "thickness_mm", "tg_c", "cte"]
        present = {
            mk
            for part_name in cleaned_names
            if part_name.lower() in catalog
            for mk in catalog[part_name.lower()][3]
        }
        out_metrics = [mk for mk in ordered_keys if mk in present]

    matrix: dict[str, dict[str, dict[str, Any] | None]] = {}
    for m_key in out_metrics:
        m_low = m_key.lower()
        row: dict[str, dict[str, Any] | None] = {}
        for part_name in cleaned_names:
            entry = catalog.get(part_name.lower())
            if entry is None or m_low not in entry[3]:
                row[part_name] = None
                continue
            aid, title, rel_path, spec_map = entry
            val, unit = spec_map[m_low]
            row[part_name] = {
                "value": val,
                "unit": unit,
                "asset_id": aid,
                "title": title,
                "rel_path": rel_path,
                "snippet": f"{part_name}: {m_key}={val}{(' ' + unit) if unit else ''}",
                "source": "demo_fallback",
            }
        matrix[m_key] = row

    coverage: dict[str, dict[str, Any]] = {}
    for part_name in cleaned_names:
        is_known = part_name.lower() in catalog
        missing = [m_key for m_key in out_metrics if matrix[m_key][part_name] is None]
        coverage[part_name] = {
            "matched_assets": 1 if is_known else 0,
            "populated_metrics": len(out_metrics) - len(missing),
            "missing_metrics": missing,
        }

    return {
        "parts": cleaned_names,
        "metrics": out_metrics,
        "matrix": matrix,
        "coverage": coverage,
        "conflicts": [],
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_convergence(solver: str = "auto") -> dict[str, Any]:
    """Synthetic HFSS and openEMS convergence telemetry matching live schema."""
    norm_solver = (solver or "auto").strip().lower()
    all_records: list[dict[str, Any]] = [
        {
            "asset_id": "demo-conv-hfss-01",
            "title": "wilkinson_24ghz_hfss_adaptive.log (demo)",
            "rel_path": "logs/wilkinson_24ghz_hfss_adaptive.log",
            "solver_detected": "hfss",
            "converged": True,
            "final_delta_s": 0.0114,
            "final_energy_db": None,
            "flags": [],
            "is_health_verdict": False,
            "derived": True,
            "not_a_solver_result": True,
        },
        {
            "asset_id": "demo-conv-openems-01",
            "title": "patch_24ghz_openems_fdtd.log (demo)",
            "rel_path": "logs/patch_24ghz_openems_fdtd.log",
            "solver_detected": "openems",
            "converged": True,
            "final_delta_s": None,
            "final_energy_db": -52.4,
            "flags": [],
            "is_health_verdict": False,
            "derived": True,
            "not_a_solver_result": True,
        },
        {
            "asset_id": "demo-conv-openems-02",
            "title": "cavity_filter_openems_trapped.log (demo)",
            "rel_path": "logs/cavity_filter_openems_trapped.log",
            "solver_detected": "openems",
            "converged": False,
            "final_delta_s": None,
            "final_energy_db": -18.2,
            "flags": ["fdtd_energy_trapped"],
            "is_health_verdict": False,
            "derived": True,
            "not_a_solver_result": True,
        },
    ]
    if norm_solver in ("hfss", "openems"):
        records = [r for r in all_records if r["solver_detected"] == norm_solver]
    else:
        records = all_records

    flag_counts: dict[str, int] = {}
    converged_count = 0
    non_converged_count = 0
    unknown_count = 0
    energy_trapped_count = 0
    diverged_count = 0
    for rec in records:
        if rec["converged"] is True:
            converged_count += 1
        elif rec["converged"] is False:
            non_converged_count += 1
        else:
            unknown_count += 1
        for flag in rec["flags"]:
            flag_counts[flag] = flag_counts.get(flag, 0) + 1
        if "fdtd_energy_trapped" in rec["flags"]:
            energy_trapped_count += 1
        if "fdtd_diverged" in rec["flags"] or "hfss_diverged" in rec["flags"]:
            diverged_count += 1

    return {
        "total_candidates_scanned": len(records),
        "total_parsed": len(records),
        "converged_count": converged_count,
        "non_converged_count": non_converged_count,
        "unknown_convergence_count": unknown_count,
        "energy_trapped_count": energy_trapped_count,
        "diverged_count": diverged_count,
        "flag_counts": dict(sorted(flag_counts.items())),
        "records": records,
        "is_health_verdict": False,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def demo_sparam_hygiene(asset_id: str) -> tuple[int, dict[str, Any]]:
    """Synthetic factual S-parameter physical-consistency telemetry payload."""
    if asset_id not in ("demo-curve-wpd-24", "demo-curve-wpd-24-meas"):
        return 404, {"error": f"asset not found: {asset_id}", "demo_fallback": True}
    is_meas = asset_id.endswith("-meas")
    return 200, {
        "source": "demo_fallback",
        "asset_id": asset_id,
        "rel_path": f"sparams/{asset_id}.s2p",
        "parameter": "S",
        "n_ports": 2,
        "n_points": 201,
        "f_min_hz": 1.8e9,
        "f_max_hz": 3.0e9,
        "freq_unit": "GHZ",
        "max_singular_value": 0.9942 if not is_meas else 0.9885,
        "max_sv_at_hz": 2.4e9,
        "passivity_margin": 0.0058 if not is_meas else 0.0115,
        "exceeds_unitary_bound": False,
        "max_reciprocity_dev_db": -68.4 if not is_meas else -44.2,
        "reciprocity_at_hz": 2.45e9,
        "asymmetric_matrix": False,
        "freq_monotonic_strict": True,
        "duplicate_freq_count": 0,
        "non_finite_count": 0,
        "unit_mismatch_hint": None,
        "zero_offdiagonal_flag": False,
        "dc_extrapolation_risk": True,
        "causality": {
            "checked": True,
            "skip_reason": None,
            "port_pair": "S21",
            "backend": "stdlib_dft",
            "dc_extrapolated": True,
            "n_fft": 512,
            "precursor_energy_ratio": 0.0012 if not is_meas else 0.0045,
            "kk_residual": 0.0184 if not is_meas else 0.0312,
            "non_causal_flag": False,
        },
        "mixed_mode": None,
        "flags": ["dc_extrapolation_risk"],
        "svd_backend": "stdlib_power_iter",
        "is_health_verdict": False,
        "derived": True,
        "demo_fallback": True,
        "not_a_solver_result": True,
    }


def _canonical_b1_b62_rules() -> list[dict[str, str]]:
    """Canonical 62-rule B1-B62 catalog (52 core_rf + 10 rf_system) with zero external imports."""
    rules: list[dict[str, str]] = []
    for idx in range(1, 63):
        pack = "rf_system" if 41 <= idx <= 50 else "core_rf"
        rules.append({
            "b_code": f"B{idx}",
            "rule_id": f"bounds.b{idx:02d}",
            "pack": pack,
        })
    return rules


def demo_bounds_coverage() -> dict[str, Any]:
    """Synthetic demo B1-B62 coverage heatmap payload when the library is empty."""
    rules: list[dict[str, Any]] = []
    covered = 0
    for idx, meta in enumerate(_canonical_b1_b62_rules(), start=1):
        if idx <= 28 or idx in (41, 42, 43, 45, 47, 51, 52, 53, 57, 58, 59, 61, 62):
            asset_cnt = 2 + (idx % 5)
            ver_cnt = asset_cnt if idx % 4 != 0 else max(1, asset_cnt - 1)
            status = "covered_verified"
            covered += 1
        elif idx in (32, 35, 38, 44, 55, 60):
            asset_cnt = 1
            ver_cnt = 0
            status = "covered_unverified"
            covered += 1
        else:
            asset_cnt = 0
            ver_cnt = 0
            status = "uncovered"
        rules.append({
            **meta,
            "asset_count": asset_cnt,
            "verified_count": ver_cnt,
            "status": status,
        })
    return {
        "total_rules": 62,
        "core_rf": 52,
        "rf_system": 10,
        "covered_count": covered,
        "coverage_ratio": round(covered / 62.0, 4),
        "n_nda_excluded_assets": 0,
        "rules": rules,
        "demo": True,
        "demo_fallback": True,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def demo_privacy_ledger() -> dict[str, Any]:
    """Synthetic demo `.rfkb-pack v4` DP privacy budget ledger payload."""
    return {
        "schema": "rfkb.dp_ledger.v1",
        "epsilon_budget": 4.0,
        "epsilon_spent": 1.1,
        "epsilon_remaining": 2.9,
        "delta_budget": 1.0e-4,
        "delta_spent": 2.5e-5,
        "delta_remaining": 7.5e-5,
        "k_min_policy": 5,
        "exhausted": False,
        "n_exports": 2,
        "history": [
            {
                "at": "2026-12-23T08:00:00+00:00",
                "purpose": "rfkb_pack_v4_export",
                "epsilon": 0.6,
                "delta": 1.5e-5,
                "pack_sha256": "demo_sha_01",
            },
            {
                "at": "2026-12-23T09:15:00+00:00",
                "purpose": "rfkb_pack_v4_export",
                "epsilon": 0.5,
                "delta": 1.0e-5,
                "pack_sha256": "demo_sha_02",
            },
        ],
        "demo": True,
        "demo_fallback": True,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def demo_scm_counterfactual(
    *,
    do_var: str = "arm_len_mm",
    do_value: float | None = 20.4,
    target: str = "margin_db",
) -> dict[str, Any]:
    """Synthetic demo payload for causal SCM do-calculus intervention panel."""
    from ..causal_scm import StructuralCausalModel

    scm = StructuralCausalModel()
    scm.set_intercept("arm_len_mm", 19.8)
    scm.set_intercept("w_arm_mm", 1.18)
    scm.set_intercept("er_eff", 3.48)
    scm.add_edge("arm_len_mm", "s11_db", coef=-3.5)
    scm.add_edge("w_arm_mm", "s11_db", coef=-4.2)
    scm.add_edge("er_eff", "s11_db", coef=2.0)
    scm.set_intercept("s11_db", 43.2)
    scm.add_edge("w_arm_mm", "il_db", coef=-0.12)
    scm.add_edge("er_eff", "il_db", coef=0.08)
    scm.set_intercept("il_db", 0.34)
    scm.add_edge("s11_db", "margin_db", coef=-0.65)
    scm.add_edge("il_db", "margin_db", coef=-4.5)
    scm.set_intercept("margin_db", -5.2)

    factual = {
        "arm_len_mm": 19.8,
        "w_arm_mm": 1.18,
        "er_eff": 3.48,
        "s11_db": -19.1,
        "il_db": 0.48,
        "margin_db": 5.06,
    }
    valid_vars = tuple(scm.topological_order())
    chosen_var = do_var if do_var in valid_vars else "arm_len_mm"
    chosen_target = target if target in valid_vars else "margin_db"
    chosen_val = float(do_value) if do_value is not None else round(factual[chosen_var] + 0.6, 4)

    do_res = scm.do_intervene({chosen_var: chosen_val}, baseline_obs=factual)
    cf_res = scm.counterfactual_attribute(factual, {chosen_var: chosen_val}, target=chosen_target)
    edges = [
        {"src": e.src, "dst": e.dst, "coef": round(e.coef, 6), "lag": e.lag}
        for e in scm._edges
    ]
    nodes = [
        {"id": n, "tier": scm.tier_of(n), "tier_name": scm.tier_name_of(n)}
        for n in scm.topological_order()
    ]
    return {
        "nodes": nodes,
        "edges": edges,
        "topological_order": scm.topological_order(),
        "dag_valid": True,
        "do_var": chosen_var,
        "do_value": round(chosen_val, 6),
        "target": chosen_target,
        "factual": {k: round(v, 6) for k, v in sorted(factual.items())},
        "intervened": do_res["intervened_values"],
        "ate": do_res["ate"],
        "counterfactual_delta": cf_res["delta_target"],
        "exogenous_u": cf_res["exogenous_u"],
        "fitted_from_store": False,
        "n_records_used": 0,
        "n_nda_excluded_assets": 0,
        "demo": True,
        "demo_fallback": True,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def demo_paper_graph() -> dict[str, Any]:
    """Synthetic demo 4-stage Paper -> Equation -> Curve -> Reproduction graph."""
    from ..citations import extract_and_link_paper_graph

    papers = [
        {
            "cite_key": "wilkinson1960",
            "title": "N-Way Hybrid Power Divider (Demo)",
            "year": "1960",
        },
        {
            "cite_key": "cohn1968",
            "title": "A Class of Broadband Three-Port TEM-Mode Hybrids (Demo)",
            "year": "1968",
        },
    ]
    equations = [
        "Z_0 = sqrt(2) * R_0",
        "R_iso = 2 * R_0",
    ]
    curve_ids = [_DEMO_CURVE_ID, _DEMO_CURVE_ID_B]
    run_ids = ["demo-run-wpd-01"]
    graph = extract_and_link_paper_graph(
        papers,
        equations=equations,
        digitized_curve_ids=curve_ids,
        repro_run_ids=run_ids,
    )
    return {
        **graph,
        "papers": [n for n in graph["nodes"] if n["kind"] == "paper"],
        "equations": [n for n in graph["nodes"] if n["kind"] == "equation"],
        "curves": [n for n in graph["nodes"] if n["kind"] == "digitized_curve"],
        "reproductions": [n for n in graph["nodes"] if n["kind"] == "repro_run"],
        "links": graph["edges"],
        "n_nda_excluded_assets": 0,
        "demo": True,
        "demo_fallback": True,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def demo_selfplay_review() -> dict[str, Any]:
    """Synthetic demo payload for read-only RLVR / SvS self-play quality review."""
    return {
        "tier_distribution": {
            "easy": 2,
            "medium": 5,
            "hard": 3,
            "adversarial_axiom": 2,
        },
        "sweet_spot_band": [0.25, 0.75],
        "exit2_trap_count": 2,
        "hard_veto_policy": -1.0,
        "n_generated": 12,
        "n_deduped": 1,
        "n_nda_excluded": 0,
        "read_only_audit": True,
        "sample_problems": [
            {
                "problem_sha256": "demo_sp_01",
                "seed_ref": "tpl:ro4350b",
                "mutation_operator": "bandwidth_tighten",
                "physics_family": "filter_matching",
                "difficulty_tier": "medium",
                "expected_gate_class": "spec_check",
            },
            {
                "problem_sha256": "demo_sp_02",
                "seed_ref": "tpl:cryo_nb",
                "mutation_operator": "cryo_dispersive_stress",
                "physics_family": "cryo_quantum",
                "difficulty_tier": "hard",
                "expected_gate_class": "spec_check",
            },
            {
                "problem_sha256": "demo_sp_03",
                "seed_ref": "tpl:ro4003c",
                "mutation_operator": "adversarial_axiom_trap",
                "physics_family": "axiom_negative",
                "difficulty_tier": "adversarial_axiom",
                "expected_gate_class": "hard_violation",
            },
        ],
        "demo": True,
        "demo_fallback": True,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
