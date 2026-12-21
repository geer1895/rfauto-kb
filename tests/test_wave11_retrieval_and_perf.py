"""Wave 11 tests: contextual retrieval, sibling boost, inference cache, facets migration, and dedup speed."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

import pytest

from design_kb.connectors import markup as markup_connector
from design_kb.connectors.docbuilder import DocumentBuilder
from design_kb.context import context_pack
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord, Level
from design_kb.dedup import _NO_HASH, _PARTITIONS, _densify_minima
from design_kb.diagnose import _known_templates
from design_kb.finder import find_by_spec
from design_kb.priors import outcome_points_pack
from design_kb.search import (
    SearchQuery,
    _classify_query_weights,
    _fold_keys,
    _query_centered_window,
    _should_deepen,
    _sibling_context_boosts,
    hybrid_search,
)
from design_kb.store import Store
from design_kb.synonyms import DEFAULT_SYNONYM_GROUPS, expand_terms
from design_kb.transfer import match_source_tasks
from design_kb.vectors import HASH_SLOTS, TokenHashingEncoder, embed, vector_rank


def _make_record(root: Path, rel: str, sha_char: str = "a") -> FileRecord:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("placeholder", encoding="utf-8")
    stat = p.stat()
    return FileRecord(
        path=p,
        rel_path=rel,
        name=p.name,
        ext=p.suffix.lstrip(".") or "md",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256=(sha_char * 64)[:64],
        root_id="docs",
        root_path=root,
    )


def test_contextual_breadcrumb_and_preamble_on_tables_and_short_sections(tmp_path: Path) -> None:
    rec = _make_record(tmp_path, "branchline_2g4.html", "1")
    ctx = ExtractContext(rec, tmp_path / "work", tmp_path / "derived", {})
    builder = DocumentBuilder(rec, fmt="html")
    builder.info = {"title": "2.4 GHz Branchline Coupler Guide"}
    builder.add_section("s1", ["Overview"], "A quadrature hybrid coupler operating around 2.4 GHz.")
    builder.add_table(
        "t1",
        [["param", "value"], ["arm_len_mm", "20.5"], ["series_w_mm", "1.87"], ["shunt_w_mm", "1.11"]],
        caption="Nominal dimensions",
        heading_path=["Overview", "Nominal Parameters"],
    )
    builder.add_figure("f1", caption="Figure 1. Layout", heading_path=["Overview", "Layout"])
    builder.add_section("s2", ["Long Body"], "Detailed narrative " * 60)

    drafts = list(builder.drafts(ctx, level=Level.DOCUMENT, method="deterministic", tags=["page"]))
    by_kind = {}
    for d in drafts:
        by_kind.setdefault(d.kind, []).append(d)

    table = by_kind["table"][0]
    assert table.fields["heading_path"] == ["Overview", "Nominal Parameters"]
    assert "Overview > Nominal Parameters" in table.title
    assert "context_preamble" in table.fields
    assert "2.4 GHz" in table.fields["context_preamble"]
    assert "Branchline" in table.fields["context_preamble"]

    fig = by_kind["figure"][0]
    assert fig.fields["heading_path"] == ["Overview", "Layout"]
    assert "Overview > Layout" in fig.title

    short_sec = by_kind["section"][0]
    long_sec = by_kind["section"][1]
    assert "context_preamble" in short_sec.fields
    assert "context_preamble" not in long_sec.fields

    # Also verify HTML connector propagates heading_path into table and figure drafts.
    pytest.importorskip("bs4")
    html_path = tmp_path / "card.html"
    html_path.write_text(
        "<html><head><title>2.4 GHz Branchline Coupler</title></head><body>"
        "<h1>Branchline Coupler</h1><h2>Nominal Dimensions</h2>"
        "<table><tr><th>Param</th><th>Value</th></tr><tr><td>arm_len_mm</td><td>20.5</td></tr></table>"
        "<figure><img src='a.png' width='120' height='80' alt='Layout'><figcaption>Fig 1. Layout</figcaption></figure>"
        "</body></html>",
        encoding="utf-8",
    )
    html_rec = _make_record(tmp_path, "card.html", "2")
    html_ctx = ExtractContext(html_rec, tmp_path / "w2", tmp_path / "d2", {})
    html_drafts = list(markup_connector.HtmlConnector().extract(html_ctx))
    html_table = next(d for d in html_drafts if d.kind == "table")
    html_fig = next(d for d in html_drafts if d.kind == "figure")
    assert html_table.fields["heading_path"] == ["Branchline Coupler", "Nominal Dimensions"]
    assert "Nominal Dimensions" in html_table.title
    assert "context_preamble" in html_table.fields
    assert html_fig.fields["heading_path"] == ["Branchline Coupler", "Nominal Dimensions"]


def test_synonyms_universal_textbook_rf_terms() -> None:
    flattened = " ".join(term.lower() for grp in DEFAULT_SYNONYM_GROUPS for term in grp)
    for forbidden in ("rfauto", "ollama", "embedding_concurrent_requests"):
        assert forbidden not in flattened

    nom = expand_terms("名义值")
    assert "nominal" in nom.added_terms

    series = expand_terms("横臂")
    assert "series_w_mm" in series.added_terms

    shunt = expand_terms("竖臂")
    assert "shunt_w_mm" in shunt.added_terms

    bl = expand_terms("90度耦合器")
    assert "branchline" in bl.added_terms or "quadrature hybrid" in bl.added_terms

    width = expand_terms("线宽")
    assert "arm width" in width.added_terms or "trace width" in width.added_terms

    length = expand_terms("臂长")
    assert "arm_len_mm" in length.added_terms and "quarter wave" in length.added_terms


def test_sibling_document_context_boost_lifts_short_nominal_table(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    docs = tmp_path / "docs"
    docs.mkdir()
    store.upsert_root("docs", "docs", str(docs), False, {})

    # Document A: overview in s2 mentions "2.4 GHz branchline coupler", short table in s3 holds nominal numbers.
    rec_a = _make_record(docs, "doc_a.md", "a")
    fid_a = store.upsert_file(rec_a)
    ids_a = store.replace_assets(
        fid_a,
        [
            AssetDraft(kind="document", title="Card A", locator="root", text="Design card A."),
            AssetDraft(
                kind="section",
                title="Overview",
                locator="s2",
                text="This card describes a 2.4 GHz branchline coupler topology on Rogers laminate.",
            ),
            AssetDraft(
                kind="table",
                title="Nominal values",
                locator="s3",
                text="arm_len_mm | 20.5; series_w_mm | 1.87; shunt_w_mm | 1.11",
            ),
        ],
        content_sha256="a" * 64,
        connector_id="test",
        connector_version="1",
    )
    nominal_table_id = ids_a[2]

    # Distractor document B: mentions generic widths/lengths for an unrelated DC-bias block (no 2.4 GHz branchline).
    rec_b = _make_record(docs, "doc_b.md", "b")
    fid_b = store.upsert_file(rec_b)
    ids_b = store.replace_assets(
        fid_b,
        [
            AssetDraft(kind="document", title="Card B", locator="root", text="Bias note B."),
            AssetDraft(kind="section", title="Overview", locator="s2", text="Unrelated DC bias tee layout notes."),
            AssetDraft(
                kind="table",
                title="Nominal values",
                locator="s3",
                text="arm_len_mm | 9.0; series_w_mm | 0.90; shunt_w_mm | 0.45",
            ),
        ],
        content_sha256="b" * 64,
        connector_id="test",
        connector_version="1",
    )
    distractor_table_id = ids_b[2]
    store.commit()

    enc = TokenHashingEncoder()
    embed(store, enc, kinds=("section", "table", "document"))

    texts_map = {
        nominal_table_id: ("table", "Nominal values", "arm_len_mm | 20.5; series_w_mm | 1.87; shunt_w_mm | 1.11", "doc_a.md"),
        distractor_table_id: ("table", "Nominal values", "arm_len_mm | 9.0; series_w_mm | 0.90; shunt_w_mm | 0.45", "doc_b.md"),
    }
    boosts = _sibling_context_boosts(
        store,
        [nominal_table_id, distractor_table_id],
        texts_map,
        "2.4 GHz branchline coupler nominal arm_len_mm",
    )
    assert boosts.get(nominal_table_id, 0.0) >= 0.03
    assert boosts.get(nominal_table_id, 0.0) <= 0.06
    assert boosts.get(distractor_table_id, 0.0) == 0.0

    hits, _ = hybrid_search(
        store,
        SearchQuery(text="2.4 GHz branchline coupler nominal arm_len_mm", kinds=["table"], limit=5),
        encoder=enc,
        mode="hybrid",
    )
    assert hits[0]["asset_id"] == nominal_table_id
    store.close()


def test_query_routing_and_deepening_distribution_check() -> None:
    w_exact = _classify_query_weights("S11 neg_15_db arm_len_mm")
    w_concept = _classify_query_weights("为什么分支线耦合器的谐振频率会偏低")
    w_default = _classify_query_weights("branchline coupler matching")
    assert w_exact[0] > w_default[0] and w_exact[1] < w_default[1]
    assert w_concept[1] > w_default[1] and w_concept[0] < w_default[0]

    assert _should_deepen({"a": 0.08, "b": 0.05, "c": 0.02, "d": 0.01}) is True  # top < 0.12
    assert _should_deepen({"a": 0.31, "b": 0.30, "c": 0.29, "d": 0.29}) is True  # low-conf flat spread
    assert _should_deepen({"a": 0.96, "b": 0.95, "c": 0.94, "d": 0.94}) is False  # high-conf flat spread
    assert _should_deepen({"a": 0.85, "b": 0.20, "c": 0.12, "d": 0.10}) is False  # peaked
    assert _should_deepen({}) is False

    # Prose frequencies like "2.4 GHz" must not trigger exact-ID routing.
    w_freq_prose = _classify_query_weights("What are the nominal dimensions of the 2.4 GHz branchline coupler")
    assert w_freq_prose == w_default


def test_expand_terms_round_robin_and_fold_keys() -> None:
    # Multi-concept query must get aliases from later matched groups without starvation.
    exp = expand_terms(
        "What are the nominal series and shunt arm widths of the 2.4 GHz branchline coupler",
        max_added=8,
    )
    assert any(t in exp.added_terms for t in ("分支线耦合器", "branch-line"))
    assert "名义参数" in exp.added_terms
    assert any(t in exp.added_terms for t in ("series_w_mm", "shunt_w_mm", "arm_len_mm"))

    long_body = "Unique prefix text for a real RF design document section describing impedance matching. " * 4
    texts_map = {
        "doc_id": ("document", "Doc", long_body, "a.log"),
        "sec_id": ("section", "Sec 1", long_body, "a.log"),
        "tpl_marked": ("template", "Tpl A", long_body, "a/meta.yaml"),
        "tpl_unmarked": ("template", "Tpl B", long_body + " extra snapshot details", "b/meta.yaml"),
    }
    doc_keys = set(_fold_keys("doc_id", texts_map, {}))
    sec_keys = set(_fold_keys("sec_id", texts_map, {}))
    assert doc_keys & sec_keys  # document + verbatim section s1 share prose bucket key

    clusters = {"tpl_marked": "canon_id"}
    marked_keys = set(_fold_keys("tpl_marked", texts_map, clusters))
    unmarked_keys = set(_fold_keys("tpl_unmarked", texts_map, clusters))
    assert ("copy of", "canon_id") in marked_keys
    assert marked_keys & unmarked_keys  # MinHash member still shares prefix key with unmarked clone


def test_persistent_inference_cache_hits_with_zero_model_calls(tmp_path: Path) -> None:
    class _CountingEncoder:
        name = "counting-enc-v1"
        dim = HASH_SLOTS

        def __init__(self) -> None:
            self._inner = TokenHashingEncoder()
            self.query_calls = 0

        def encode(self, texts: list[str]) -> list[list[float]]:
            return self._inner.encode(texts)

        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            self.query_calls += len(texts)
            return self._inner.encode_queries(texts)

        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self._inner.encode_passages(texts)

    class _CountingReranker:
        name = "counting-rr-v1"

        def __init__(self) -> None:
            self.calls = 0

        def score(self, query: str, passages: list[str]) -> list[float]:
            self.calls += 1
            return [0.9 if "wilkinson" in p.lower() else 0.1 for p in passages]

    db_path = tmp_path / "cache.sqlite3"
    store = Store.open(db_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    store.upsert_root("docs", "docs", str(docs), False, {})
    rec = _make_record(docs, "guide.md", "c")
    fid = store.upsert_file(rec)
    store.replace_assets(
        fid,
        [
            AssetDraft(kind="section", title="Wilkinson", locator="s1", text="Wilkinson power divider isolation resistor"),
            AssetDraft(kind="section", title="Other", locator="s2", text="General waveguide flange notes"),
        ],
        content_sha256="c" * 64,
        connector_id="test",
        connector_version="1",
    )
    store.commit()

    enc = _CountingEncoder()
    embed(store, enc, kinds=("section",))

    # First query populates persistent inference_cache.
    res1 = vector_rank(store, enc, "wilkinson divider", k=5)
    assert enc.query_calls == 1
    assert res1

    # Second call in a reopened Store hits cache with 0 model invocations!
    store.close()
    store2 = Store.open(db_path)
    enc2 = _CountingEncoder()
    res2 = vector_rank(store2, enc2, "wilkinson divider", k=5)
    assert enc2.query_calls == 0
    assert res2 == res1

    # Reranker cache: first hybrid search scores once, second hits cache with 0 calls!
    rr1 = _CountingReranker()
    hits1, _ = hybrid_search(store2, SearchQuery(text="wilkinson divider", limit=5), encoder=enc2, reranker=rr1)
    assert rr1.calls >= 1
    store2.close()

    store3 = Store.open(db_path)
    enc3 = _CountingEncoder()
    rr2 = _CountingReranker()
    hits2, _ = hybrid_search(store3, SearchQuery(text="wilkinson divider", limit=5), encoder=enc3, reranker=rr2)
    assert enc3.query_calls == 0
    assert rr2.calls == 0
    assert [h["asset_id"] for h in hits2] == [h["asset_id"] for h in hits1]

    # Graceful no-op when inference_cache table is absent on older DBs.
    store3.conn.execute("DROP TABLE inference_cache")
    store3.commit()
    enc4 = _CountingEncoder()
    rr3 = _CountingReranker()
    try:
        hits3, _ = hybrid_search(store3, SearchQuery(text="wilkinson divider", limit=5), encoder=enc4, reranker=rr3)
        assert hits3
        assert enc4.query_calls >= 1
        assert rr3.calls >= 1
    except sqlite3.OperationalError:  # pragma: no cover
        pytest.fail("inference_cache absence must gracefully no-op")
    store3.close()


def test_query_centered_window_centers_on_deep_term() -> None:
    prefix = "filler text alpha beta " * 130  # ~2990 chars
    target = " UNIQUE_RESONANCE_ANCHOR target_metric_value "
    suffix = " trailing noise words " * 100
    body = prefix + target + suffix
    assert len(body) > 4500
    assert body.index("UNIQUE_RESONANCE_ANCHOR") >= 2900

    window = _query_centered_window(body, "UNIQUE_RESONANCE_ANCHOR target_metric_value", max_chars=900)
    assert len(window) <= 900
    assert "UNIQUE_RESONANCE_ANCHOR" in window
    assert "target_metric_value" in window


def test_facets_migration_matches_legacy_semantics(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "facets.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir()
    store.upsert_root("runs", "runs", str(runs), False, {})

    run_defs = [
        ("r1", "wilkinson_power_divider", [2.3, 2.5], "ro4350b", -18.5, -3.2, 3, "openems", 0.2),
        ("r2", "branchline_coupler", [2.3, 2.5], "ro4350b", -21.0, -3.3, 4, "hfss", 0.1),
        ("r3", "wilkinson_power_divider", [5.7, 5.9], "fr4", -14.0, -3.8, 3, "openems", 0.5),
        ("r4", "wilkinson_power_divider", [2.3, 2.5], "ro4350b", -30.0, -3.0, 3, "fake", 0.01),
    ]
    for idx, (rid, tpl, band, sub, s11, s21, ports, tier, cost) in enumerate(run_defs, start=1):
        rec = _make_record(runs, f"{rid}/meta.json", str(idx))
        fid = store.upsert_file(rec)
        store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title=f"run {rid}",
                    locator="run",
                    text=f"{tpl} {tier} s11={s11}",
                    fields={
                        "run_id": rid,
                        "template_family": tpl,
                        "band_ghz": band,
                        "substrate": sub,
                        "n_ports": ports,
                        "fidelity_tier": tier,
                        "channel": tier,
                        "real_solver": tier != "fake",
                        "cost": cost,
                        "params": {"arm_len_mm": 18.0 + idx},
                        "outcome": {"s11_db_max_in_band": s11, "s21_db_mean_in_band": s21},
                    },
                ),
                AssetDraft(
                    kind="eval_point",
                    title=f"{rid} trial 0",
                    locator="t0",
                    text="trial 0",
                    fields={
                        "run_id": rid,
                        "template_family": tpl,
                        "trial_number": 0,
                        "cost": cost + 0.1,
                        "params": {"arm_len_mm": 17.5 + idx},
                        "metrics": {"s11_db_max_in_band": s11 + 1.0},
                    },
                ),
            ],
            content_sha256=(str(idx) * 64)[:64],
            connector_id="test",
            connector_version="1",
        )
    # Add a sensitivity ranking for diagnose._known_templates
    rec_s = _make_record(runs, "sens.json", "9")
    fid_s = store.upsert_file(rec_s)
    store.replace_assets(
        fid_s,
        [
            AssetDraft(
                kind="sensitivity_ranking",
                title="patch sensitivity",
                locator="s1",
                text="patch sensitivity",
                fields={"template": "patch_antenna", "ranking": []},
            )
        ],
        content_sha256="9" * 64,
        connector_id="test",
        connector_version="1",
    )
    store.commit()

    # Capture facets-backed outputs.
    f_find = find_by_spec(store, band_ghz=[2.3, 2.5], s11_max_db=-15.0, substrate="ro4350b")
    f_find_no_band = find_by_spec(store, s11_max_db=-15.0, n_ports=4)
    f_out = outcome_points_pack(store, "wilkinson_power_divider")
    f_tr = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=[2.3, 2.5], substrate="ro4350b", top_k=2)
    f_tr_all = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=[2.3, 2.5], substrate="ro4350b", top_k=5)
    f_ctx = context_pack(store, "2.4 GHz wilkinson ro4350b")
    f_tpls = _known_templates(store)

    # Clear design_facets to exercise legacy fallback path and compare identically.
    store.conn.execute("DELETE FROM design_facets")
    store.commit()

    l_find = find_by_spec(store, band_ghz=[2.3, 2.5], s11_max_db=-15.0, substrate="ro4350b")
    l_find_no_band = find_by_spec(store, s11_max_db=-15.0, n_ports=4)
    l_out = outcome_points_pack(store, "wilkinson_power_divider")
    l_tr = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=[2.3, 2.5], substrate="ro4350b", top_k=2)
    l_tr_all = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=[2.3, 2.5], substrate="ro4350b", top_k=5)
    l_ctx = context_pack(store, "2.4 GHz wilkinson ro4350b")
    l_tpls = _known_templates(store)

    assert [h["asset_id"] for h in f_find["hits"]] == [h["asset_id"] for h in l_find["hits"]]
    assert [h["asset_id"] for h in f_find_no_band["hits"]] == [h["asset_id"] for h in l_find_no_band["hits"]]
    assert f_out == l_out
    assert f_tr == l_tr
    assert f_tr_all == l_tr_all
    assert f_ctx["facets"] == l_ctx["facets"]
    assert [i["source"]["asset_id"] for i in f_ctx["items"]] == [i["source"]["asset_id"] for i in l_ctx["items"]]
    assert f_tpls == l_tpls
    store.close()


def _ref_densify_minima(minima: list[int]) -> tuple[int, ...]:
    n = len(minima)
    if not any(v != _NO_HASH for v in minima):
        return tuple(minima)
    out = list(minima)
    for slot in range(n):
        if out[slot] != _NO_HASH:
            continue
        attempt = 0
        while True:
            digest = hashlib.blake2b(f"{slot}:{attempt}".encode("ascii"), digest_size=4).digest()
            donor = int.from_bytes(digest, "little") % n
            if minima[donor] != _NO_HASH:
                out[slot] = minima[donor]
                break
            attempt += 1
            if attempt > n * 4:
                for offset in range(1, n):
                    cand = (slot + offset) % n
                    if minima[cand] != _NO_HASH:
                        out[slot] = minima[cand]
                        break
                break
    return tuple(out)


def test_dedup_densify_minima_exact_determinism_and_speed() -> None:
    empty = [_NO_HASH] * _PARTITIONS
    assert _densify_minima(empty) == tuple(empty)

    sparse = [_NO_HASH] * _PARTITIONS
    sparse[3] = 101
    sparse[11] = 202
    sparse[27] = 303
    assert _densify_minima(sparse) == _ref_densify_minima(sparse)

    # Warm lookup table once, then verify precomputed path is faster than inner-loop blake2b.
    _densify_minima(sparse)
    t0 = time.perf_counter()
    for _ in range(500):
        _ref_densify_minima(sparse)
    t_ref = time.perf_counter() - t0

    t1 = time.perf_counter()
    for _ in range(500):
        _densify_minima(sparse)
    t_fast = time.perf_counter() - t1
    assert t_fast < t_ref
