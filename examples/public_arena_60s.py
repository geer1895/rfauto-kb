"""60-second reproducible cold-start vs KB-warm-start demo on synthetic RF data.

Uses only ``design_kb`` core dependencies and creates everything inside a temporary
directory (zero private data, zero writes to any existing library or repo file).

Run from the repository root::

    python examples/public_arena_60s.py
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft
from design_kb.family_exchange import build_solver_hints, build_spec_targets
from design_kb.plugins import rfauto_kb_prior
from design_kb.store import Store


def _seed_synthetic_library(home: Path, root_dir: Path) -> None:
    root_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(home / "dkb.sqlite3")
    try:
        drafts = [
            AssetDraft(
                kind="design_run",
                title=f"synthetic wilkinson run {idx}",
                locator=f"run_{idx}",
                text=f"wilkinson power divider 2.4GHz cost: {cost}",
                fields={
                    "run_id": f"synth_run_{idx}",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "helm",
                    "real_solver": True,
                    "band_ghz": [2.3, 2.5],
                    "substrate": "synthetic_ro4350b",
                    "active_plugins": ["fast_sparse_waveport"],
                    "seed_anchors_hz": [2.3e9, 2.4e9, 2.5e9],
                    "verdict": "PASS",
                    "cost": cost,
                    "params": {"arm_len_mm": arm_len, "gap_mm": gap_mm},
                    "outcome": {"s11_db_max_in_band": s11, "s21_db_min_in_band": s21},
                    "bounds": {
                        "arm_len_mm": {"low": 16.0, "high": 25.0},
                        "gap_mm": {"low": 0.2, "high": 1.0},
                    },
                },
            )
            for idx, (arm_len, gap_mm, cost, s11, s21) in enumerate(
                [
                    (18.6, 0.42, 0.28, -23.5, -3.25),
                    (19.2, 0.48, 0.19, -26.1, -3.18),
                    (20.1, 0.55, 0.37, -21.0, -3.32),
                    (21.4, 0.62, 0.54, -18.4, -3.45),
                ],
                start=1,
            )
        ]
        store.replace_assets(
            "synthetic_arena",
            drafts,
            content_sha256="synth0",
            connector_id="rfauto_helm",
            connector_version="1",
        )
        store.commit()
    finally:
        store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="synth", path=root_dir)]).save()


def run_demo() -> dict[str, object]:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="rfauto_kb_arena_") as tmp:
        base = Path(tmp)
        home = base / "demo_lib"
        root_dir = base / "demo_root"
        _seed_synthetic_library(home, root_dir)

        cold = rfauto_kb_prior.query_priors(
            {"template": "wilkinson_power_divider"}
        )
        warm = rfauto_kb_prior.query_priors(
            {
                "dkb_home": str(home),
                "template": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "n_diverse_seeds": 2,
            }
        )
        store = Store.open(home / "dkb.sqlite3")
        try:
            hints = build_solver_hints(store, "wilkinson_power_divider")
            targets = build_spec_targets(store, "wilkinson_power_divider")
        finally:
            store.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    cold_bounds = cold["recorded_bounds"]
    warm_bounds = warm["recorded_bounds"]
    return {
        "arena": "public_arena_60s",
        "synthetic_only": True,
        "elapsed_ms": elapsed_ms,
        "cold_start": {
            "skipped": cold["skipped"],
            "n_bounds": len(cold_bounds),
            "n_seeds": len(cold["diverse_seeds"]),
        },
        "kb_warm_start": {
            "skipped": warm["skipped"],
            "n_bounds": len(warm_bounds),
            "recorded_bounds": warm_bounds,
            "n_seeds": len(warm["diverse_seeds"]),
            "has_pibo_prior": warm["pibo_prior_density"] is not None,
        },
        "solver_hints": hints,
        "spec_targets": targets,
    }


def main() -> None:
    print(json.dumps(run_demo(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
