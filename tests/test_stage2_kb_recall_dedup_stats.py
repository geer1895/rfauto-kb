"""Stage 2 Wave 1 regression tests for C-9 (canonical dedup/stats) and C-3 (>=95% family recall)."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.dedup import find_duplicates
from design_kb.family_exchange import import_rfpack
from design_kb.search import SearchQuery, hybrid_search, run_stats
from design_kb.store import Store, file_id_for
from design_kb.textutil import match_terms, meaningful, tokenize


def test_c9_canonical_title_preserved_on_content_sha256_collision(tmp_path: Path) -> None:
    st = Store.open(tmp_path / "c9_canon.sqlite3")
    try:
        st.upsert_root("rf", "rf", str(tmp_path), False, {})
        sha = "a" * 64
        f_raw = st.upsert_file(
            FileRecord(
                path=None,
                rel_path="raw_0003.s2p",
                name="raw_0003.s2p",
                ext="s2p",
                size=120,
                mtime_ns=1,
                content_sha256=sha,
                root_id="rf",
                root_path=tmp_path,
            )
        )
        f_copy = st.upsert_file(
            FileRecord(
                path=None,
                rel_path="copy_0003.s2p",
                name="copy_0003.s2p",
                ext="s2p",
                size=120,
                mtime_ns=2,
                content_sha256=sha,
                root_id="rf",
                root_path=tmp_path,
            )
        )
        id_raw = st.replace_assets(
            f_raw,
            [
                AssetDraft(
                    kind="s_param",
                    title="raw_0003.s2p",
                    locator="sweep",
                    text="coupled bandpass filter 5.8 GHz",
                    fields={"source_file": "raw_0003.s2p"},
                    level=Level.PARSED,
                    method="sparam",
                    evidence={"file": "raw_0003.s2p"},
                )
            ],
            content_sha256=sha,
            connector_id="sparam_file",
            connector_version="1",
        )[0]
        id_copy = st.replace_assets(
            f_copy,
            [
                AssetDraft(
                    kind="s_param",
                    title="copy_0003.s2p",
                    locator="sweep",
                    text="copy overwritten text",
                    fields={"source_file": "copy_0003.s2p"},
                    level=Level.PARSED,
                    method="sparam",
                    evidence={"file": "copy_0003.s2p"},
                )
            ],
            content_sha256=sha,
            connector_id="sparam_file",
            connector_version="1",
        )[0]
        st.commit()

        assert id_raw == id_copy
        asset = st.get_asset(id_raw)
        assert asset is not None
        assert asset["title"] == "raw_0003.s2p"
        assert "coupled bandpass filter" in asset["text"]
        assert "copy_0003.s2p" in asset["fields"]["aliases"]
        assert "raw_0003.s2p" in asset["fields"]["source_paths"]
        assert "copy_0003.s2p" in asset["fields"]["source_paths"]

        # Both canonical title and alias remain searchable.
        hits_alias, _ = hybrid_search(st, SearchQuery(text="copy_0003"), mode="word")
        assert any(h["asset_id"] == id_raw for h in hits_alias)
    finally:
        st.close()


def test_c9_dedup_finds_three_duplicate_short_s2p_files(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    docs = tmp_path / "docs"
    home.mkdir()
    docs.mkdir()
    s2p_body = "! Short S2P\n# GHz S DB R 50\n2.4 -18.0 0.0 -0.2 0.0 -0.2 0.0 -18.0 0.0\n"
    for name in ("raw_0001.s2p", "copy_0001.s2p", "backup_0001.s2p"):
        (docs / name).write_text(s2p_body, encoding="utf-8")

    cfg = LibraryConfig(home=home, roots=[RootConfig(name="rf", path=docs)])
    cfg.save()
    runner = CliRunner()
    res = runner.invoke(app, ["--home", str(home), "scan", "--json"])
    assert res.exit_code == 0, res.output
    st = Store.open(home / "dkb.sqlite3")
    try:
        report = find_duplicates(st)
        assert len(report.clusters) > 0
        max_members = max(len(c.members) for c in report.clusters)
        assert max_members == 3
    finally:
        st.close()


def test_c9_stats_by_kind_has_zero_none_bucket(tmp_path: Path) -> None:
    home = tmp_path / "stats_lib"
    home.mkdir()
    st = Store.open(home / "dkb.sqlite3")
    try:
        st.upsert_root("pub", "pub", str(tmp_path), False, {})
        for idx, kind in enumerate(("s_param", "s_param", "design_run", "section")):
            fid = file_id_for("pub", f"item_{idx}.md")
            st.upsert_file(
                FileRecord(
                    path=None,
                    rel_path=f"item_{idx}.md",
                    name=f"item_{idx}.md",
                    ext="md",
                    size=10,
                    mtime_ns=idx + 1,
                    content_sha256=f"sha_{idx}",
                    root_id="pub",
                    root_path=tmp_path,
                )
            )
            st.replace_assets(
                fid,
                [AssetDraft(kind=kind, title=f"t{idx}", locator="p", text=f"body {idx}")],
                content_sha256=f"sha_{idx}",
                connector_id="test",
                connector_version="1",
            )
        st.commit()

        groups = run_stats(st, SearchQuery(), "kind")
        by_val = {g["value"]: g["count"] for g in groups}
        assert None not in by_val
        assert by_val == {"s_param": 2, "design_run": 1, "section": 1}

        runner = CliRunner()
        res = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind", "--json"])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert all(g["value"] is not None for g in payload["groups"])
    finally:
        st.close()


def test_c3_cjk_generic_unigrams_pruned_and_rfpack_metadata_indexed(tmp_path: Path) -> None:
    # Generic CJK unigrams pruned when bigrams exist, while kept alone.
    toks = tokenize("微带滤波器")
    kept = meaningful(toks)
    assert "器" not in kept and "波" not in kept
    assert "微带" in kept and "滤波" in kept
    assert match_terms("波") == ['"波"']

    # Embedded Touchstone comments, port_names, and template_family aliases indexed in rfpack.
    ts_bytes = (
        b"! Custom sapphire resonator cavity\n"
        b"! Port[1] = RF_ALPHA\n"
        b"! Port[2] = RF_BETA\n"
        b"[Version] 2.0\n"
        b"# GHz S DB R 50\n"
        b"[Number of Ports] 2\n"
        b"[Network Data]\n"
        b"5.0 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
        b"6.0 -22.0 0.0 -0.2 0.0 -0.2 0.0 -22.0 0.0\n"
    )
    ts_sha = hashlib.sha256(ts_bytes).hexdigest()
    pack = tmp_path / "meta_idx.rfpack.zip"
    with zipfile.ZipFile(pack, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dut.ts", ts_bytes)
        zf.writestr(
            "manifest.json",
            json.dumps({
                "schema_version": "1.0",
                "bundle_type": "rfauto_rfpack",
                "created_by": "rfauto-helm",
                "template": "coupled_iris_bpf",
                "description": "K-band waveguide septum design",
                "touchstone": "dut.ts",
                "touchstone_sha256": ts_sha,
                "files": {},
            }).encode("utf-8"),
        )
    st = Store.open(":memory:")
    try:
        imp = import_rfpack(st, pack)
        aid = str(imp["asset_id"])
        stored = st.get_asset(aid)
        assert stored is not None
        assert stored["fields"].get("port_names") == {"1": "RF_ALPHA", "2": "RF_BETA"}
        for q_text in ("sapphire resonator", "coupled iris bpf", "septum waveguide", "RF_ALPHA"):
            hits, _ = hybrid_search(st, SearchQuery(text=q_text), mode="word")
            assert any(h["asset_id"] == aid for h in hits), f"missing hit for query: {q_text!r}"
    finally:
        st.close()


def test_c3_500_asset_family_recall_ge_95_percent(tmp_path: Path) -> None:
    """500+ synthetic assets: family recall >= 95% on 100-member family without 500-cap truncation."""
    st = Store.open(tmp_path / "c3_500.sqlite3")
    try:
        st.upsert_root("pub", "pub", str(tmp_path), False, {})
        target_ids: set[str] = set()
        total = 560
        for idx in range(total):
            is_target = idx < 100
            fid = file_id_for("pub", f"doc_{idx:04d}.md")
            st.upsert_file(
                FileRecord(
                    path=None,
                    rel_path=f"doc_{idx:04d}.md",
                    name=f"doc_{idx:04d}.md",
                    ext="md",
                    size=100,
                    mtime_ns=idx + 1,
                    content_sha256=f"c3sha_{idx:04d}",
                    root_id="pub",
                    root_path=tmp_path,
                )
            )
            if is_target:
                title = f"Design Run {idx:03d}"
                text = (
                    f"Wilkinson_Power_Divider template evaluation {idx:03d} "
                    f"RO4350B substrate S11 -22 dB isolation -25 dB at 2.45 GHz."
                )
                kind = "design_run"
            else:
                title = f"Background Item {idx:03d}"
                text = (
                    f"Patch radiator microstrip array element {idx:03d} FR4 board "
                    f"gain 6.2 dBi at 5.8 GHz with coaxial feed."
                )
                kind = "section"
            aid = st.replace_assets(
                fid,
                [AssetDraft(kind=kind, title=title, locator="root", text=text, level=Level.PARSED)],
                content_sha256=f"c3sha_{idx:04d}",
                connector_id="test",
                connector_version="1",
            )[0]
            if is_target:
                target_ids.add(aid)
        st.commit()

        # Verify > 500 cap no longer truncates word search on 560-asset corpus.
        all_hits, _ = hybrid_search(st, SearchQuery(text="wilkinson power divider", limit=600), mode="word")
        found_ids = {h["asset_id"] for h in all_hits}
        recall = len(found_ids & target_ids) / len(target_ids)
        assert recall >= 0.95, f"expected family recall >= 0.95, got {recall:.3f}"
        assert len(found_ids & target_ids) == 100

        # Also verify pool_cap > 500 for unfiltered broad query.
        broad_hits, _ = hybrid_search(st, SearchQuery(text="GHz", limit=560), mode="word")
        assert len(broad_hits) > 500
    finally:
        st.close()


def test_r2_no_sparam_norm_fp_no_nda_merge_and_comment_secret_redaction(tmp_path: Path) -> None:
    # 1. Opposite short .s2p files sharing '# GHz S RI R 50' must NOT cluster as duplicates.
    home = tmp_path / "r2_fp_lib"
    docs = tmp_path / "r2_fp_docs"
    home.mkdir()
    docs.mkdir()
    (docs / "thru_line.s2p").write_text("# GHz S RI R 50\n1.0 0.01 0.0 0.99 0.0 0.99 0.0 0.01 0.0\n", encoding="utf-8")
    (docs / "open_stub.s2p").write_text("# GHz S RI R 50\n1.0 0.99 0.0 0.01 0.0 0.01 0.0 0.99 0.0\n", encoding="utf-8")
    LibraryConfig(home=home, roots=[RootConfig(name="rf", path=docs)]).save()
    res = CliRunner().invoke(app, ["--home", str(home), "scan", "--json"])
    assert res.exit_code == 0, res.output
    st = Store.open(home / "dkb.sqlite3")
    try:
        rep = find_duplicates(st)
        assert rep.clusters == []
    finally:
        st.close()

    # 2. Byte-identical file from an NDA root must NOT leak title/source_paths/tags into public assets/FTS.
    st_nda = Store.open(tmp_path / "r2_nda.sqlite3")
    try:
        st_nda.upsert_root("pub", "pub", str(tmp_path / "pub"), False, {})
        st_nda.upsert_root("nda", "nda", str(tmp_path / "nda"), True, {})
        sha = "b" * 64
        f_pub = st_nda.upsert_file(
            FileRecord(
                path=None, rel_path="raw_0003.s2p", name="raw_0003.s2p", ext="s2p",
                size=100, mtime_ns=1, content_sha256=sha, root_id="pub", root_path=tmp_path / "pub",
            )
        )
        f_nda = st_nda.upsert_file(
            FileRecord(
                path=None, rel_path="SECRET_RADAR.s2p", name="SECRET_RADAR.s2p", ext="s2p",
                size=100, mtime_ns=2, content_sha256=sha, root_id="nda", root_path=tmp_path / "nda",
            )
        )
        aid = st_nda.replace_assets(
            f_pub,
            [AssetDraft(kind="s_param", title="raw_0003.s2p", locator="sweep", text="public sweep", tags=["pub"])],
            content_sha256=sha, connector_id="sparam_file", connector_version="1",
        )[0]
        st_nda.replace_assets(
            f_nda,
            [AssetDraft(kind="s_param", title="SECRET_RADAR.s2p", locator="sweep", text="secret", tags=["classified"])],
            content_sha256=sha, connector_id="sparam_file", connector_version="1",
        )
        st_nda.commit()
        row = st_nda.get_asset(aid)
        assert row is not None
        assert row["title"] == "raw_0003.s2p"
        assert "SECRET_RADAR.s2p" not in json.dumps(row["fields"])
        assert "classified" not in row["tags"]
        # Even excluding NDA filter, FTS must not contain the NDA filename/tag.
        h_sec, _ = hybrid_search(st_nda, SearchQuery(text="SECRET_RADAR", exclude_nda=False), mode="word")
        h_cls, _ = hybrid_search(st_nda, SearchQuery(text="classified", exclude_nda=False), mode="word")
        assert h_sec == [] and h_cls == []
    finally:
        st_nda.close()

    # 3. Embedded Touchstone comments & manifest notes must redact paths and secret tokens.
    ts_dirty = (
        b"! Exported by C:\\Users\\alice\\top_secret\\radar.aedt token=ghp_1234567890\n"
        b"# GHz S DB R 50\n"
        b"2.0 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
        b"3.0 -22.0 0.0 -0.2 0.0 -0.2 0.0 -22.0 0.0\n"
    )
    ts_sha = hashlib.sha256(ts_dirty).hexdigest()
    pack = tmp_path / "dirty_meta.rfpack.zip"
    with zipfile.ZipFile(pack, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dut.s2p", ts_dirty)
        zf.writestr(
            "manifest.json",
            json.dumps({
                "schema_version": "1.0",
                "bundle_type": "rfauto_rfpack",
                "created_by": "rfauto-helm",
                "notes": "Run from C:\\Users\\alice\\private_lab\\sim1 using sk-1234567890",
                "touchstone": "dut.s2p",
                "touchstone_sha256": ts_sha,
                "files": {},
            }).encode("utf-8"),
        )
    st_red = Store.open(":memory:")
    try:
        imp = import_rfpack(st_red, pack)
        asset = st_red.get_asset(str(imp["asset_id"]))
        assert asset is not None
        blob = json.dumps({"text": asset["text"], "comments": asset["fields"].get("comments")})
        for leak in ("alice", "ghp_", "sk-1234"):
            assert leak not in blob, f"unredacted leak {leak!r} in {blob!r}"
    finally:
        st_red.close()
