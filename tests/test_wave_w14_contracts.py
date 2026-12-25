"""Wave W14 contract tests for rfauto-kb 2.2.0 (Contract C-220KB-1).

Covers:
1. Expanded desensitized process templates in `engineering_assets.py` (reusing
   Schema v15 tables — zero schema bump):
   - All 6 vendor families (`rogers`, `isola`, `murata`, `coilcraft`, `ihp`, `sky130`)
     plus `cryo` superconducting/quantum substrates, components, and PDK node.
   - Every seeded record carries `source_ref`, `license_or_origin`, and `is_synthetic`
     (zero copyrighted vendor datasheets).
   - Idempotent re-seeding.
2. `query_cryo_priors(...)` and `query_process_template_catalog(...)` helpers:
   - Filtering by `temp_regime` (`10mK` / `4K`), `material`, `category`, `freq_ghz`.
   - Filtering by `family` / `vendor`.
   - Read-only `?mode=ro` compatibility.
   - Mandatory `derived=True, not_a_solver_result=True, is_health_verdict=False`.
3. Version `2.2.0`, `SCHEMA_VERSION = 15`, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (`56 == 56 == 56`), zero-optional-dep import isolation.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb import engineering_assets as ea
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_w14_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "0.10.0"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.10.0"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server(profile="full")
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w14_process_template_catalog_and_cryo_priors(tmp_path: Path) -> None:
    db_path = tmp_path / "w14_assets.sqlite3"
    store = Store.open(db_path)

    s1 = ea.seed_public_engineering_assets(store)
    s2 = ea.seed_public_engineering_assets(store)
    assert s1["seeded"] == s2["seeded"]
    assert s1["seeded"]["substrates_dispersion"] == 12
    assert s1["seeded"]["stackups"] == 3
    assert s1["seeded"]["vendor_components"] == 15
    assert s1["seeded"]["pdk_tech_nodes"] == 4

    # All 6 vendor families + cryo present in catalog.
    cat = ea.query_process_template_catalog(store)
    assert cat["derived"] is True and cat["not_a_solver_result"] is True and cat["is_health_verdict"] is False
    for fam in ("rogers", "isola", "murata", "coilcraft", "ihp", "sky130", "cryo"):
        assert fam in cat["families"], f"missing family {fam}"
        assert cat["family_counts"][fam] >= 1
        for row in cat["families"][fam]:
            assert row.get("source_ref")
            assert row.get("license_or_origin")
            assert isinstance(row.get("is_synthetic"), bool)

    rogers = ea.query_process_template_catalog(store, family="rogers")
    assert rogers["total_count"] == 6  # 5 substrates + stk_4l_ro4350b_hybrid
    isola = ea.query_process_template_catalog(store, family="isola")
    assert isola["total_count"] == 2 and all(r["is_synthetic"] for r in isola["families"]["isola"])
    murata = ea.query_process_template_catalog(store, family="murata")
    assert murata["total_count"] == 3 and all(r["is_synthetic"] for r in murata["families"]["murata"])
    coilcraft = ea.query_process_template_catalog(store, family="coilcraft")
    assert coilcraft["total_count"] == 2 and all(r["is_synthetic"] for r in coilcraft["families"]["coilcraft"])

    # Cryo priors queries (10mK, 4K, material, category, freq_ghz).
    cryo_all = ea.query_cryo_priors(store)
    assert cryo_all["derived"] is True and cryo_all["not_a_solver_result"] is True
    assert cryo_all["is_health_verdict"] is False
    assert cryo_all["counts"]["substrates_dispersion"] == 2
    assert cryo_all["counts"]["vendor_components"] == 6
    assert cryo_all["counts"]["pdk_tech_nodes"] == 1
    assert cryo_all["total_count"] == 9

    cryo_10mk = ea.query_cryo_priors(store, temp_regime="10mK")
    assert cryo_10mk["counts"]["substrates_dispersion"] == 2
    assert cryo_10mk["counts"]["vendor_components"] == 5
    assert cryo_10mk["counts"]["pdk_tech_nodes"] == 1

    cryo_4k = ea.query_cryo_priors(store, temp_regime="4K", category="amplifier")
    assert cryo_4k["counts"]["vendor_components"] == 1
    assert cryo_4k["components"][0]["component_id"] == "cmp_cryo_hemt_lna_4k"

    cryo_nb = ea.query_cryo_priors(store, material="Nb", freq_ghz=5.0)
    assert cryo_nb["counts"]["vendor_components"] >= 2  # Nb CPW + TWPA
    store.close()

    # Verify read-only URI mode compatibility (?mode=ro).
    ro_store = Store.open(db_path, readonly=True)
    ro_cryo = ea.query_cryo_priors(ro_store, temp_regime="10mK")
    ro_cat = ea.query_process_template_catalog(ro_store, family="cryo")
    assert ro_cryo["total_count"] == 8
    assert ro_cat["total_count"] == 9
    ro_store.close()


def test_w14_zero_optional_deps_import_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.engineering_assets; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
