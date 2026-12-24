"""Regression tests for Operation Bug-Zero Wave A2 (blind-spot audit fixes)."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from design_kb.causal_graph import (
    build_causal_remediation_graph,
    rebuild_causal_remediation_edges,
    wilson_lcb,
)
from design_kb.citations import verify_citations
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.em_manifold import (
    incremental_update_manifold_index,
    rebuild_em_manifold_index,
    search_em_manifold,
)
from design_kb.pack import export_pack, import_pack
from design_kb.plot_digitizer import infer_plot_axes_from_ocr
from design_kb.search import SearchQuery, rebuild_fts, run_search
from design_kb.store import Store
from design_kb.waveforms import (
    _related_hints,
    encode_f32,
    load_csv_sparams_curves,
    search_by_curve,
    search_by_mask,
    search_by_normalized_shape,
)


def _add_asset(
    store: Store,
    *,
    root_id: str,
    root_dir: Path,
    rel_path: str,
    draft: AssetDraft,
    status: str = "ok",
) -> tuple[str, str]:
    sha = hashlib.sha256(f"{root_id}:{rel_path}:{draft.title}".encode()).hexdigest()
    rec = FileRecord(
        path=root_dir / rel_path,
        rel_path=rel_path,
        name=Path(rel_path).name,
        ext=Path(rel_path).suffix.lstrip(".") or "json",
        size=100,
        mtime_ns=1,
        content_sha256=sha,
        root_id=root_id,
        root_path=root_dir,
    )
    fid = store.upsert_file(rec)
    if status != "ok":
        store.conn.execute("UPDATE files SET status = ? WHERE file_id = ?", (status, fid))
    aid = store.add_asset(fid, draft, content_sha256=sha, connector_id="test", connector_version="1")
    return fid, aid


def _seed_facet(
    store: Store,
    *,
    asset_id: str,
    template: str,
    er: float = 4.4,
    fbw: float = 10.0,
    s11: float = -20.0,
    s21: float = -0.5,
) -> None:
    store.conn.execute(
        "INSERT OR REPLACE INTO design_facets ("
        "asset_id, kind, template, band, substrate, er, h_mm, f_min_ghz, f_max_ghz, "
        "s11_min_db, s21_min_db, s21_max_db, solver, fidelity_tier, n_ports, "
        "params_json, dimensionless_json, updated_at"
        ") VALUES (?, 'design_run', ?, '2.4GHz', 'FR4', ?, 1.6, 2.0, 3.0, ?, ?, ?, 'hfss', 'hfss', 2, '{}', '{}', '2026-01-01T00:00:00+00:00')",
        (asset_id, template, er, s11, s21 - 2.0, s21),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO waveform_features ("
        "asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, n_ports, updated_at"
        ") VALUES (?, 2.45, ?, ?, 10.0, 2, '2026-01-01T00:00:00+00:00')",
        (asset_id, s11, fbw),
    )


def test_p0_em_manifold_excludes_nda_in_index_and_search(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "em.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("nda", "nda", str(nda_dir), True, {})
    try:
        _, pub_id = _add_asset(
            store,
            root_id="pub",
            root_dir=pub_dir,
            rel_path="pub_run.json",
            draft=AssetDraft(kind="design_run", title="pub filter", text="public", fields={"template": "pub_tpl"}),
        )
        _, nda_id = _add_asset(
            store,
            root_id="nda",
            root_dir=nda_dir,
            rel_path="nda_run.json",
            draft=AssetDraft(kind="design_run", title="NDA_SECRET_FILTER", text="secret", fields={"template": "nda_tpl"}),
        )
        _, nda_rule = _add_asset(
            store,
            root_id="nda",
            root_dir=nda_dir,
            rel_path="nda_rule.json",
            draft=AssetDraft(kind="rule", title="NDA_SECRET_RULE pub_tpl FR4", text="do not leak"),
        )
        _seed_facet(store, asset_id=pub_id, template="pub_tpl")
        _seed_facet(store, asset_id=nda_id, template="nda_tpl")
        store.commit()

        assert rebuild_em_manifold_index(store) == 1
        idx_ids = {r[0] for r in store.conn.execute("SELECT asset_id FROM em_manifold_index").fetchall()}
        assert idx_ids == {pub_id}

        # Incremental update must also refuse to materialize NDA rows.
        inc = incremental_update_manifold_index(store, upsert_asset_ids=[nda_id, pub_id])
        assert inc["n_total"] == 1
        idx_ids2 = {r[0] for r in store.conn.execute("SELECT asset_id FROM em_manifold_index").fetchall()}
        assert idx_ids2 == {pub_id}

        for use_idx in (True, False):
            res = search_em_manifold(
                store,
                target_features={"er": 4.4, "fbw_10db_pct": 10.0, "q_loaded": 10.0},
                use_index=use_idx,
            )
            aids = [a["asset_id"] for a in res["analogs"]]
            assert pub_id in aids
            assert nda_id not in aids
            for analog in res["analogs"]:
                assert all(r["asset_id"] != nda_rule for r in analog.get("linked_rules", []))
    finally:
        store.close()


def test_p0_pack_blocks_missing_nda_files_and_mixed_hyperedges(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "pack_nda.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("nda", "nda", str(nda_dir), True, {})
    try:
        _, pub_id = _add_asset(
            store,
            root_id="pub",
            root_dir=pub_dir,
            rel_path="pub.json",
            draft=AssetDraft(
                kind="rule",
                title="PUB_RULE",
                locator="rule:pub",
                text="safe rule",
                fields={"status": "approved"},
            ),
        )
        _, nda_missing_id = _add_asset(
            store,
            root_id="nda",
            root_dir=nda_dir,
            rel_path="moved_nda.json",
            draft=AssetDraft(
                kind="rule",
                title="NDA_MISSING_SENTINEL",
                locator="rule:nda_miss",
                text="secret after move",
                fields={"status": "approved"},
            ),
            status="missing",
        )
        store.upsert_hyperedge({
            "edge_id": "he_pub_only",
            "template": "patch",
            "substrate": "FR4",
            "band_bucket": "2.4GHz",
            "solver": "hfss",
            "fidelity_tier": "hfss",
            "verdict": "PASS",
            "asset_ids": [pub_id],
            "metrics": {"pass_rate": 0.9},
        })
        store.upsert_hyperedge({
            "edge_id": "he_mixed",
            "template": "patch",
            "substrate": "FR4",
            "band_bucket": "2.4GHz",
            "solver": "hfss",
            "fidelity_tier": "hfss",
            "verdict": "FAIL",
            "failure_cluster": "SECRET_MIXED_CLUSTER",
            "asset_ids": [pub_id, nda_missing_id],
            "metrics": {"pass_rate": 0.13},
        })
        store.commit()

        pack_path = tmp_path / "out.dkbpack"
        summary = export_pack(store, pack_path)
        assert summary["counts"]["rules"] == 1
        assert summary["counts"]["hypergraph"] == 1
        with zipfile.ZipFile(pack_path, "r") as zf:
            raw = b"".join(zf.read(name) for name in zf.namelist()).decode("utf-8", errors="replace")
            hg = json.loads(zf.read("hypergraph.json").decode("utf-8"))
        assert "NDA_MISSING_SENTINEL" not in raw
        assert "SECRET_MIXED_CLUSTER" not in raw
        assert len(hg) == 1
        assert hg[0]["metrics"] == {"pass_rate": 0.9}
    finally:
        store.close()


def test_p1_causal_graph_skips_mixed_nda_materialized_edge(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "causal.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("nda", "nda", str(nda_dir), True, {})
    try:
        _, pub_id = _add_asset(
            store,
            root_id="pub",
            root_dir=pub_dir,
            rel_path="pub.json",
            draft=AssetDraft(
                kind="design_run",
                title="pub",
                fields={
                    "template_family": "patch",
                    "causal_receipt": {
                        "symptom_code": "s11_high",
                        "action_key": "inc_slot",
                        "delta_params": {"slot_mm": 0.5},
                        "outcome": "validated",
                    },
                },
            ),
        )
        _, nda_id = _add_asset(
            store,
            root_id="nda",
            root_dir=nda_dir,
            rel_path="nda.json",
            draft=AssetDraft(kind="design_run", title="nda", fields={"template_family": "patch"}),
        )
        store.commit()
        rebuild_causal_remediation_edges(store)
        # Inject a tainted materialized edge containing BOTH pub_id and nda_id.
        store.conn.execute(
            "INSERT INTO causal_remediation_edges ("
            "edge_id, symptom_code, template_family, action_key, delta_params_json, "
            "n_validated, n_refuted, n_total, wilson_lcb, median_margin_gain_db, "
            "source_asset_ids_json, receipt_ids_json, edge_sources_json, updated_at"
            ") VALUES ('tainted', 's11_high', 'patch', 'secret_action', '{}', 5, 0, 5, 0.56, 3.0, ?, '[]', '[]', '2026-01-01T00:00:00+00:00')",
            (json.dumps([pub_id, nda_id]),),
        )
        store.commit()
        graph = build_causal_remediation_graph(store, template="patch", symptom="s11_high", use_materialized=True)
        action_keys = [e["action_key"] for e in graph["edges"]]
        assert "inc_slot" in action_keys
        assert "secret_action" not in action_keys
    finally:
        store.close()


def test_p1_waveforms_and_search_exclude_nda_and_csv_flags_inferred_unit(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "wf.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("nda", "nda", str(nda_dir), True, {})
    try:
        _, pub_id = _add_asset(
            store,
            root_id="pub",
            root_dir=pub_dir,
            rel_path="pub.s2p",
            draft=AssetDraft(kind="s_param", title="PUB_WAVE_MATCH resonator", text="public resonator filter"),
        )
        _, nda_id = _add_asset(
            store,
            root_id="nda",
            root_dir=nda_dir,
            rel_path="nda.s2p",
            draft=AssetDraft(kind="s_param", title="NDA_WAVE_SECRET resonator", text="secret resonator filter"),
        )
        _, nda_rule = _add_asset(
            store,
            root_id="nda",
            root_dir=nda_dir,
            rel_path="nda_hint.md",
            draft=AssetDraft(kind="rule", title="NDA_HINT_SECRET", text="secret hint"),
        )
        curve = encode_f32([-2.0, -15.0, -25.0, -15.0, -2.0])
        s21 = encode_f32([-20.0, -3.0, -0.5, -3.0, -20.0])
        for aid in (pub_id, nda_id):
            store.conn.execute(
                "INSERT INTO waveform_signatures (asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, s11_db, s21_db, meta_json, updated_at) "
                "VALUES (?, 's_param', 2, 2.0, 3.0, 5, 5, ?, ?, '{}', '2026-01-01T00:00:00+00:00')",
                (aid, curve, s21),
            )
        store.conn.execute(
            "INSERT INTO asset_edges (src_id, dst_id, rel, source_method, updated_at) VALUES (?, ?, 'related', 'test', '2026-01-01T00:00:00+00:00')",
            (pub_id, nda_rule),
        )
        store.commit()

        freqs = [2.0e9, 2.25e9, 2.5e9, 2.75e9, 3.0e9]
        vals = [-2.0, -15.0, -25.0, -15.0, -2.0]
        assert [r["asset_id"] for r in search_by_mask(store, f_min_ghz=2.25, f_max_ghz=2.75, s11_max_db=-10.0)] == [pub_id]
        assert [r["asset_id"] for r in search_by_curve(store, freqs, s11_db=vals)] == [pub_id]
        assert [r["asset_id"] for r in search_by_normalized_shape(store, freqs, s11_db=vals)] == [pub_id]
        assert _related_hints(store, pub_id) == []

        hits, total = run_search(store, SearchQuery(text="resonator"))
        assert total == 1
        assert [h["asset_id"] for h in hits] == [pub_id]
        hits_all, total_all = run_search(store, SearchQuery(text="resonator", exclude_nda=False))
        assert total_all == 2
        assert {h["asset_id"] for h in hits_all} == {pub_id, nda_id}

        # Bare CSV frequency header must flag freq_unit_inferred=True + warning.
        csv_path = tmp_path / "bare.csv"
        csv_path.write_text("freq,s11_db\n100,-12\n200,-18\n500,-10\n", encoding="utf-8")
        parsed = load_csv_sparams_curves(csv_path)
        assert parsed["freq_unit_inferred"] is True
        assert any("without explicit unit" in w for w in parsed.get("warnings", []))
    finally:
        store.close()


def test_p1_import_pack_lcb_uses_refuted_count(tmp_path: Path) -> None:
    src = Store.open(tmp_path / "src.sqlite3")
    dst = Store.open(tmp_path / "dst.sqlite3")
    pub_dir = tmp_path / "pub"
    pub_dir.mkdir()
    src.upsert_root("pub", "pub", str(pub_dir), False, {})
    dst.upsert_root("pub", "pub", str(pub_dir), False, {})
    try:
        _, ev_src = _add_asset(
            src,
            root_id="pub",
            root_dir=pub_dir,
            rel_path="ev.md",
            draft=AssetDraft(kind="section", title="ev", text="verified claim quote"),
        )
        # Incoming note: 3 validated, 0 refuted -> high Wilson LCB (~0.4385).
        from design_kb.memory import add_note

        nid_src = add_note(
            src,
            "use stub matching",
            [{"asset_id": ev_src, "quote": "verified claim quote"}],
            scope_template="patch",
            scope_band="2.4GHz",
            origin="person",
        )["note_id"]
        src.conn.execute(
            "UPDATE design_notes SET status = 'approved', validated_count = 3, refuted_count = 0 WHERE note_id = ?",
            (nid_src,),
        )
        src.commit()
        pack_path = tmp_path / "in.dkbpack"
        export_pack(src, pack_path)

        # Local note: 1 validated, 9 refuted -> low Wilson LCB (~0.0179), even though 10 evidence rows exist.
        ev_ids: list[dict[str, str]] = []
        for i in range(10):
            _, e = _add_asset(
                dst,
                root_id="pub",
                root_dir=pub_dir,
                rel_path=f"lev_{i}.md",
                draft=AssetDraft(kind="section", title=f"lev{i}", text=f"local evidence {i}"),
            )
            ev_ids.append({"asset_id": e, "quote": f"local evidence {i}"})
        nid_dst = add_note(
            dst,
            "use stub matching",
            ev_ids,
            scope_template="patch",
            scope_band="2.4GHz",
            origin="person",
        )["note_id"]
        dst.conn.execute(
            "UPDATE design_notes SET status = 'approved', validated_count = 1, refuted_count = 9 WHERE note_id = ?",
            (nid_dst,),
        )
        dst.commit()

        assert wilson_lcb(3, 3) > wilson_lcb(1, 10)
        res = import_pack(dst, pack_path, merge_policy="prefer_verified_higher_lcb")
        assert res["notes_superseded"] == 1
        assert res["notes_skipped"] == 0
    finally:
        src.close()
        dst.close()


def test_p1_ocr_ticks_citations_sign_and_fts_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) OCR axis tick parser must reject "Fig. 3" and "S11 (dB)" and accept only numeric ticks.
    from design_kb import ocr as ocr_mod

    class _Line:
        def __init__(self, text: str, box: tuple[float, float, float, float]) -> None:
            self.text = text
            self.box = box

    class _OcrRes:
        lines = [
            _Line("Fig. 3", (50, 220, 90, 235)),
            _Line("S11 (dB)", (5, 100, 35, 120)),
            _Line("2.0", (40, 210, 60, 225)),
            _Line("3.0", (240, 210, 260, 225)),
            _Line("0 dB", (10, 40, 40, 55)),
            _Line("-30 dB", (10, 190, 45, 205)),
        ]

    img = tmp_path / "fake.png"
    img.write_bytes(b"png")
    monkeypatch.setattr(ocr_mod, "available", lambda: True)
    monkeypatch.setattr(ocr_mod, "recognize", lambda _p: _OcrRes())
    inferred = infer_plot_axes_from_ocr(img, plot_box_px=(50.0, 50.0, 250.0, 200.0))
    assert inferred["available"] is True
    assert inferred["x_ticks_used"] == 2
    assert inferred["y_ticks_used"] == 2
    assert inferred["f_min_ghz"] == pytest.approx(2.0, abs=1e-2)
    assert inferred["f_max_ghz"] == pytest.approx(3.0, abs=1e-2)
    assert inferred["y_min_db"] == pytest.approx(-30.0, abs=0.5)
    assert inferred["y_max_db"] == pytest.approx(0.0, abs=0.5)

    # 2) Citation numeric matching must respect leading minus/plus sign.
    store = Store.open(tmp_path / "cite_fts.sqlite3")
    pub_dir = tmp_path / "pub"
    pub_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    try:
        _, aid = _add_asset(
            store,
            root_id="pub",
            root_dir=pub_dir,
            rel_path="loss.md",
            draft=AssetDraft(kind="section", title="return loss", text="Measured S11 is -10 dB at resonance."),
        )
        store.commit()
        bad = verify_citations(store, [{"asset_id": aid, "quote": "10"}])
        assert bad["verified"] == 0
        assert bad["failed"] == 1
        good = verify_citations(store, [{"asset_id": aid, "quote": "-10"}])
        assert good["verified"] == 1
        assert good["failed"] == 0

        # 3) fts_add must replace old row instead of orphaning duplicate BM25 rows.
        store.fts_add(aid, "alpha", "oldtoken", "")
        store.fts_add(aid, "beta", "newtoken", "")
        store.commit()
        assert store.conn.execute("SELECT COUNT(*) FROM assets_fts WHERE asset_id = ?", (aid,)).fetchone()[0] == 1

        # 4) rebuild_fts must roll back cleanly on bad tags_json.
        store.conn.execute("UPDATE assets SET tags_json = '{bad json' WHERE asset_id = ?", (aid,))
        store.commit()
        with pytest.raises(json.JSONDecodeError):
            rebuild_fts(store)
        # Previous committed FTS row must remain intact after rollback!
        assert store.conn.execute("SELECT COUNT(*) FROM assets_fts WHERE asset_id = ?", (aid,)).fetchone()[0] == 1
    finally:
        store.close()
