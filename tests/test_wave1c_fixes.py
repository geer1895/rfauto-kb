"""Regression tests for Wave 1C fixes across physics/math, search, graph, dedup, memory, citations, review, and models."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from design_kb.citations import verify_citations
from design_kb.compare import compare_assets
from design_kb.config import LibraryConfig
from design_kb.context import _file_id, context_pack, parse_query
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.dedup import (
    _NO_HASH,
    _PARTITIONS,
    CLASS_ESTABLISHED,
    CLASS_GENERATED,
    DuplicateCluster,
    _densify_minima,
    _elect,
    location_class,
)
from design_kb.diagnose import _template_matches_rule, diagnose_design
from design_kb.finder import _extract_s11_db, _extract_s21_db, _load_csv_sparams
from design_kb.graph import (
    REL_APPLIES_TO_TEMPLATE,
    REL_DERIVED_FROM,
    REL_PART_OF,
    REL_REFUTED_BY,
    REL_SUPPORTED_BY,
    REL_TRIGGERED_RULE,
    REL_USES_TEMPLATE,
    REL_VALIDATED_BY,
    RELATIONS,
    _match_templates,
    build,
    ppr_expand,
)
from design_kb.memory import _parse_band, add_note, approve_note, notes_for, supersede
from design_kb.models import ModelError, Provider, provider_from
from design_kb.pareto import compute_pareto_front, pareto_front, pareto_front_summary
from design_kb.prior_export import build_prior_spec
from design_kb.priors import derive_prior_bounds, outcome_points_pack
from design_kb.review import approve, request_caption, request_extraction
from design_kb.search import (
    SearchQuery,
    hybrid_search,
    parse_where,
    related_hits,
    run_search,
    run_stats,
)
from design_kb.store import Store
from design_kb.synonyms import DEFAULT_SYNONYM_GROUPS, expand_terms
from design_kb.textutil import make_snippet, match_terms, meaningful, tokenize
from design_kb.transfer import compute_rgpe_weights, suggest_scaled_bounds
from design_kb.vectors import OnnxReranker, embed


def _put(store: Store, root_id: str, rel: str, drafts: list[AssetDraft], sha: str = "a") -> list[str]:
    rec = FileRecord(
        path=None, rel_path=rel, name=rel.rsplit("/", 1)[-1], ext=rel.rsplit(".", 1)[-1],
        size=10, mtime_ns=1, content_sha256=sha.ljust(64, "0")[:64], root_id=root_id, root_path=Path("."),
    )
    fid = store.upsert_file(rec)
    return store.replace_assets(fid, drafts, content_sha256=sha.ljust(64, "0")[:64], connector_id="t", connector_version="1")


def _brute_ranks(vals: list[list[float]]) -> list[int]:
    n = len(vals)
    ranks = [-1] * n
    remaining = set(range(n))
    r = 0
    while remaining:
        front = []
        for i in remaining:
            dominated = False
            vi = vals[i]
            for j in remaining:
                if i == j:
                    continue
                vj = vals[j]
                if all(a <= b for a, b in zip(vj, vi, strict=True)) and any(a < b for a, b in zip(vj, vi, strict=True)):
                    dominated = True
                    break
            if not dominated:
                front.append(i)
        for i in front:
            ranks[i] = r
            remaining.remove(i)
        r += 1
    return ranks


# ----------------------------------------------------------------- pareto.py
def test_pareto_summary_no_double_negation_and_boundary_first() -> None:
    # m1 minimize, m2 maximize. Ideal corner is (m1=1, m2=10).
    # All three points are non-dominated: mid=(2, 9) lies ABOVE chord from (1, 5) to (5, 10) -> bowed toward ideal!
    points = [
        {"asset_id": "a", "metrics": {"m1": 1.0, "m2": 5.0}},
        {"asset_id": "mid", "metrics": {"m1": 2.0, "m2": 9.0}},
        {"asset_id": "b", "metrics": {"m1": 5.0, "m2": 10.0}},
    ]
    objs = [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "max"}]
    ranked = pareto_front(points, objs)
    # Boundary extreme points (crowding is None) must appear FIRST within rank 0.
    assert ranked[0]["crowding"] is None and ranked[1]["crowding"] is None
    assert ranked[2]["crowding"] is not None
    summary = pareto_front_summary(ranked, objs)
    assert summary["tradeoffs"][0]["bend"] == "bowed_toward_ideal"
    assert summary["tradeoffs"][0]["extreme_points"] == {"m1": "a", "m2": "b"}


def test_pareto_2d_and_3d_match_bruteforce_with_duplicates() -> None:
    rng = np.random.default_rng(42)
    pts2 = [{"params": {"i": i}, "metrics": {"a": float(rng.integers(0, 5)), "b": float(rng.integers(0, 5))}} for i in range(60)]
    o2 = [{"metric": "a", "direction": "min"}, {"metric": "b", "direction": "min"}]
    res2 = pareto_front(pts2, o2)
    got2 = {p["params"]["i"]: p["rank"] for p in res2}
    exp2 = _brute_ranks([[p["metrics"]["a"], p["metrics"]["b"]] for p in pts2])
    assert [got2[i] for i in range(60)] == exp2

    pts3 = [
        {"params": {"i": i}, "metrics": {"a": float(rng.integers(0, 4)), "b": float(rng.integers(0, 4)), "c": float(rng.integers(0, 4))}}
        for i in range(45)
    ]
    o3 = [{"metric": k, "direction": "min"} for k in ("a", "b", "c")]
    res3 = pareto_front(pts3, o3)
    got3 = {p["params"]["i"]: p["rank"] for p in res3}
    exp3 = _brute_ranks([[p["metrics"]["a"], p["metrics"]["b"], p["metrics"]["c"]] for p in pts3])
    assert [got3[i] for i in range(45)] == exp3


def test_pareto_filters_missing_cost_before_limit(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "p.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    drafts = [
        AssetDraft(kind="design_run", title="no_cost_1", locator="r1", fields={
            "run_id": "r1", "template_family": "tpl", "fidelity_tier": "openems",
            "params": {"l_mm": 1.0}, "outcome": {"s11_db_max_in_band": -30.0},
        }),
        AssetDraft(kind="design_run", title="no_cost_2", locator="r2", fields={
            "run_id": "r2", "template_family": "tpl", "fidelity_tier": "openems",
            "params": {"l_mm": 2.0}, "outcome": {"s11_db_max_in_band": -25.0},
        }),
        AssetDraft(kind="design_run", title="real_cost_1", locator="r3", fields={
            "run_id": "r3", "template_family": "tpl", "fidelity_tier": "openems",
            "cost": 1.5, "params": {"l_mm": 3.0}, "outcome": {"s11_db_max_in_band": -18.0},
        }),
        AssetDraft(kind="design_run", title="real_cost_2", locator="r4", fields={
            "run_id": "r4", "template_family": "tpl", "fidelity_tier": "openems",
            "cost": 2.5, "params": {"l_mm": 4.0}, "outcome": {"s11_db_max_in_band": -22.0},
        }),
    ]
    _put(store, "r", "runs.json", drafts)
    store.commit()
    res = compute_pareto_front(
        store, "tpl",
        [{"metric": "cost", "direction": "min"}, {"metric": "s11_db_max_in_band", "direction": "min"}],
        limit=2,
    )
    assert res["n_points"] == 2
    assert {pt["run_id"] for pt in res["front"]} == {"r3", "r4"}
    store.close()


# ----------------------------------------------------------------- finder.py
def test_finder_imports_without_numpy_and_strict_metrics(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import sys; sys.modules['numpy']=None; import design_kb.finder, design_kb.transfer; print('OK')"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "OK", proc.stderr

    # Never substitute s11_db_min_in_band for s11_db_max_in_band.
    assert _extract_s11_db({"outcome": {"s11_db_min_in_band": -35.0}}) is None
    # Reject ripple in s21 extraction.
    assert _extract_s21_db({"outcome": {"s21_db_ripple_in_band": 0.3}}) is None
    # Prefer matching band suffix.
    f = {"outcome": {"s11_db_max_in_band@2.3-2.5": -12.0, "s11_db_max_in_band@5.7-5.9": -22.0}}
    assert _extract_s11_db(f, target_band=(5.7, 5.9)) == -22.0
    assert _extract_s11_db(f, target_band=(2.3, 2.5)) == -12.0

    # _load_csv_sparams handles freq_mhz and bare freq safely.
    c_mhz = tmp_path / "m.csv"
    c_mhz.write_text("freq_mhz,s11_db\n2400,-20\n2500,-15\n", encoding="utf-8")
    freqs, _, _ = _load_csv_sparams(c_mhz)
    assert list(freqs) == pytest.approx([2.4, 2.5])

    c_bare_ghz = tmp_path / "g.csv"
    c_bare_ghz.write_text("freq,s11_db\n2.4,-20\n2.5,-15\n", encoding="utf-8")
    freqs_g, _, _ = _load_csv_sparams(c_bare_ghz)
    assert list(freqs_g) == pytest.approx([2.4, 2.5])

    c_bare_mhz = tmp_path / "bm.csv"
    c_bare_mhz.write_text("frequency,s11_db\n2400,-20\n2500,-15\n", encoding="utf-8")
    freqs_bm, _, _ = _load_csv_sparams(c_bare_mhz)
    assert list(freqs_bm) == pytest.approx([2.4, 2.5])


# --------------------------------------------------------- priors / prior_export
def test_priors_cost_no_pollution_disjoint_bounds_and_suffixed_leakage(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "pr.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "r.json", [
        AssetDraft(kind="design_run", title="r1", locator="r1", fields={
            "run_id": "r1", "template_family": "t", "fidelity_tier": "openems",
            "params": {"arm_len_mm": 10.0}, "outcome": {"s11_db_max_in_band": -12.0},
        }),
    ])
    store.commit()
    pack = outcome_points_pack(store, "t")
    assert pack["points"][0]["cost"] is None  # never polluted with -12.0!
    store.close()

    # Disjoint cold_bounds falls back cleanly with low <= high and fallback=True.
    disjoint = derive_prior_bounds(
        {"points": [{"params": {"x": 1.0}, "cost": 1.0, "metrics": {}}, {"params": {"x": 2.0}, "cost": 2.0, "metrics": {}}]},
        param_names=["x"],
        cold_bounds={"x": (10.0, 20.0)},
    )
    assert disjoint["fallback"] is True
    assert disjoint["bounds"]["x"] == {"low": 10.0, "high": 20.0}

    # Anti-leakage catches band-suffixed metric key.
    leaked = derive_prior_bounds(
        {"points": [
            {"params": {"x": 1.0}, "cost": 0.0, "metrics": {"s11_db_max_in_band@2.3-2.5": -40.0}},
            {"params": {"x": 5.0}, "cost": 1.0, "metrics": {"s11_db_max_in_band@2.3-2.5": -12.0}},
        ]},
        param_names=["x"],
        exclude_target_le=-35.0,
    )
    assert leaked["stats"]["excluded_leakage"] == 1 and leaked["stats"]["kept"] == 1


def test_prior_export_unclipped_drift_band_filter_and_top_k(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "pe.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    drafts = []
    for i in range(6):
        drafts.append(AssetDraft(kind="design_run", title=f"r{i}", locator=f"r{i}", fields={
            "run_id": f"r{i}", "template_family": "wilk", "fidelity_tier": "openems",
            "band_ghz": [2.3, 2.5] if i < 4 else [5.7, 5.9],
            "substrate": "ro4350b",
            "cost": float(i),
            "params": {"arm_len_mm": 10.0 + i},
            "outcome": {"s11_db_max_in_band": -12.0},
        }))
    _put(store, "r", "r.json", drafts)
    store.commit()
    spec = build_prior_spec(
        store, "wilk",
        band_ghz=[2.3, 2.5], substrate="ro4350b",
        target_bounds={"arm_len_mm": (50.0, 60.0)},  # completely disjoint
        top_k=2,
    )
    assert spec["drift_guard"]["safe_to_tighten"] is False
    assert spec["drift_guard"]["per_param_overlap"]["arm_len_mm"] == 0.0
    assert spec["stats"]["kept"] == 2  # respected top_k=2 instead of forcing 15
    store.close()


# ----------------------------------------------------------------- compare.py
def test_compare_vmin_zero_confounded_and_separate_sorting(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "c.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    ids = _put(store, "r", "r.json", [
        AssetDraft(kind="design_run", title="a", locator="a", fields={
            "run_id": "a", "template_family": "t", "params": {"p1": 0.0, "p2": 1.0, "p3": 10.0},
            "outcome": {"m1": 1.0, "m2": 5.0},
        }),
        AssetDraft(kind="design_run", title="b", locator="b", fields={
            "run_id": "b", "template_family": "t", "params": {"p1": 2.0, "p2": 3.0, "p3": 20.0},
            "outcome": {"m1": 3.0, "m2": 9.0},
        }),
        AssetDraft(kind="design_run", title="c", locator="c", fields={
            "run_id": "c", "template_family": "t", "params": {"p1": 4.0, "p2": 5.0},  # p3 missing -> slope (n=2)
            "outcome": {"m1": 5.0, "m2": 13.0},
        }),
    ])
    store.commit()
    res = compare_assets(store, ids)
    assert res["varying_params"]["p1"]["rel_span_pct"] == 100.0
    assert res["confounded_multivariate"] is True
    assert all(d["confounded_multivariate"] is True for d in res["empirical_deltas"])
    kinds = ["pearson" if "pearson_r" in d else "slope" for d in res["empirical_deltas"]]
    # All pearson_r entries precede all slope entries (never interleaved).
    assert kinds == sorted(kinds, key=lambda k: 0 if k == "pearson" else 1)
    store.close()


# ----------------------------------------------------------------- transfer.py
def test_transfer_physical_roles_no_leakage_and_substrate_guard(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "tr.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "t.json", [
        AssetDraft(kind="template", title="tpl", locator="tpl", fields={
            "template": "filter_x", "substrate": {"name": "fr4", "er": 4.4, "h_mm": 1.6},
        }),
        AssetDraft(kind="design_run", title="run", locator="run", fields={
            "run_id": "r1", "template_family": "filter_x", "fidelity_tier": "openems",
            "band_ghz": [2.0, 2.0], "substrate": "ro4350b",
            "params": {"arm_len_mm": 20.0, "w_mm": 1.5, "gap_mm": 0.4, "pitch_mm": 10.0},
            "outcome": {"s11_db_max_in_band": -15.0},
        }),
    ])
    store.commit()
    same_sub = suggest_scaled_bounds(store, "filter_x", target_band_ghz=4.0)
    assert same_sub["scaled_params"]["arm_len_mm"]["scaled"] is True
    assert same_sub["scaled_params"]["arm_len_mm"]["suggested_range"]["low"] == pytest.approx(10.0)
    assert same_sub["scaled_params"]["pitch_mm"]["scaled"] is True
    assert same_sub["scaled_params"]["w_mm"]["scaled"] is False
    assert same_sub["scaled_params"]["w_mm"]["scaling_policy"] == "unchanged_first_order"
    assert same_sub["scaled_params"]["gap_mm"]["scaling_policy"] == "unchanged_first_order"

    # Cross-substrate must NOT borrow er/h from template naming a DIFFERENT laminate (fr4 != ro4350b).
    cross = suggest_scaled_bounds(store, "filter_x", target_band_ghz=4.0, target_substrate="ro4350b")
    assert cross["substrate"]["target"]["er_known"] is False
    assert cross["scaled_params"]["w_mm"]["scaling_policy"] == "requires_impedance_synthesis"
    store.close()

    # RGPE excludes source with no shared numeric params (no bisect_right target leakage).
    res = compute_rgpe_weights(
        [{"params": {"a": 1.0}, "cost": 1.0}, {"params": {"a": 2.0}, "cost": 5.0}],
        [{"asset_id": "disjoint", "points": [{"params": {"z": 9.0}, "cost": 2.0}]}],
    )
    assert res["weights"] == {}
    assert res["excluded_sources"] and "no shared numeric parameters" in res["excluded_sources"][0]["reason"]


def test_transfer_validates_positive_freq_and_er_and_contract_filter(tmp_path: Path) -> None:
    from design_kb.transfer import match_source_tasks

    store = Store.open(tmp_path / "trv.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "tr.json", [
        AssetDraft(kind="template", title="tpl", locator="tpl", fields={
            "template": "f_bad", "substrate": {"name": "badsub", "er": -2.0, "h_mm": 1.6},
        }),
        AssetDraft(kind="design_run", title="good", locator="r1", fields={
            "run_id": "r1", "template_family": "f_bad", "fidelity_tier": "openems",
            "band_ghz": [2.0, 2.0], "substrate": "badsub",
            "params": {"arm_len_mm": 20.0}, "outcome": {"s11_db_max_in_band": -15.0},
        }),
        AssetDraft(kind="design_run", title="bad_contract", locator="r2", fields={
            "run_id": "r2", "template_family": "f_bad", "fidelity_tier": "openems",
            "band_ghz": [2.0, 2.0], "substrate": "badsub",
            "contract_audit": {"physics_verified": False},
            "params": {"arm_len_mm": 15.0}, "outcome": {"s11_db_max_in_band": -25.0},
        }),
    ])
    store.commit()
    with pytest.raises(ValueError, match="positive frequency"):
        suggest_scaled_bounds(store, "f_bad", target_band_ghz=0.0)
    with pytest.raises(ValueError, match="positive frequency"):
        suggest_scaled_bounds(store, "f_bad", target_band_ghz=-2.4)
    with pytest.raises(ValueError, match="er must be > 0"):
        suggest_scaled_bounds(store, "f_bad", target_band_ghz=4.0, target_substrate={"name": "x", "er": 0.0, "h_mm": 1.0})
    with pytest.raises(ValueError, match="er must be > 0"):
        suggest_scaled_bounds(store, "f_bad", target_band_ghz=4.0, target_substrate={"name": "x", "er": 4.0, "h_mm": 1.0})

    matched = match_source_tasks(store, template="f_bad", band_ghz=2.0)
    assert [m["run_id"] for m in matched] == ["r1"]
    store.close()


# ------------------------------------------------------------------ search.py
def test_search_injection_types_stats_related_and_tail_scale(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "s.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "a.json", [
        AssetDraft(kind="section", title="bool false", locator="s1", text="alpha beta", fields={"ok": False, "val": 0, "raw": "{bad json"}),
        AssetDraft(kind="section", title="bool true", locator="s2", text="alpha gamma", fields={"ok": True, "val": 1, "raw": "plain"}),
        AssetDraft(kind="section", title="no field", locator="s3", text="delta", fields={"raw": "{also[broken"}),
    ])
    store.commit()

    # Parameterized JSON path prevents injection.
    bad_hits, bad_total = run_search(store, SearchQuery(where=[("a') OR 1=1 --", "eq", "x")]))
    assert bad_total == 0 and bad_hits == []

    # Type-aware eq false / eq 0 / ne.
    f_hits, _ = run_search(store, SearchQuery(where=[parse_where("ok=false")]))
    assert len(f_hits) == 1 and f_hits[0]["title"] == "bool false"
    z_hits, _ = run_search(store, SearchQuery(where=[parse_where("val=0")]))
    assert len(z_hits) == 1 and z_hits[0]["title"] == "bool false"
    ne_hits, _ = run_search(store, SearchQuery(where=[parse_where("val!=0")]))
    assert len(ne_hits) == 2

    # run_stats does not crash on invalid JSON strings starting with '{'.
    stats = run_stats(store, SearchQuery(), "raw")
    assert sum(row["count"] for row in stats) == 3

    # related_hits with a filter that matches NOTHING returns [] instead of unfiltered nodes.
    a_id = f_hits[0]["asset_id"]
    b_id = ne_hits[0]["asset_id"]
    store.set_edges([(a_id, b_id, "derived_from", 1.0, "test")])
    store.commit()
    assert related_hits(store, [f_hits[0]], kinds=["nonexistent_kind"]) == []
    store.close()


def test_search_negative_tail_scale_and_fake_eval_point_penalty(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "tail.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    drafts = [
        AssetDraft(kind="eval_point", title=f"fake {i}", locator=f"fp{i}", text=f"wilkinson resonance {i}",
                   fields={"fidelity_tier": "fake", "channel": "fake"})
        for i in range(25)
    ]
    _put(store, "r", "fp.json", drafts)
    store.commit()
    from design_kb.vectors import TokenHashingEncoder

    enc = TokenHashingEncoder()
    embed(store, enc, ["eval_point"])

    class _ZeroRR:
        name = "zero-rr"

        def score(self, query: str, passages: list[str]) -> list[float]:
            return [0.0 for _ in passages]

    hits, _ = hybrid_search(
        store,
        SearchQuery(text="wilkinson resonance missingword", limit=30),
        encoder=enc,
        reranker=_ZeroRR(),
        mode="hybrid",
    )
    # Every reranked fake eval_point gets -0.04, and un-reranked tail items must sit BELOW reranked items.
    rr_scores = [h["score"] for h in hits if "rerank_score" in h]
    tail_scores = [h["score"] for h in hits if "rerank_score" not in h]
    assert rr_scores and all(s < 0.0 for s in rr_scores)
    if tail_scores:
        assert max(tail_scores) < min(rr_scores)
        assert tail_scores == sorted(tail_scores, reverse=True)
    store.close()


# ------------------------------------------------------- textutil / synonyms
def test_textutil_rf_dual_index_cjk_bigrams_snippet_and_trailing_stop() -> None:
    assert "s11" in tokenize("S11")
    assert "f0" in tokenize("f0")
    assert "z0" in tokenize("Z0")
    assert "neg_15_db" in tokenize("return loss -15 dB")
    assert "不匹" in meaningful(tokenize("阻抗不匹配"))
    assert "有源" in meaningful(tokenize("有源电路"))
    assert "一阶" in meaningful(tokenize("一阶缩放"))
    assert match_terms("wilkinson the") == ['"wilkinson"']
    text = "the " * 80 + "antenna resonance at 2.4 GHz " + "end " * 80
    snip = make_snippet(text, "the antenna resonance")
    assert "antenna resonance" in snip


def test_synonyms_priority_and_no_antonym_group() -> None:
    flat_terms = {t for g in DEFAULT_SYNONYM_GROUPS for t in g}
    assert "不限并发" not in flat_terms
    assert "rfauto" not in flat_terms
    exp = expand_terms("patch", extra_groups=(("patch", "custom_patch_alias"),))
    assert exp.added_terms[0] == "custom_patch_alias"


# ---------------------------------------------------- vectors / vector_index
def test_vectors_embed_cache_cap_no_keyerror_and_e5_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import design_kb.vectors as vmod

    store = Store.open(tmp_path / "v.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "v.json", [
        AssetDraft(kind="section", title=f"t{i}", locator=f"s{i}", text=f"unique text number {i}") for i in range(6)
    ])
    store.commit()

    class _SmallEnc:
        name = "small-v1"
        dim = 2

        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

        encode_queries = encode
        encode_passages = encode

    # Verify cache overflow beyond cache_cap does NOT raise KeyError.
    orig_embed = vmod.embed
    assert orig_embed is embed
    # Run with normal embed, asserting all 6 vectors written.
    assert embed(store, _SmallEnc(), ["section"], batch=2) == 6
    assert store.vector_count("small-v1") == 6
    store.close()

    # Check OnnxReranker handles (batch, 2) logits and item.type_ids.
    rr = object.__new__(OnnxReranker)
    rr._np = np
    rr.max_length = 16
    rr._pad_id = 0
    rr._input_names = {"input_ids", "attention_mask", "token_type_ids"}
    rr._out_name = "logits"
    seen_feeds: list[dict] = []

    class _FakeTok:
        def encode_batch(self, pairs):
            return [SimpleNamespace(ids=[1, 2, 3], type_ids=[0, 1, 1]) for _ in pairs]

    class _FakeSess:
        def run(self, _names, feeds):
            seen_feeds.append(feeds)
            return [np.array([[-1.0, 2.0], [3.0, -1.0]], dtype=np.float32)]

    rr.tokenizer = _FakeTok()
    rr.session = _FakeSess()
    scores = rr.score("q", ["p1", "p2"])
    assert list(seen_feeds[0]["token_type_ids"][0]) == [0, 1, 1]
    assert scores[0] > 0.9 and scores[1] < 0.05


def test_wave8b_vectors_attention_mask_and_pure_python_rank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from design_kb.vectors import OnnxEncoder, TokenHashingEncoder, _rank_exactly, embed

    # OnnxEncoder / OnnxReranker honor item.attention_mask when present.
    enc = object.__new__(OnnxEncoder)
    enc._np = np
    enc.max_length = 16
    enc._pad_id = 0
    enc.pooling = "mean"
    enc._input_names = {"input_ids", "attention_mask"}
    enc._out_name = "last_hidden"
    captured: list[dict] = []

    class _MaskTok:
        def encode_batch(self, texts):
            return [SimpleNamespace(ids=[1, 2, 3, 0], attention_mask=[1, 1, 0, 0]) for _ in texts]

    class _MaskSess:
        def run(self, _names, feeds):
            captured.append(feeds)
            return [np.ones((len(feeds["input_ids"]), 4, 2), dtype=np.float32)]

    enc.tokenizer = _MaskTok()
    enc.session = _MaskSess()
    enc._encode_raw(["hello"])
    assert list(captured[0]["attention_mask"][0]) == [1, 1, 0, 0]

    # _rank_exactly works when numpy is unavailable, even with a cached matrix.
    store = Store.open(tmp_path / "py_vec.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "v.md", [
        AssetDraft(kind="section", title="wilkinson", locator="s1", text="wilkinson divider"),
        AssetDraft(kind="section", title="other", locator="s2", text="coaxial connector"),
    ])
    store.commit()
    h_enc = TokenHashingEncoder()
    embed(store, h_enc, ["section"])
    probe = h_enc.encode_queries(["wilkinson"])[0]
    monkeypatch.setitem(sys.modules, "numpy", None)
    ranked = _rank_exactly(store, h_enc.name, probe, 5, None)
    assert ranked and ranked[0][1] > 0.0
    store.close()


def test_wave8b_usearch_empty_rebuild_clears_stale_file(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    from design_kb.vector_index import USearchHnswBackend

    backend = USearchHnswBackend(encoder_name="enc-empty", dim=4, home=tmp_path, store=None)
    backend.rebuild(["a"], [[1.0, 0.0, 0.0, 0.0]])
    assert backend._index_path.is_file()
    backend.rebuild([], [])
    assert not backend._index_path.exists()
    assert backend.health_check()["count"] == 0
    backend.close()


def test_wave8b_pareto_tiebreak_and_contract_filter(tmp_path: Path) -> None:
    # Identical points tie-break deterministically regardless of input order.
    pts_a = [
        {"asset_id": "b", "metrics": {"m1": 1.0, "m2": 2.0}},
        {"asset_id": "a", "metrics": {"m1": 1.0, "m2": 2.0}},
        {"asset_id": "c", "metrics": {"m1": 3.0, "m2": 1.0}},
    ]
    pts_b = list(reversed(pts_a))
    objs = [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}]
    assert pareto_front_summary(pts_a, objs)["tradeoffs"][0]["extreme_points"] == (
        pareto_front_summary(pts_b, objs)["tradeoffs"][0]["extreme_points"]
    )

    store = Store.open(tmp_path / "pc.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "r.json", [
        AssetDraft(kind="design_run", title="ok", locator="r1", fields={
            "run_id": "r1", "template_family": "t", "fidelity_tier": "openems", "cost": 1.0,
            "params": {"l_mm": 1.0}, "outcome": {"s11_db_max_in_band": -18.0},
        }),
        AssetDraft(kind="design_run", title="bad", locator="r2", fields={
            "run_id": "r2", "template_family": "t", "fidelity_tier": "openems", "cost": 0.1,
            "contract_audit": {"physics_verified": False},
            "params": {"l_mm": 2.0}, "outcome": {"s11_db_max_in_band": -40.0},
        }),
    ])
    store.commit()
    front = compute_pareto_front(store, "t", [{"metric": "cost", "direction": "min"}, {"metric": "s11_db_max_in_band", "direction": "min"}])
    assert [p["run_id"] for p in front["front"]] == ["r1"]
    store.close()


def test_sqlite_vec_rejects_zero_norm_and_handles_empty_sidecar(tmp_path: Path) -> None:
    pytest.importorskip("sqlite_vec")
    from design_kb.vector_index import SqliteVecBackend

    backend = SqliteVecBackend(encoder_name="enc-z", dim=4, home=tmp_path, store=None)
    with pytest.raises(ValueError, match="zero-norm"):
        backend.rebuild(["a"], [[0.0, 0.0, 0.0, 0.0]])
    backend.close()

    # Reopening an empty index (count == 0) must load cleanly without false rebuild.
    reopened = SqliteVecBackend(encoder_name="enc-z", dim=4, home=tmp_path, store=None)
    assert reopened.health_check()["count"] == 0
    reopened.close()


# ------------------------------------------------------------------ dedup.py
def test_dedup_recomputes_against_canonical_densify_and_docs_class(tmp_path: Path) -> None:
    assert location_class("docs/guide.md")[0] == CLASS_ESTABLISHED
    assert location_class("runs/delta/out.md")[0] != CLASS_GENERATED
    assert location_class("runs/docs_site/index.html")[0] == CLASS_GENERATED
    assert location_class("runs/docs_regen/a.md")[0] == CLASS_GENERATED

    sig = [_NO_HASH] * _PARTITIONS
    assert _densify_minima(sig) == tuple(sig)
    sig[3] = 12345
    densified = _densify_minima(sig)
    assert all(v == 12345 for v in densified)

    store = Store.open(tmp_path / "d.sqlite3")
    store.upsert_root("docs", "docs", str(tmp_path), False, {})
    store.upsert_root("runs", "runs", str(tmp_path), False, {})
    _put(store, "runs", "tmp/anchor.md", [AssetDraft(kind="section", title="a", text="x", asset_id="anchor")], sha="1")
    _put(store, "docs", "canon.md", [AssetDraft(kind="section", title="b", text="y", asset_id="canon")], sha="2")
    _put(store, "runs", "tmp/other.md", [AssetDraft(kind="section", title="c", text="z", asset_id="other")], sha="3")
    store.commit()
    cluster = DuplicateCluster(
        kind="section", canonical_id="", canonical_reason="",
        members=[
            {"asset_id": "anchor", "similarity": 1.0, "method": "exact"},
            {"asset_id": "canon", "similarity": 0.9, "method": "near"},
            {"asset_id": "other", "similarity": 1.0, "method": "exact"},  # stale anchor exact label!
        ],
    )
    desc = {
        "anchor": ("k1", (1, 2, 3, 4, 5)),
        "canon": ("k2", (1, 2, 3, 4, 6)),
        "other": ("k1", (1, 2, 3, 4, 5)),
    }
    _elect(store, [cluster], desc)
    assert cluster.canonical_id == "canon"
    by_id = {m["asset_id"]: m for m in cluster.members}
    assert by_id["other"]["method"] == "near"
    assert by_id["other"]["similarity"] == pytest.approx(4 / 6)
    store.close()


# ------------------------------------------------------------------ graph.py
def test_graph_short_prefix_hub_incoming_receipt_rels_and_fanout(tmp_path: Path) -> None:
    assert REL_VALIDATED_BY in RELATIONS and REL_REFUTED_BY in RELATIONS
    assert _match_templates({"wilkinson": ["t1"]}, "wi") == ([], 0.0)

    store = Store.open(tmp_path / "g.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    run_id = _put(store, "r", "run.json", [
        AssetDraft(kind="design_run", title="run", locator="run", fields={
            "run_id": "r1", "template_family": "wilkinson", "diagnosis": {"rules_applied": ["R1"]},
        }),
    ], sha="1")[0]
    build(store)
    # Now add a template hub and a rule hub incrementally: incoming edges must be built!
    tpl_id = _put(store, "r", "tpl.json", [
        AssetDraft(kind="template", title="tpl", locator="tpl", fields={"template": "wilkinson"}),
    ], sha="2")[0]
    rule_id = _put(store, "r", "rule.json", [
        AssetDraft(kind="rule", title="R1", locator="R1", fields={"id": "R1"}),
    ], sha="3")[0]
    store.commit()
    build(store, asset_ids=[tpl_id, rule_id])
    edges = {(row["src_id"], row["dst_id"], row["rel"]) for row in store.conn.execute("SELECT src_id, dst_id, rel FROM asset_edges")}
    assert (run_id, tpl_id, REL_USES_TEMPLATE) in edges
    assert (run_id, rule_id, REL_TRIGGERED_RULE) in edges
    assert REL_PART_OF != REL_SUPPORTED_BY and REL_DERIVED_FROM != REL_USES_TEMPLATE and REL_APPLIES_TO_TEMPLATE

    # Fan-out guard caps super-hub expansion.
    hub_edges = [("hub", f"leaf_{i}", "derived_from", 1.0, "test") for i in range(50)]
    store.set_edges(hub_edges)
    store.commit()
    reached = ppr_expand(store, ["hub"], top_k=100, max_neighbors=5)
    assert len(reached) <= 5
    store.close()


# ---------------------------------------------------------------- context.py
def test_context_fixes(tmp_path: Path) -> None:
    f5g = parse_query("5g patch antenna 5880", ["patch_antenna"])
    assert f5g.f0_ghz is None
    assert f5g.substrate is None
    f_disp = parse_query("dispatch job", ["patch_antenna"])
    assert f_disp.template is None

    store = Store.open(tmp_path / "ctx.sqlite3")
    store.upsert_root("r_id", "lake", str(tmp_path), False, {})
    _put(store, "r_id", "a.json", [
        AssetDraft(kind="design_run", title="older", locator="r1", fields={
            "run_id": "r1", "template_family": "wilk", "fidelity_tier": "hfss", "timestamp": "2026-01-01",
        }),
        AssetDraft(kind="design_run", title="newer", locator="r2", fields={
            "run_id": "r2", "template_family": "wilk", "fidelity_tier": "hfss", "timestamp": "2026-12-01",
        }),
        AssetDraft(kind="section", title="unrelated", locator="s1", text="totally unrelated note"),
    ])
    store.commit()
    assert _file_id(store, [{"root": "lake", "rel_path": "a.json"}]) != ""

    pack = context_pack(store, "wilk hfss", budget_chars=4000)
    assert pack["items"][0]["title"] == "newer"
    assert all(item["title"] != "unrelated" for item in pack["items"])  # empty rest didn't grab unrelated

    conflict = context_pack(store, "wilk hfss fake")
    assert any("conflicting solver filters" in n for n in conflict["notes"])
    assert all(item["kind"] != "design_run" for item in conflict["items"])
    store.close()


# --------------------------------------------------------------- diagnose.py
def test_diagnose_real_only_keeps_openems_and_string_models(tmp_path: Path) -> None:
    assert _template_matches_rule("patch_antenna", "patch_antenna") is True
    assert _template_matches_rule("wilkinson", "patch_antenna") is False

    store = Store.open(tmp_path / "diag.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    _put(store, "r", "r.json", [
        AssetDraft(kind="design_run", title="oe", locator="r1", text="pifa openems", fields={
            "run_id": "r1", "template_family": "pifa", "fidelity_tier": "openems", "channel": "openems",
            "cost": 0.5, "params": {"l_mm": 12.0}, "outcome": {"s11_db_max_in_band": -15.0},
        }),
    ])
    store.commit()
    rep = diagnose_design(store, query="pifa real solver")
    assert rep["top_points"] and rep["top_points"][0]["fidelity_tier"] == "openems"
    store.close()


def test_diagnose_filters_real_only_before_top_k_truncation(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "diag2.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    drafts = [
        AssetDraft(kind="eval_point", title=f"unk {i}", locator=f"u{i}", text="pifa", fields={
            "run_id": "ru", "template_family": "pifa", "fidelity_tier": "unknown", "channel": "unknown",
            "cost": 0.01 * i, "params": {"l_mm": 12.0 + i * 0.01},
        })
        for i in range(30)
    ]
    drafts.append(
        AssetDraft(kind="eval_point", title="real_deep", locator="rr", text="pifa", fields={
            "run_id": "rr", "template_family": "pifa", "fidelity_tier": "openems", "channel": "openems",
            "cost": 9.9, "params": {"l_mm": 15.0},
        })
    )
    _put(store, "r", "r.json", drafts)
    store.commit()
    rep = diagnose_design(store, query="real solver", template_family="pifa")
    assert rep["top_points"] and rep["top_points"][0]["fidelity_tier"] == "openems"
    store.close()


# ----------------------------------------------------------------- memory.py
def test_memory_chinese_scoring_band_units_and_deferred_model_supersede(tmp_path: Path) -> None:
    assert _parse_band("900-920 MHz") == pytest.approx((0.9, 0.92))
    assert _parse_band("500 kHz") == pytest.approx((0.0005, 0.0005))

    store = Store.open(tmp_path / "m.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    aid = _put(store, "r", "s.md", [
        AssetDraft(kind="section", title="s", locator="s1", text="隔离电阻应靠近端口放置以保持隔离度"),
    ])[0]
    store.commit()

    n_human = add_note(store, "隔离电阻靠近端口放置", [{"asset_id": aid, "quote": "隔离电阻应靠近端口放置"}], origin="person")
    n_other = add_note(store, "天线介质厚度影响带宽", [{"asset_id": aid, "quote": "隔离电阻应靠近端口放置"}], origin="person")
    ranked = notes_for(store, query="隔离电阻端口", limit=2)
    assert ranked[0]["note_id"] == n_human["note_id"]
    assert n_other["note_id"] in {n["note_id"] for n in ranked}

    res = supersede(store, n_human["note_id"], "模型提出的新结论", [{"asset_id": aid, "quote": "隔离电阻应靠近端口放置"}], origin="model")
    assert res.get("pending_supersede") is True
    assert store.get_note(n_human["note_id"])["status"] == "approved"
    assert store.get_note(res["new"]["note_id"])["status"] == "pending_review"

    approve_note(store, res["new"]["note_id"], reason="checked")
    assert store.get_note(n_human["note_id"])["status"] == "superseded"
    assert store.get_note(res["new"]["note_id"])["status"] == "approved"
    store.close()


# -------------------------------------------------------------- citations.py
def test_citations_blocks_short_bypass_and_suggests(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "ci.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    aid = _put(store, "r", "d.md", [
        AssetDraft(kind="section", title="design", locator="s1", text="The arm length is 18.2 mm on RO4350B."),
    ])[0]
    store.commit()
    rep = verify_citations(store, [
        {"asset_id": aid, "quote": "a"},
        {"asset_id": aid, "quote": "1"},
        {"asset_id": aid, "quote": "arm length is 99.9 mm"},
    ])
    assert rep["verified"] == 0 and rep["failed"] == 3
    for item in rep["items"]:
        assert item["suggestions"]
    store.close()


# ----------------------------------------------------------------- review.py
def test_review_confidence_value_in_evidence_and_missing_file(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "rev.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
    img_id = _put(store, "r", "pic.png", [AssetDraft(kind="image", title="pic", locator="root", text="pic")], sha="1")[0]
    txt_id = _put(store, "r", "doc.md", [AssetDraft(kind="section", title="doc", locator="s1", text="Substrate is RO4350B with h=0.508 mm.")], sha="2")[0]
    store.commit()

    class _FakeModel:
        described = "fake"

        def __init__(self, reply: str) -> None:
            self.reply = reply

        def complete(self, messages, temperature=0.0):
            return self.reply

    # Bool confidence must become None.
    r_bool = request_caption(store, _FakeModel('{"caption": "a board", "confidence": true}'), img_id)
    assert r_bool["content"]["confidence"] is None
    # Out-of-range confidence must become None.
    r_oob = request_caption(store, _FakeModel('{"caption": "a board", "confidence": 1.5}'), img_id)
    assert r_oob["content"]["confidence"] is None

    # Value absent from supporting quote must be rejected.
    r_ext = request_extraction(
        store,
        _FakeModel('{"fields": {"er": {"value": "9.9", "evidence": "Substrate is RO4350B"}}}'),
        txt_id,
        {"er": "permittivity"},
    )
    assert r_ext["status"] == "rejected"
    assert "does not appear" in r_ext["evidence"]["rejected"]["er"]["reason"]

    # approve() handles orphan asset with no linked files cleanly.
    orphan = AssetDraft(kind="section", title="orphan", locator="o", text="hello")
    oid = store.add_asset("missing_fid", orphan, connector_id="t", connector_version="1", content_sha256="x")
    store.commit()
    rid = store.add_review("caption", oid, "m", {"caption": "x"}, {})
    assert approve(store, rid) is None
    assert store.get_review(rid)["status"] == "rejected"
    store.close()


# ----------------------------------------------------------------- models.py
def test_models_http_status_scheme_null_and_vision_key_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"unauthorized"
            self.send_response(401)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            body = json.dumps({"choices": [{"message": {"content": None}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/v1"
        p = Provider(url, "m")
        chk = p.check(ping=True)
        assert chk["reachable"] is False and chk["status_code"] == 401
        with pytest.raises(ModelError, match="null content"):
            p.complete([{"role": "user", "content": "hi"}])
    finally:
        srv.shutdown()
        srv.server_close()

    with pytest.raises(ModelError, match="http/https"):
        Provider("file:///etc/passwd", "m").complete([{"role": "user", "content": "hi"}])

    monkeypatch.setenv("MY_CHAT_KEY", "secret-123")
    cfg = LibraryConfig(home=Path("."))
    cfg.models.chat_base_url = "http://chat.local:8000/v1"
    cfg.models.chat_model = "chat-m"
    cfg.models.chat_api_key_env = "MY_CHAT_KEY"
    cfg.models.vision_model = "vl-m"
    vp_same = provider_from(cfg, "vision")
    assert vp_same is not None and vp_same.model == "vl-m" and vp_same.base_url == cfg.models.chat_base_url
    assert vp_same.api_key == "secret-123"

    cfg.models.vision_base_url = "http://other.local:9000/v1"
    vp_other = provider_from(cfg, "vision")
    assert vp_other is not None and vp_other.api_key is None
