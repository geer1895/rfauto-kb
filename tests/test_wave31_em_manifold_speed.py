"""Tests for Wave 31B em_manifold vectorization, backfill speedup, and analytics extra."""

from __future__ import annotations

import ast
import json
import math
import sys
import time
import tomllib
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from design_kb.em_manifold import (
    MANIFOLD_DIMS,
    _score_candidates_numpy,
    _score_candidates_python,
    search_em_manifold,
)
from design_kb.store import Store

_NOW = "2026-12-21T00:00:00+00:00"
_STDLIB_NAMES = set(sys.stdlib_module_names)
_ROOT = Path(__file__).resolve().parents[1]


def _seed_root_and_file(store: Store, file_id: str, rel_path: str) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, added_at) VALUES (?, ?, ?, ?)",
        ("root_1", "synth", "/synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (file_id, "root_1", rel_path, Path(rel_path).name, ".json", 64, 1, "ok", _NOW),
    )


def _insert_row(
    store: Store,
    *,
    file_id: str,
    rel_path: str,
    asset_id: str,
    kind: str = "design_point",
    title: str = "",
    ordinal: int = 0,
    fields_raw: str = "{}",
    template: str = "",
    run_id: str = "",
    band: str = "",
    substrate: str = "RO4350B",
    er: float | None = None,
    h_mm: float | None = None,
    f_min_ghz: float | None = None,
    f_max_ghz: float | None = None,
    s11_min_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    s21_ripple_db: float | None = None,
    fidelity_tier: str = "hfss",
    solver: str = "hfss",
    n_ports: int | None = 2,
    params: dict[str, object] | None = None,
    dimensionless: dict[str, object] | None = None,
    wf: dict[str, object] | None = None,
    with_facet: bool = True,
) -> None:
    _seed_root_and_file(store, file_id, rel_path)
    store.conn.execute(
        "INSERT OR IGNORE INTO assets "
        "(asset_id, kind, title, text, fields_json, tags_json, level, method, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (asset_id, kind, title or asset_id, "", fields_raw, "[]", 2, "synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, ?)",
        (file_id, asset_id, ordinal),
    )
    if with_facet:
        store.conn.execute(
            "INSERT INTO design_facets ("
            "asset_id, kind, template, run_id, band, substrate, er, h_mm, "
            "f_min_ghz, f_max_ghz, s11_min_db, s21_min_db, s21_max_db, s21_ripple_db, "
            "feasible, solver, fidelity_tier, status, contract_verified, n_ports, "
            "params_json, dimensionless_json, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                asset_id,
                kind,
                template,
                run_id,
                band,
                substrate,
                er,
                h_mm,
                f_min_ghz,
                f_max_ghz,
                s11_min_db,
                s21_min_db,
                s21_max_db,
                s21_ripple_db,
                1,
                solver,
                fidelity_tier,
                "PASS",
                1,
                n_ports,
                json.dumps(params or {}),
                json.dumps(dimensionless or {}),
                _NOW,
            ),
        )
    if wf is not None:
        store.conn.execute(
            "INSERT INTO waveform_features ("
            "asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
            "s21_min_db, s21_ripple_db, gd_ripple_ns, n_ports, features_json, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                asset_id,
                wf.get("f_res_ghz"),
                wf.get("s11_min_db"),
                wf.get("fbw_10db_pct"),
                wf.get("q_loaded"),
                wf.get("s21_min_db"),
                wf.get("s21_ripple_db"),
                wf.get("gd_ripple_ns"),
                wf.get("n_ports", n_ports),
                json.dumps(wf.get("features", {})),
                _NOW,
            ),
        )


def _assert_results_parity(a: dict[str, object], b: dict[str, object]) -> None:
    for key in (
        "n_candidates_scanned",
        "n_template_backfilled",
        "target_vector",
        "exclude_template",
        "min_shared_dims",
        "allow_fake",
        "require_template",
        "derived",
        "not_a_solver_result",
    ):
        assert a[key] == b[key], f"mismatch on {key}: {a[key]!r} != {b[key]!r}"

    analogs_a = a["analogs"]
    analogs_b = b["analogs"]
    assert isinstance(analogs_a, list) and isinstance(analogs_b, list)
    assert len(analogs_a) == len(analogs_b)
    for item_a, item_b in zip(analogs_a, analogs_b, strict=True):
        for k in (
            "asset_id",
            "template",
            "band",
            "substrate",
            "solver",
            "shared_dims",
            "rel_path",
            "title",
            "linked_rules",
        ):
            assert item_a[k] == item_b[k], f"mismatch on analog {item_a['asset_id']} key {k}"
        assert math.isclose(item_a["distance"], item_b["distance"], abs_tol=1e-6)
        assert math.isclose(item_a["similarity"], item_b["similarity"], abs_tol=1e-6)
        assert set(item_a["vector"].keys()) == set(item_b["vector"].keys())
        for dim, val in item_a["vector"].items():
            assert math.isclose(val, item_b["vector"][dim], abs_tol=1e-6)
        assert item_a.get("shape_invariants") == item_b.get("shape_invariants")


def test_numpy_vs_python_parity_and_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store.open(tmp_path / "parity.sqlite")
    try:
        # Rule linked to hairpin_bpf
        _seed_root_and_file(store, "f_rule", "rules/hairpin.md")
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, text, tags_json, level, method, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("rule_1", "rule", "Hairpin guide", "hairpin_bpf q_loaded rule", '["hairpin_bpf"]', 2, "synth", _NOW),
        )
        store.conn.execute(
            "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, ?)",
            ("f_rule", "rule_1", 0),
        )

        # Two exact ties to verify asset_id tie-breaking (tie_a before tie_b)
        for aid in ("tie_b", "tie_a"):
            _insert_row(
                store,
                file_id=f"f_{aid}",
                rel_path=f"runs/{aid}.json",
                asset_id=aid,
                template="hairpin_bpf",
                band="2.4-2.6 GHz",
                er=3.55,
                h_mm=0.508,
                params={"arm_len_mm": 12.0},
                wf={
                    "f_res_ghz": 2.5,
                    "fbw_10db_pct": 5.0,
                    "q_loaded": 20.0,
                    "s11_min_db": -20.0,
                    "s21_min_db": -1.2,
                    "s21_ripple_db": 0.35,
                    "gd_ripple_ns": 0.2,
                    "features": {"transmission_zeros_ghz": [2.2, 2.8]},
                },
            )

        # Backfill via shared file_id from sibling asset (no facet) with fields_json
        _insert_row(
            store,
            file_id="f_sib_fj",
            rel_path="sib/case.json",
            asset_id="sib_a_src",
            ordinal=0,
            with_facet=False,
            fields_raw=json.dumps({"verdict_record": {"template": "siw_filter"}}),
        )
        _insert_row(
            store,
            file_id="f_sib_fj",
            rel_path="sib/case.json",
            asset_id="sib_b_dst",
            ordinal=1,
            template="",
            fields_raw=json.dumps({"template": False}),  # falsy; must NOT resolve to "False"
            er=3.55,
            f_min_ghz=2.4,
            f_max_ghz=2.6,
            wf={"fbw_10db_pct": 4.9, "q_loaded": 20.5, "s11_min_db": -19.5},
        )

        # Backfill via run_id sibling design_facets
        _insert_row(
            store,
            file_id="f_run_src",
            rel_path="r1/src.json",
            asset_id="r1_src",
            template="ms_ring_patch",
            run_id="run_x",
            er=3.55,
        )
        _insert_row(
            store,
            file_id="f_run_dst",
            rel_path="r1/dst.json",
            asset_id="r1_dst",
            template="",
            run_id="run_x",
            er=3.55,
            f_min_ghz=2.4,
            f_max_ghz=2.6,
            wf={"fbw_10db_pct": 5.0, "q_loaded": 20.0, "s11_min_db": -21.0},
        )

        # Own fields_json fallback: malformed JSON, falsy 0, valid campaign
        _insert_row(
            store,
            file_id="f_bad_json",
            rel_path="bad/x.json",
            asset_id="bad_json_dp",
            template="",
            fields_raw="{malformed",
            er=3.55,
            wf={"fbw_10db_pct": 5.1, "q_loaded": 19.0},
        )
        _insert_row(
            store,
            file_id="f_zero",
            rel_path="zero/x.json",
            asset_id="zero_tpl_dp",
            template="",
            fields_raw=json.dumps({"template": 0, "campaign": "hairpin_calib"}),
            er=3.55,
            wf={"fbw_10db_pct": 5.2, "q_loaded": 18.5},
        )

        # Fake row (should be excluded unless allow_fake=True)
        _insert_row(
            store,
            file_id="f_fake",
            rel_path="fake/x.json",
            asset_id="fake_dp",
            template="coupled_line",
            fidelity_tier="fake",
            solver="fake",
            er=3.55,
            wf={"fbw_10db_pct": 5.0, "q_loaded": 20.0, "s11_min_db": -20.0},
        )

        # Sparse row with only 1 dim (rejected when min_shared_dims=2)
        _insert_row(
            store,
            file_id="f_sparse",
            rel_path="sparse/x.json",
            asset_id="sparse_dp",
            template="stub_filter",
            er=3.55,
            n_ports=None,
        )

        store.conn.commit()

        target = {
            "f_center_ghz": 2.5,
            "er": 3.55,
            "fbw_10db_pct": 5.0,
            "q_loaded": 20.0,
            "s11_min_db": -20.0,
            "gd_ripple_ns": 0.2,
        }

        for req_tpl in (False, True):
            for allow_fake in (False, True):
                for excl in (None, "ms_ring_patch"):
                    res_np = search_em_manifold(
                        store,
                        target_features=target,
                        exclude_template=excl,
                        top_k=10,
                        min_shared_dims=2,
                        allow_fake=allow_fake,
                        require_template=req_tpl,
                    )
                    with monkeypatch.context() as mp:
                        mp.setitem(sys.modules, "numpy", None)
                        res_py = search_em_manifold(
                            store,
                            target_features=target,
                            exclude_template=excl,
                            top_k=10,
                            min_shared_dims=2,
                            allow_fake=allow_fake,
                            require_template=req_tpl,
                        )
                    _assert_results_parity(res_np, res_py)

                    # Also verify json1-disabled fallback matches
                    with patch("design_kb.em_manifold._has_json1", return_value=False):
                        res_no_j1 = search_em_manifold(
                            store,
                            target_features=target,
                            exclude_template=excl,
                            top_k=10,
                            min_shared_dims=2,
                            allow_fake=allow_fake,
                            require_template=req_tpl,
                        )
                    _assert_results_parity(res_np, res_no_j1)

        # Spot-check semantic expectations
        res = search_em_manifold(
            store,
            target_features=target,
            exclude_template="ms_ring_patch",
            require_template=True,
            allow_fake=False,
        )
        ids = [a["asset_id"] for a in res["analogs"]]
        assert ids[0] == "tie_a" and ids[1] == "tie_b"
        assert "r1_dst" not in ids
        assert "fake_dp" not in ids
        assert "bad_json_dp" not in ids
        assert "sparse_dp" not in ids
        by_id = {a["asset_id"]: a for a in res["analogs"]}
        assert by_id["sib_b_dst"]["template"] == "siw_filter"
        assert by_id["zero_tpl_dp"]["template"] == "hairpin_calib"
        assert by_id["tie_a"]["shape_invariants"]["derived"] is True
        assert by_id["tie_a"]["shape_invariants"]["tz_count"] == 2
        assert by_id["tie_a"]["linked_rules"][0]["asset_id"] == "rule_1"
    finally:
        store.close()


def test_unsorted_ids_tie_breaking_parity() -> None:
    nan = float("nan")
    target = {"er": 3.5, "fbw_10db_pct": 5.0, "q_loaded": 20.0}
    vectors = [
        (nan, 5.0, 20.0, nan, 3.5, nan, nan, nan, nan),
        (nan, 5.0, 20.0, nan, 3.5, nan, nan, nan, nan),
        (nan, 5.0, 20.0, nan, 3.5, nan, nan, nan, nan),
        (nan, 5.0, 20.0, nan, nan, nan, nan, nan, nan),
    ]
    cand_ids = ["id_c", "id_a", "id_b", "id_sparse"]
    top_np = _score_candidates_numpy(np, target, vectors, cand_ids, min_dims=2, limit=2, ids_sorted=False)
    top_py = _score_candidates_python(target, vectors, cand_ids, min_dims=2, limit=2)
    assert [x[0] for x in top_np] == [x[0] for x in top_py] == [1, 2]
    for a, b in zip(top_np, top_py, strict=True):
        assert math.isclose(a[1], b[1], abs_tol=1e-9)
        assert math.isclose(a[2], b[2], abs_tol=1e-9)


def test_synthetic_2000_row_speed_and_sanity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store.open(tmp_path / "perf2k.sqlite")
    try:
        templates = ("hairpin_bpf", "siw_filter", "ms_ring_patch", "coupled_line", "")
        _seed_root_and_file(store, "dense_file", "runs/dense_sweep.csv")
        for i in range(2000):
            tpl = templates[i % len(templates)]
            # Put 200 empty-template rows into one shared file to exercise sibling lookup without O(k^2).
            if tpl == "" and i < 1000:
                fid = "dense_file"
                rel = "runs/dense_sweep.csv"
                ord_ = i
            else:
                fid = f"f_{i}"
                rel = f"runs/case_{i:04d}.json"
                ord_ = 0
            er = 2.2 + (i % 8) * 0.5
            q = 10.0 + (i % 40) * 0.8
            fbw = 2.0 + (i % 25) * 0.4
            fields_raw = (
                json.dumps({"verdict_record": {"template": "backfilled_tpl"}})
                if (tpl == "" and i % 10 == 4 and i >= 1000)
                else "{}"
            )
            _insert_row(
                store,
                file_id=fid,
                rel_path=rel,
                asset_id=f"a_{i:04d}",
                ordinal=ord_,
                template=tpl,
                fields_raw=fields_raw,
                er=er,
                h_mm=0.508,
                f_min_ghz=2.0,
                f_max_ghz=3.0,
                s11_min_db=-10.0 - (i % 20),
                s21_min_db=-0.5 - (i % 5) * 0.3,
                wf={
                    "f_res_ghz": 2.5,
                    "fbw_10db_pct": fbw,
                    "q_loaded": q,
                    "s11_min_db": -12.0 - (i % 15),
                    "s21_min_db": -0.8 - (i % 4) * 0.2,
                    "gd_ripple_ns": 0.05 + (i % 10) * 0.02,
                },
            )
        store.conn.commit()

        target = {
            "f_center_ghz": 2.5,
            "er": 3.7,
            "fbw_10db_pct": 5.2,
            "q_loaded": 22.0,
            "s11_min_db": -19.0,
            "gd_ripple_ns": 0.11,
        }
        t0 = time.perf_counter()
        res_np = search_em_manifold(
            store,
            target_features=target,
            exclude_template="siw_filter",
            top_k=10,
            min_shared_dims=3,
            require_template=True,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert res_np["derived"] is True
        assert res_np["not_a_solver_result"] is True
        assert len(res_np["analogs"]) == 10
        assert res_np["n_candidates_scanned"] > 0
        assert res_np["n_index_total"] > 1000
        assert all(a["template"] and a["template"] != "siw_filter" for a in res_np["analogs"])
        dists = [a["distance"] for a in res_np["analogs"]]
        assert dists == sorted(dists)
        assert all(set(a["vector"].keys()) <= set(MANIFOLD_DIMS) for a in res_np["analogs"])
        assert dt_ms < 500.0, f"unexpectedly slow 2k manifold search: {dt_ms:.1f} ms"

        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "numpy", None)
            res_py = search_em_manifold(
                store,
                target_features=target,
                exclude_template="siw_filter",
                top_k=10,
                min_shared_dims=3,
                require_template=True,
            )
        _assert_results_parity(res_np, res_py)
    finally:
        store.close()


def test_pure_core_safety_and_pyproject_analytics_extra() -> None:
    src = (_ROOT / "src" / "design_kb" / "em_manifold.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in _STDLIB_NAMES
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            assert (node.module or "").split(".")[0] in _STDLIB_NAMES

    parsed = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    assert parsed["project"]["dependencies"] == ["typer>=0.12", "pyyaml>=6.0"]
    assert parsed["project"]["optional-dependencies"]["analytics"] == ["duckdb>=1.0"]
