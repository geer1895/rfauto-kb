"""Wave W10 (Q2 Kickoff) contract tests for rfauto-kb 1.8.0 (Contract C-180KB-1).

Covers:
1. Two-stage MUVERA retrieval (`MuveraTwoStageIndex`): FDE coarse recall ->
   exact ColBERT MaxSim rerank on 512 synthetic multi-vector docs (high
   Recall@10 >= 0.90, Stage-2 rerank pruning < total, NDA exclusion).
2. X-parameter (`.xnp`) and Load-Pull ingestion & Smith chart contour queries
   (`xparam_loadpull.py`): optimum `Gamma_opt/Z_opt`, constant PAE/Pout contour
   envelopes, NDA root isolation, honest derived flags.
3. Physics-constrained temporal SCM (`causal_scm.py`): rejects same-timestep
   reverse-physics edges and cycles, permits lagged `t -> t+1` edges, exact
   `do_intervene` ATE, and 3-step Pearl `counterfactual_attribute` (holding `u`).
4. Version 1.8.0, SCHEMA_VERSION 14, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (56 == 56 == 56), zero-optional-dep import isolation.
"""

from __future__ import annotations

import math
import random
import sys
import tomllib
from pathlib import Path

import pytest

from design_kb import __version__, mcp_content, orchestrator
from design_kb import causal_scm as cscm
from design_kb import muvera as mv
from design_kb import xparam_loadpull as xplp
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _rand_unit(rng: random.Random, dim: int) -> list[float]:
    v = [rng.gauss(0.0, 1.0) for _ in range(dim)]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def test_w10_version_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w10_muvera_two_stage_maxsim_recall_and_nda() -> None:
    rng = random.Random(2026)
    dim = 12
    n_tok = 8
    n_docs = 512
    cfg = mv.MUVERAConfig(d=dim, k_sim=3, num_repetitions=4, seed=42)
    idx = mv.MuveraTwoStageIndex(cfg)

    # Plant 12 close cluster docs + 500 random background docs + 1 NDA exact twin.
    query_toks = [_rand_unit(rng, dim) for _ in range(n_tok)]
    docs: list[tuple[str, list[list[float]]]] = []
    for i in range(n_docs):
        if i < 12:
            toks = [
                [qt[j] + rng.gauss(0.0, 0.08 + 0.01 * i) for j in range(dim)]
                for qt in query_toks
            ]
        else:
            toks = [_rand_unit(rng, dim) for _ in range(n_tok)]
        docs.append((f"d_{i:04d}", toks))
        idx.add(f"d_{i:04d}", toks, nda=False)
    # Exact twin flagged NDA must NEVER appear in results.
    idx.add("d_secret_nda", query_toks, nda=True)

    # Ground truth brute-force exact MaxSim over non-NDA docs.
    gt = sorted(
        ((mv.maxsim_score(query_toks, toks), did) for did, toks in docs),
        key=lambda p: (-p[0], p[1]),
    )[:10]
    gt_ids = {did for _s, did in gt}

    res = idx.search(query_toks, top_k=10, stage1_k=64)
    assert res["n_total"] == n_docs + 1
    assert res["n_nda_excluded"] == 1
    assert res["n_exact_reranked"] == 64
    assert res["derived"] is True
    assert res["not_a_solver_result"] is True
    assert res["is_health_verdict"] is False
    got_ids = {r["doc_id"] for r in res["results"]}
    assert "d_secret_nda" not in got_ids
    recall = len(gt_ids & got_ids) / 10.0
    assert recall >= 0.90, f"expected Recall@10 >= 0.90, got {recall}"

    # Verify waveform slicing helper produces L2-normalized patch tokens.
    patches = mv.slice_waveform_multivectors([math.sin(i * 0.2) for i in range(32)], window=8, stride=4)
    assert len(patches) >= 5
    for p in patches:
        assert abs(math.sqrt(sum(x * x for x in p)) - 1.0) < 1e-9


def test_w10_xparam_loadpull_ingest_and_contours(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "xplp.sqlite3")
    xnp_text = """
    ! Synthetic X-parameter summary
    VAR nPorts(int) = 2
    VAR Vds(real) = 28.0
    BEGIN XParamData
    % freq_hz X_F_1_1 X_F_2_1
    3.5e9 0.12 2.45
    7.0e9 0.04 0.32
    END
    """
    rx = xplp.ingest_xparam_or_loadpull(store, xnp_text, rel_path="pa.xnp", nda=False)
    assert rx["ok"] is True and rx["format"] == "xnp" and rx["n_items"] == 2

    lp_csv = "\n".join([
        "gamma_re,gamma_im,pae_pct,pout_dbm,gain_db",
        "0.20,0.10,64.5,41.2,15.5",
        "0.25,0.05,61.0,40.8,15.0",
        "0.15,0.15,58.0,40.5,14.8",
        "0.00,0.00,52.0,39.0,13.5",
    ])
    rlp = xplp.ingest_xparam_or_loadpull(store, lp_csv, rel_path="pa_lp.csv", nda=False)
    assert rlp["ok"] is True and rlp["format"] == "loadpull" and rlp["n_items"] == 4

    # NDA Load-Pull point with fake higher PAE must be excluded!
    lp_nda = "gamma_re,gamma_im,pae_pct,pout_dbm\n0.90,0.00,99.9,50.0\n"
    xplp.ingest_xparam_or_loadpull(store, lp_nda, root_name="secret", rel_path="nda_lp.csv", nda=True)

    rep = xplp.query_loadpull_contours(store, metric="pae_pct", levels=(60.0, 55.0, 50.0), z0_ohm=50.0)
    assert rep["n_points"] == 4
    assert rep["n_nda_excluded_assets"] == 1
    assert rep["optimum"]["peak_value"] == 64.5
    assert rep["optimum"]["z_opt_r_ohm"] > 50.0
    assert rep["contours"][0]["level"] == 60.0 and rep["contours"][0]["n_points"] == 2
    assert rep["contours"][1]["level"] == 55.0 and rep["contours"][1]["n_points"] == 3
    assert rep["derived"] is True and rep["not_a_solver_result"] is True and rep["is_health_verdict"] is False
    store.close()


def test_w10_causal_scm_dag_do_and_counterfactual(tmp_path: Path) -> None:
    scm = cscm.StructuralCausalModel()
    scm.set_intercept("width_mm", 1.0)
    scm.set_intercept("s11_max_db", -10.0)
    scm.set_intercept("margin_db", 0.0)
    scm.add_edge("width_mm", "s11_max_db", coef=-5.0, lag=0)
    scm.add_edge("s11_max_db", "margin_db", coef=-1.0, lag=0)

    # Reverse-physics edge at lag=0 MUST be rejected!
    with pytest.raises(ValueError, match="reverse_physics_edge"):
        scm.add_edge("margin_db", "width_mm", coef=0.1, lag=0)

    # Cross-timestep lagged optimization feedback (t -> t+1) IS allowed!
    scm.add_edge("margin_db", "width_mm", coef=0.1, lag=1)

    # Same-timestep cycle between equal-tier variables MUST be rejected!
    scm.add_edge("s11_max_db", "il_db", coef=0.2, lag=0)
    with pytest.raises(ValueError, match="cycle_detected"):
        scm.add_edge("il_db", "s11_max_db", coef=0.2, lag=0)

    # Do-calculus intervention: do(width_mm = 2.0) vs baseline width_mm = 1.0
    do_rep = scm.do_intervene({"width_mm": 2.0}, baseline_obs={"width_mm": 1.0, "s11_max_db": -15.0, "margin_db": 15.0})
    assert abs(do_rep["ate"]["s11_max_db"] - (-5.0)) < 1e-6
    assert abs(do_rep["ate"]["margin_db"] - 5.0) < 1e-6
    assert do_rep["derived"] is True and do_rep["is_health_verdict"] is False

    # 3-step Pearl counterfactual holding exogenous noise u fixed!
    obs = {"width_mm": 1.2, "s11_max_db": -14.0, "margin_db": 16.0}  # u_s11 = +2.0, u_margin = +2.0
    cf = scm.counterfactual_attribute(obs, {"width_mm": 2.2}, target="margin_db")
    # Increasing width by +1.0 shifts s11 by -5.0 -> margin by +5.0 while keeping u=+2.0 intact!
    assert abs(cf["exogenous_u"]["s11_max_db"] - 2.0) < 1e-6
    assert abs(cf["delta_target"] - 5.0) < 1e-6
    assert abs(cf["counterfactual_target"] - 21.0) < 1e-6

    # Fit from non-NDA store assets (smoke check).
    store = Store.open(tmp_path / "scm.sqlite3")
    fit_rep = scm.fit_from_store(store)
    assert fit_rep["ok"] is True and fit_rep["derived"] is True
    store.close()


def test_w10_zero_optional_deps_import_isolation() -> None:
    for mod in (
        "design_kb.muvera",
        "design_kb.xparam_loadpull",
        "design_kb.causal_scm",
    ):
        __import__(mod)
    assert "rfauto" not in sys.modules
