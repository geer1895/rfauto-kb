"""Tests for the deterministic engineering graph: edge extraction, incremental
rebuilds, the Personalized PageRank walk, and the neighbours/stats views."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft
from design_kb.graph import (
    REL_APPLIES_TO_TEMPLATE,
    REL_DERIVED_FROM,
    REL_GOVERNS_PARAM,
    REL_HAS_SUBSTRATE,
    REL_MEASURED_BY,
    REL_NEAR_DUPLICATE,
    REL_PART_OF,
    REL_SUPPORTED_BY,
    REL_TRIGGERED_RULE,
    REL_USES_TEMPLATE,
    build,
    index_assets,
    index_duplicates,
    neighbors,
    ppr_expand,
    stats,
)
from design_kb.store import Store


def _asset(kind: str, title: str, locator: str, fields: dict, parent: str | None = None) -> AssetDraft:
    return AssetDraft(kind=kind, title=title, locator=locator, text=title, fields=fields, parent=parent)


def _put(store: Store, file_id: str, drafts: list[AssetDraft], sha: str) -> list[str]:
    return store.replace_assets(
        file_id, drafts, content_sha256=sha, connector_id="test", connector_version="1"
    )


def _edge_set(store: Store) -> set[tuple[str, str, str]]:
    return {
        (row["src_id"], row["dst_id"], row["rel"])
        for row in store.conn.execute("SELECT src_id, dst_id, rel FROM asset_edges")
    }


def _edge_meta(store: Store) -> dict[tuple[str, str, str], tuple[float, str]]:
    return {
        (row["src_id"], row["dst_id"], row["rel"]): (row["weight"], row["source_method"])
        for row in store.conn.execute("SELECT * FROM asset_edges")
    }


def _seed(store: Store) -> dict[str, str]:
    """A small synthetic library: a run with its trial and curve, a template, a
    rule, a ranking, a document with sections, and a design note on one section."""
    ids: dict[str, str] = {}
    ids["tpl"], ids["tpl_pro"] = _put(store, "f_tpl", [
        _asset("template", "template wilkinson", "root", {
            "template": "wilkinson", "substrate": {"name": "ro4350b", "er": 3.66, "h_mm": 0.508}}),
        _asset("template", "template wilkinson_pro", "pro", {
            "template": "wilkinson_pro", "substrate": {"name": "ro4350b"}}),
    ], sha="t")
    ids["rule_r2"], ids["rule_r3"], ids["rule_r9"] = _put(store, "f_rules", [
        _asset("rule", "rule R002", "rules.R002", {"id": "R002"}),
        _asset("rule", "rule R003", "rules.R003", {"id": "R003"}),
        _asset("rule", "rule R009", "rules.R009", {"id": "R009"}),
    ], sha="r")
    ids["run"] = _put(store, "f_run", [
        _asset("design_run", "wilkinson run r1", "run", {
            "run_id": "r1", "template_family": "wilkinson_power_divider", "substrate": "ro4350b",
            "diagnosis": {"rules_applied": ["R002"], "diagnoses": [{"rule_id": "R003"}]},
        }),
    ], sha="run")[0]
    ids["trial"] = _put(store, "f_trial", [
        _asset("eval_point", "wilkinson trial 0", "trial:0", {
            "run_id": "r1", "template_family": "wilkinson_power_divider",
            "source_file": "trials/trial_0.json"}),
    ], sha="tr")[0]
    ids["curve"] = _put(store, "f_curve", [
        _asset("s_param", "wilkinson params.s3p", "s_param:results/params.s3p", {
            "run_id": "r1", "template_family": "wilkinson_power_divider",
            "file": "results/params.s3p"}),
    ], sha="cu")[0]
    ids["point"], ids["point_curve"] = _put(store, "f_point", [
        _asset("design_point", "p1 design point", "point", {
            "folder": "p1", "point": "p1", "curve": {"file": "sparams.csv"}}),
        _asset("s_param", "p1 sparams.csv", "curve", {
            "folder": "p1", "point": "p1", "file": "sparams.csv"}),
    ], sha="pt")
    ids["ranking"] = _put(store, "f_rank", [
        _asset("sensitivity_ranking", "sensitivity wilkinson", "templates.wilkinson", {
            "template": "wilkinson_power_divider", "source_run": "r1",
            "ranking": [{"param": "arm_len_mm", "rank": 1}]}),
    ], sha="rk")[0]
    ids["doc"], ids["s1"], ids["s2"], ids["t1"] = _put(store, "f_doc", [
        _asset("document", "a design document", "root", {}),
        _asset("section", "section one", "s1", {}, parent="root"),
        _asset("section", "section two", "s2", {}, parent="root"),
        _asset("table", "a table", "t1", {}, parent="root"),
    ], sha="doc")
    ids["doc2"], ids["fig1"] = _put(store, "f_doc2", [
        _asset("document", "another document", "root", {}),
        _asset("figure", "a figure", "fig1", {}),  # no parent: falls back to the file's document
    ], sha="d2")
    ids["note"] = store.add_note(
        "matching holds at 2.4 GHz", [(ids["s1"], "S11 below -15 dB")], origin="person"
    )
    store.commit()
    return ids


@pytest.fixture
def seeded(tmp_path: Path) -> tuple[Store, dict[str, str]]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    ids = _seed(store)
    yield store, ids
    store.close()


# ------------------------------------------------------------------- extraction
def test_build_writes_the_exact_edges(seeded) -> None:
    store, ids = seeded
    result = build(store)
    expected = {
        (ids["run"], ids["tpl"], REL_USES_TEMPLATE),  # prefix tier: family is longer than the name
        (ids["run"], ids["tpl_pro"], REL_HAS_SUBSTRATE),  # the run's own template is excluded
        (ids["run"], ids["rule_r2"], REL_TRIGGERED_RULE),
        (ids["run"], ids["rule_r3"], REL_TRIGGERED_RULE),
        (ids["run"], ids["curve"], REL_MEASURED_BY),
        (ids["trial"], ids["tpl"], REL_USES_TEMPLATE),
        (ids["trial"], ids["run"], REL_DERIVED_FROM),
        (ids["curve"], ids["tpl"], REL_USES_TEMPLATE),
        (ids["curve"], ids["run"], REL_DERIVED_FROM),
        (ids["point"], ids["point_curve"], REL_MEASURED_BY),
        (ids["point_curve"], ids["point"], REL_DERIVED_FROM),
        (ids["ranking"], ids["run"], REL_DERIVED_FROM),
        (ids["ranking"], ids["tpl"], REL_GOVERNS_PARAM),
        (ids["s1"], ids["doc"], REL_PART_OF),
        (ids["s2"], ids["doc"], REL_PART_OF),
        (ids["t1"], ids["doc"], REL_PART_OF),
        (ids["fig1"], ids["doc2"], REL_PART_OF),
        (f"note:{ids['note']}", ids["s1"], REL_SUPPORTED_BY),
    }
    assert _edge_set(store) == expected
    assert result["partial"] is False
    assert result["edges"] == len(expected)
    assert result["by_rel"] == {
        REL_PART_OF: 4, REL_USES_TEMPLATE: 3, REL_DERIVED_FROM: 4, REL_MEASURED_BY: 2,
        REL_TRIGGERED_RULE: 2, REL_HAS_SUBSTRATE: 1, REL_GOVERNS_PARAM: 1, REL_SUPPORTED_BY: 1,
    }
    assert result["assets_seen"] == 11  # every source above: 10 assets + 1 note
    assert isinstance(result["seconds"], float) and result["seconds"] >= 0.0


def test_weights_and_source_methods_say_where_an_edge_came_from(seeded) -> None:
    store, ids = seeded
    build(store)
    meta = _edge_meta(store)
    assert meta[(ids["run"], ids["tpl"], REL_USES_TEMPLATE)][0] == 0.5  # prefix match
    assert meta[(ids["ranking"], ids["tpl"], REL_GOVERNS_PARAM)][0] == 0.5
    assert meta[(ids["run"], ids["tpl_pro"], REL_HAS_SUBSTRATE)][0] == 1.0
    assert meta[(ids["run"], ids["rule_r2"], REL_TRIGGERED_RULE)][1] == "fields.diagnosis.rules_applied"
    assert meta[(ids["run"], ids["rule_r3"], REL_TRIGGERED_RULE)][1] == \
        "fields.diagnosis.diagnoses[].rule_id"
    assert meta[(ids["s1"], ids["doc"], REL_PART_OF)][1] == "file_assets.parent_asset_id"
    assert meta[(ids["fig1"], ids["doc2"], REL_PART_OF)][1] == "file_assets.document_of_file"
    assert meta[(ids["trial"], ids["run"], REL_DERIVED_FROM)][1] == "fields.run_id"


def test_an_exact_template_name_beats_the_prefix_tier(seeded) -> None:
    store, ids = seeded
    exact = _put(store, "f_exact", [
        _asset("design_run", "wilkinson run", "run", {
            "run_id": "r9", "template_family": "Wilkinson-Pro", "substrate": "ro4350b"}),
    ], sha="ex")
    build(store)
    meta = _edge_meta(store)
    # normalised equality is tier zero even though the prefix tier would also hit
    assert (exact[0], ids["tpl_pro"], REL_USES_TEMPLATE) in meta
    assert meta[(exact[0], ids["tpl_pro"], REL_USES_TEMPLATE)][0] == 1.0
    assert (exact[0], ids["tpl"], REL_USES_TEMPLATE) not in meta  # tier zero wins, tier one is skipped


# ------------------------------------------------------------------ incremental
def test_index_assets_after_a_rescan_restores_the_file_edges(seeded) -> None:
    store, ids = seeded
    build(store)
    before = _edge_meta(store)
    again = _put(store, "f_trial", [
        _asset("eval_point", "wilkinson trial 0", "trial:0", {
            "run_id": "r1", "template_family": "wilkinson_power_divider",
            "source_file": "trials/trial_0.json"}),
    ], sha="tr")
    assert again == [ids["trial"]]  # same content, same asset id
    assert (ids["trial"], ids["run"], REL_DERIVED_FROM) not in _edge_set(store)  # cut by the re-scan
    result = index_assets(store, again)
    assert result["partial"] is True
    assert _edge_meta(store) == before  # and rebuilt exactly as they were


def test_index_assets_replaces_stale_edges_and_leaves_others(seeded) -> None:
    store, ids = seeded
    build(store)
    new_run = _put(store, "f_run", [
        _asset("design_run", "wilkinson run r1", "run", {
            "run_id": "r1", "template_family": "wilkinson_power_divider"}),  # diagnosis and substrate gone
    ], sha="run2")[0]
    assert new_run != ids["run"]  # new content, new asset; the old one and its edges are gone
    triples = _edge_set(store)
    assert not [t for t in triples if t[0] == new_run]  # nothing written yet for the new id
    index_assets(store, [new_run])
    triples = _edge_set(store)
    assert (new_run, ids["tpl"], REL_USES_TEMPLATE) in triples
    assert (new_run, ids["tpl_pro"], REL_HAS_SUBSTRATE) not in triples
    assert not [t for t in triples if t[0] == new_run and t[2] == REL_TRIGGERED_RULE]
    # edges that start at other assets were not touched
    assert (ids["point_curve"], ids["point"], REL_DERIVED_FROM) in triples


def test_reindexing_run_and_trial_together_relinks_the_chain(seeded) -> None:
    store, ids = seeded
    build(store)
    new_run = _put(store, "f_run", [
        _asset("design_run", "wilkinson run r1", "run", {
            "run_id": "r1", "template_family": "wilkinson_power_divider", "substrate": "ro4350b"}),
    ], sha="run3")[0]
    new_trial = _put(store, "f_trial", [
        _asset("eval_point", "wilkinson trial 0", "trial:0", {
            "run_id": "r1", "template_family": "wilkinson_power_divider",
            "source_file": "trials/trial_0.json"}),
    ], sha="tr3")[0]
    index_assets(store, [new_run, new_trial])
    triples = _edge_set(store)
    assert (new_trial, new_run, REL_DERIVED_FROM) in triples
    assert (new_trial, ids["tpl"], REL_USES_TEMPLATE) in triples
    assert (new_run, ids["curve"], REL_MEASURED_BY) in triples


def test_deleting_an_asset_removes_its_edges_in_both_directions(seeded) -> None:
    store, ids = seeded
    build(store)
    store.replace_assets("f_trial", [], content_sha256="tr", connector_id="test", connector_version="1")
    triples = _edge_set(store)
    assert (ids["trial"], ids["run"], REL_DERIVED_FROM) not in triples
    assert (ids["trial"], ids["tpl"], REL_USES_TEMPLATE) not in triples
    assert (ids["run"], ids["curve"], REL_MEASURED_BY) in triples  # nobody else lost an edge


def test_unchanged_evidence_relinks_the_note(seeded) -> None:
    store, ids = seeded
    build(store)
    # same content: the re-scan wipes the section's edges, the ids survive
    doc = _put(store, "f_doc", [
        _asset("document", "a design document", "root", {}),
        _asset("section", "section one", "s1", {}, parent="root"),
        _asset("section", "section two", "s2", {}, parent="root"),
        _asset("table", "a table", "t1", {}, parent="root"),
    ], sha="doc")
    assert doc == [ids["doc"], ids["s1"], ids["s2"], ids["t1"]]
    assert (f"note:{ids['note']}", ids["s1"], REL_SUPPORTED_BY) not in _edge_set(store)
    index_assets(store, doc)  # the note cites an id in this set: it is rebuilt
    triples = _edge_set(store)
    assert (f"note:{ids['note']}", ids["s1"], REL_SUPPORTED_BY) in triples
    assert (ids["s1"], ids["doc"], REL_PART_OF) in triples


def test_changed_evidence_is_not_silently_relinked(seeded) -> None:
    store, ids = seeded
    build(store)
    doc2 = _put(store, "f_doc", [
        _asset("document", "a design document", "root", {}),
        _asset("section", "section one revised", "s1", {}, parent="root"),
        _asset("section", "section two", "s2", {}, parent="root"),
        _asset("table", "a table", "t1", {}, parent="root"),
    ], sha="doc4")
    index_assets(store, doc2)
    triples = _edge_set(store)
    # the note cites the old id, which is gone: nothing pretends the new section is its evidence
    assert (f"note:{ids['note']}", doc2[1], REL_SUPPORTED_BY) not in triples
    assert (f"note:{ids['note']}", ids["s1"], REL_SUPPORTED_BY) not in triples
    assert (doc2[1], doc2[0], REL_PART_OF) in triples  # the structure edges moved with the re-scan


def test_index_assets_works_inside_the_callers_transaction(seeded) -> None:
    store, ids = seeded
    build(store)
    new_run = _put(store, "f_run", [  # written, not committed yet: the pipeline's state mid-scan
        _asset("design_run", "wilkinson run r1", "run", {
            "run_id": "r1", "template_family": "wilkinson_power_divider"}),
    ], sha="run5")[0]
    result = index_assets(store, [new_run])  # must join the open transaction, not commit for it
    assert result["partial"] is True
    assert (new_run, ids["tpl"], REL_USES_TEMPLATE) in _edge_set(store)
    store.commit()
    assert (new_run, ids["tpl"], REL_USES_TEMPLATE) in _edge_set(store)


def test_empty_and_unknown_partial_builds_do_nothing(seeded) -> None:
    store, _ids = seeded
    build(store)
    before = _edge_meta(store)
    assert index_assets(store, [])["edges"] == 0
    assert index_assets(store, ["nope"])["edges"] == 0
    assert _edge_meta(store) == before


def test_full_build_after_partials_equals_a_clean_full_build(tmp_path: Path) -> None:
    steady = Store.open(tmp_path / "a.sqlite3")
    _seed(steady)
    for file_id in ("f_tpl", "f_rules", "f_run", "f_trial", "f_curve", "f_point", "f_rank", "f_doc", "f_doc2"):
        rows = [row[0] for row in steady.conn.execute(
            "SELECT asset_id FROM file_assets WHERE file_id = ?", (file_id,))]
        index_assets(steady, rows)
    clean = Store.open(tmp_path / "b.sqlite3")
    _seed(clean)
    build(clean)
    def _norm_edges(st: Store) -> dict:
        return {
            (("note:*" if s.startswith("note:") else s), d, r): v
            for (s, d, r), v in _edge_meta(st).items()
        }

    assert _norm_edges(steady) == _norm_edges(clean)
    steady.close()
    clean.close()


# ------------------------------------------------------------------------- PPR
def _chain_store(tmp_path: Path, *edges: tuple[str, str]) -> Store:
    store = Store.open(tmp_path / "ppr.sqlite3")
    store.set_edges([(src, dst, REL_DERIVED_FROM, 1.0, "test") for src, dst in edges])
    store.commit()
    return store


def test_ppr_walks_a_chain_and_ranks_the_nearest_first(tmp_path: Path) -> None:
    store = _chain_store(tmp_path, ("A", "B"), ("B", "C"))
    results = ppr_expand(store, ["A"], top_k=10)
    scores = {item["id"]: item["score"] for item in results}
    assert set(scores) == {"B", "C"}  # seeds excluded, an unconnected node never appears
    assert scores["B"] > scores["C"] > 0.0
    by_hops = {item["id"]: item["hops"] for item in results}
    assert by_hops == {"B": 1, "C": 2}
    paths = {item["id"]: item["path"] for item in results}
    assert paths["B"] == [{"id": "B", "rel": REL_DERIVED_FROM}]
    assert paths["C"] == [{"id": "B", "rel": REL_DERIVED_FROM}, {"id": "C", "rel": REL_DERIVED_FROM}]


def test_ppr_marks_backward_walks_in_the_path(tmp_path: Path) -> None:
    store = _chain_store(tmp_path, ("A", "B"), ("B", "C"))
    results = ppr_expand(store, ["C"], top_k=5)
    paths = {item["id"]: item["path"] for item in results}
    assert paths["A"] == [{"id": "B", "rel": f"~{REL_DERIVED_FROM}"}, {"id": "A", "rel": f"~{REL_DERIVED_FROM}"}]


def test_ppr_spreads_farther_with_a_larger_alpha(tmp_path: Path) -> None:
    store = _chain_store(tmp_path, ("A", "B"), ("B", "C"))
    far = {item["id"]: item["score"] for item in ppr_expand(store, ["A"], alpha=0.9)}
    near = {item["id"]: item["score"] for item in ppr_expand(store, ["A"], alpha=0.1)}
    assert far["C"] > near["C"]


def test_ppr_terminates_on_a_cycle(tmp_path: Path) -> None:
    store = _chain_store(tmp_path, ("A", "B"), ("B", "C"), ("C", "A"))
    results = ppr_expand(store, ["A"], steps=3, top_k=10)
    assert {item["id"] for item in results} == {"B", "C"}


def test_ppr_is_deterministic_on_ties_and_respects_top_k(tmp_path: Path) -> None:
    store = _chain_store(tmp_path, ("A", "B1"), ("A", "B2"), ("B1", "tie"), ("B2", "tie"))
    first = ppr_expand(store, ["A"], top_k=1)
    second = ppr_expand(store, ["A"], top_k=10)
    assert [item["id"] for item in first] == ["B1"]  # equal scores: the smaller id first
    assert [item["id"] for item in second][:2] == ["B1", "B2"]
    assert first[0]["score"] == second[0]["score"]
    assert len(first) == 1


def test_ppr_survives_unknown_seeds_and_resolves_notes(tmp_path: Path) -> None:
    store = _chain_store(tmp_path, ("A", "B"))
    store.set_edges([("note:n1", "A", REL_SUPPORTED_BY, 1.0, "design_note_evidence.asset_id")])
    store.commit()
    plain = ppr_expand(store, ["A"], top_k=5)
    with_note = ppr_expand(store, ["note:n1"], top_k=5)
    assert [item["id"] for item in with_note] == ["A", "B"]
    assert with_note[0]["path"] == [{"id": "A", "rel": REL_SUPPORTED_BY}]
    mixed = ppr_expand(store, ["A", "not-such-id", "note:n1"], top_k=5)
    assert [item["id"] for item in mixed][:1] == [plain[0]["id"]]
    assert ppr_expand(store, []) == []
    assert ppr_expand(store, ["A"], top_k=0) == []


# ------------------------------------------------------------- neighbours/stats
def test_neighbors_shapes_and_limit(seeded) -> None:
    store, ids = seeded
    build(store)
    view = neighbors(store, [ids["run"], f"note:{ids['note']}"], hops=1)
    by_id = {node["id"]: node for node in view["nodes"]}
    assert by_id[ids["run"]]["why"] == "seed" and by_id[ids["run"]]["hops"] == 0
    assert by_id[ids["tpl"]]["kind"] == "template"
    assert by_id[ids["trial"]]["why"] == f"via ~{REL_DERIVED_FROM} from {ids['run']}"
    assert by_id[f"note:{ids['note']}"]["kind"] == "design_note"
    assert view["notes"] and view["notes"][0]["note_id"] == ids["note"]
    for edge in view["edges"]:
        assert {"src", "dst", "rel", "weight", "source_method"} <= set(edge)
        assert edge["src"] in by_id and edge["dst"] in by_id
    assert (ids["run"], ids["curve"], REL_MEASURED_BY) in {(e["src"], e["dst"], e["rel"]) for e in view["edges"]}
    limited = neighbors(store, [ids["run"]], hops=1, limit=3)
    assert len(limited["nodes"]) == 3
    assert [node["hops"] for node in limited["nodes"]] == sorted(node["hops"] for node in limited["nodes"])
    missing = neighbors(store, ["no-such-id"])
    assert missing["nodes"] and missing["nodes"][0]["kind"] == "unknown"
    assert neighbors(store, []) == {"nodes": [], "edges": [], "notes": []}


def test_stats_counts_sources_and_unlinked_assets(seeded) -> None:
    store, ids = seeded
    build(store)
    view = stats(store)
    assert view["edges"] == 18
    assert view["nodes"] == 17
    assert view["by_rel"][REL_PART_OF] == 4
    assert view["sources_by_rel"][REL_PART_OF] == 4  # s1, s2, t1, fig1
    assert view["sources_by_rel"][REL_SUPPORTED_BY] == 1  # the note
    assert view["unlinked_by_kind"] == {"rule": 1}  # R009 never fired anywhere


def test_stats_on_an_empty_graph(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "empty.sqlite3")
    view = stats(store)
    assert view["edges"] == 0 and view["by_rel"] == {} and view["nodes"] == 0
    assert view["sources_by_rel"] == {} and view["unlinked_by_kind"] == {}
    store.close()


# --------------------------------------------------------------------- timings
def test_build_and_index_assets_timing_on_a_few_thousand_assets(tmp_path: Path) -> None:
    """A generous smoke bound, not a benchmark: 50 documents of 65 assets and 20
    run folders of 6 assets each, plus templates and rules — 3,510 assets."""
    store = Store.open(tmp_path / "timing.sqlite3")
    total = 0
    run17: list[str] = []
    for d in range(50):
        drafts = [_asset("document", f"doc {d}", "root", {})]
        drafts += [_asset("section", f"doc {d} section {s}", f"s{s}", {}, parent="root") for s in range(60)]
        drafts += [_asset("table", f"doc {d} table {t}", f"t{t}", {}, parent="root") for t in range(4)]
        total += len(_put(store, f"doc{d}", drafts, sha=f"d{d}"))
    for r in range(20):
        drafts = [_asset("design_run", f"run {r}", "run", {
            "run_id": f"r{r}", "template_family": "wilkinson_power_divider", "substrate": "ro4350b",
            "diagnosis": {"diagnoses": [{"rule_id": "R002"}]}})]
        drafts += [_asset("eval_point", f"trial {p}", f"trial:{p}", {
            "run_id": f"r{r}", "template_family": "wilkinson_power_divider",
            "source_file": f"trials/trial_{p}.json"}) for p in range(3)]
        drafts += [_asset("s_param", f"curve {c}", f"s_param:{c}", {
            "run_id": f"r{r}", "template_family": "wilkinson_power_divider",
            "file": f"results/c{c}.s3p"}) for c in range(2)]
        ids = _put(store, f"run{r}", drafts, sha=f"r{r}")
        total += len(ids)
        if r == 17:
            run17 = ids
    total += len(_put(store, "f_tpl", [
        _asset("template", f"template wilkinson{v}", f"tpl{v}", {
            "template": f"wilkinson{v}", "substrate": {"name": "ro4350b"}}) for v in range(30)
    ], sha="tpl30"))
    total += len(_put(store, "f_rules", [
        _asset("rule", f"rule R{v:03d}", f"rules.R{v:03d}", {"id": f"R{v:03d}"}) for v in range(10)
    ], sha="rules10"))
    started = time.perf_counter()
    result = build(store)
    full_seconds = time.perf_counter() - started
    started = time.perf_counter()
    partial = index_assets(store, run17)
    partial_seconds = time.perf_counter() - started
    print(f"\nfull build: {total} assets, {result['edges']} edges in {full_seconds:.3f}s; "
          f"index_assets of one run folder ({len(run17)} assets, {partial['edges']} edges) "
          f"in {partial_seconds:.4f}s")
    assert full_seconds < 10.0  # generous: the real gate is 30 s for 110,000 assets
    assert partial_seconds < 2.0  # generous: the real gate is 1 s for one run folder
    store.close()


def test_a_rule_is_joined_to_the_family_it_is_written_for(tmp_path: Path) -> None:
    """Runs usually record only how many rules fired, not which: the rule's own scope joins it to the family."""
    store = Store.open(tmp_path / "lib.sqlite3")
    ids: dict[str, str] = {}
    ids["tpl"], ids["tpl_patch"] = _put(store, "f_tpl", [
        _asset("template", "template wilkinson", "wilkinson", {"template": "wilkinson"}),
        _asset("template", "template patch", "patch", {"template": "patch"}),
    ], sha="t")
    ids["scoped"], ids["generic"], ids["named"] = _put(store, "f_rules", [
        _asset("rule", "rule R001", "rules.R001", {"id": "R001", "applicable_models": ["wilkinson_power_divider"]}),
        _asset("rule", "rule R002", "rules.R002", {"id": "R002", "applicable_models": ["all"]}),
        _asset("rule", "rule R003", "rules.R003", {"id": "R003", "applicable_templates": "patch_antenna"}),
    ], sha="r")
    ids["run"] = _put(store, "f_run", [
        _asset("design_run", "patch run", "run",
               {"run_id": "p1", "template_family": "patch_antenna", "diagnosis": {"rules_applied": 2}}),
    ], sha="run")[0]
    store.commit()
    build(store)
    edges = _edge_set(store)
    assert (ids["scoped"], ids["tpl"], REL_APPLIES_TO_TEMPLATE) in edges
    assert (ids["named"], ids["tpl_patch"], REL_APPLIES_TO_TEMPLATE) in edges  # "patch_antenna" -> "patch"
    assert not any(src == ids["scoped"] and dst == ids["tpl_patch"] for src, dst, _rel in edges)
    assert any(src == ids["run"] and dst == ids["tpl_patch"] and rel == REL_USES_TEMPLATE
               for src, dst, rel in edges)  # the run uses its template
    assert not any(src == ids["generic"] for src, _dst, _rel in edges)  # "all" names nobody
    assert not any(rel == REL_TRIGGERED_RULE for _src, _dst, rel in edges)  # a count names nobody either
    # The walk gets from a rule to the runs of the family it is written for, through the template.
    reached = ppr_expand(store, [ids["named"]], top_k=5)
    assert ids["tpl_patch"] in {item["id"] for item in reached} and ids["run"] in {item["id"] for item in reached}
    assert ids["run"] not in {item["id"] for item in ppr_expand(store, [ids["generic"]], top_k=5)}
    store.close()


def test_copies_are_joined_by_a_relation_of_their_own_and_not_walked_by_default(tmp_path: Path) -> None:
    """What the near-duplicate pass marked becomes ``near_duplicate_of`` edges; a walk leaves them alone."""
    store = Store.open(tmp_path / "lib.sqlite3")
    ids: dict[str, str] = {}
    ids["run"] = _put(store, "f_run", [_asset(
        "design_run", "wilkinson run", "run", {"run_id": "r1", "template_family": "wilkinson_power_divider"})], sha="run")[0]
    ids["section"], ids["copy_a"], ids["copy_b"] = _put(store, "f_doc", [
        _asset("section", "how it is built", "s1", {}),
        _asset("section", "how it is built (a copy)", "s2", {}),
        _asset("section", "how it is built (another copy)", "s3", {}),
    ], sha="d")
    store.commit()
    build(store)
    assert not any(rel == REL_NEAR_DUPLICATE for _s, _d, rel in _edge_set(store))  # nothing was marked yet

    store.replace_duplicates([(ids["copy_a"], ids["section"], 1.0, "exact"),
                              (ids["copy_b"], ids["section"], 0.95, "simhash")])
    store.commit()
    assert index_duplicates(store) == 4  # both ways, for each copy
    edges = _edge_meta(store)
    assert edges[(ids["copy_a"], ids["section"], REL_NEAR_DUPLICATE)] == (1.0, "dedup:exact")
    assert edges[(ids["section"], ids["copy_b"], REL_NEAR_DUPLICATE)] == (0.95, "dedup:simhash")
    assert build(store)["by_rel"][REL_NEAR_DUPLICATE] == 4  # a full build makes them again from the table

    # A partial rebuild of other assets leaves them alone.
    index_assets(store, [ids["run"]])
    assert sum(1 for _s, _d, rel in _edge_set(store) if rel == REL_NEAR_DUPLICATE) == 4

    # The walk does not follow them unless asked: from one copy, its siblings are not "related work".
    assert ppr_expand(store, [ids["copy_a"]], top_k=10) == []
    assert {item["id"] for item in ppr_expand(store, [ids["copy_a"]], top_k=10, skip=())} == {
        ids["section"], ids["copy_b"]}
    # The neighbours view shows them all the same, so a person can see where else the text is.
    shown = neighbors(store, [ids["section"]], hops=1)
    assert {node["id"] for node in shown["nodes"]} == {ids["section"], ids["copy_a"], ids["copy_b"]}
    assert len(shown["edges"]) == 4
    store.close()


def test_the_walk_keeps_its_adjacency_until_the_edges_change(seeded, tmp_path: Path) -> None:
    """The adjacency lists are read once and kept; a write through this store, or through another
    connection to the same library, makes the next walk read them again."""
    store, ids = seeded
    build(store)
    first = ppr_expand(store, [ids["run"]], top_k=8)
    assert ids["trial"] in {item["id"] for item in first}

    # Through this connection.
    extra = _put(store, "f_extra", [_asset("section", "added later", "s9", {})], sha="x")[0]
    store.set_edges([(ids["run"], extra, "cited_by", 2.0, "test")])
    store.commit()
    assert extra in {item["id"] for item in ppr_expand(store, [ids["run"]], top_k=8)}

    # Through another connection: SQLite's data_version moves when it commits.
    other = Store.open(tmp_path / "dkb.sqlite3")
    more = _put(other, "f_more", [_asset("section", "added elsewhere", "s10", {})], sha="y")[0]
    other.set_edges([(ids["run"], more, "cited_by", 3.0, "test")])
    other.commit()
    reached = {item["id"] for item in ppr_expand(store, [ids["run"]], top_k=8)}
    assert more in reached and extra in reached
    # The two share the same relation and the newer one weighs more.
    scores = {item["id"]: item["score"] for item in ppr_expand(store, [ids["run"]], top_k=8)}
    assert scores[more] > scores[extra]
    other.close()  # the fixture closes the first one
