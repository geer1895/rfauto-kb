"""Tests for Wave 20A: feature registry, plugin discovery, config [features], and schema v11."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from design_kb.config import LibraryConfig
from design_kb.contracts import AssetDraft
from design_kb.features import (
    BUILTIN_FEATURES,
    FEATURE_BY_ID,
    FeatureSpec,
    _extra_available,
    is_feature_enabled,
    list_features,
    resolve_features,
)
from design_kb.plugins import (
    PLUGIN_ENTRY_POINT_GROUP,
    RfAutoKbGate,
    RfAutoKbHook,
    discover_plugin_features,
    discover_plugins,
    rfauto_kb_gate,
    rfauto_kb_hook,
)
from design_kb.store import SCHEMA_VERSION, Store

EXPECTED_DEFAULT_ON = {
    "retrieval_xray",
    "tree_index",
    "bitemporal_conflicts",
    "failure_radar",
    "em_manifold",
    "knowledge_gap",
    "design_lineage",
    "auto_dossier",
    "pack_signing",
    "sketch_search",
    "formula_normalizer",
    "robustness_atlas",
    "sparam_hygiene",
    "mcp_token_budget",
    "sibling_drilldown",
    "solver_convergence",
    "datasheet_compare",
    "orchestrator_manifest",
    "trajectory_export",
    "rational_fingerprint",
}

EXPECTED_DEFAULT_OFF = {
    "late_chunking",
    "bge_m3_multi_head",
    "visual_page_index",
    "mineru_marker_parser",
    "plot_digitizer",
    "bench_photo_diag",
    "file_watcher",
    "raptor_llm_tree",
    "multi_lib_federation",
    "duckdb_analytics",
    "muvera_fde",
}


# ------------------------------------------------------------ feature registry
def test_builtin_features_exact_set_and_defaults() -> None:
    assert len(BUILTIN_FEATURES) == 31
    assert len(FEATURE_BY_ID) == 31
    on_ids = {s.feature_id for s in BUILTIN_FEATURES if s.default_enabled}
    off_ids = {s.feature_id for s in BUILTIN_FEATURES if not s.default_enabled}
    assert on_ids == EXPECTED_DEFAULT_ON
    assert off_ids == EXPECTED_DEFAULT_OFF
    for spec in BUILTIN_FEATURES:
        assert spec.category
        assert spec.module_path
        assert spec.description_en
        assert spec.description_zh


def test_resolve_features_precedence_and_env_parsing() -> None:
    with patch("design_kb.plugins.registry.discover_plugin_features", return_value=[]):
        defaults = resolve_features(env={})
        assert len(defaults) == 31
        assert defaults["retrieval_xray"] is True
        assert defaults["late_chunking"] is False

        cfg_over = resolve_features(
            overrides={"retrieval_xray": False, "late_chunking": True, "plot_digitizer": True},
            env={},
        )
        assert cfg_over["retrieval_xray"] is False
        assert cfg_over["late_chunking"] is True
        assert cfg_over["plot_digitizer"] is True

        env_over = resolve_features(
            overrides={"retrieval_xray": False, "late_chunking": True},
            env={
                "DKB_FEATURE_RETRIEVAL_XRAY": "YES",
                "DKB_FEATURE_LATE_CHUNKING": "0",
                "DKB_FEATURE_FILE_WATCHER": "on",
                "DKB_FEATURE_PLOT_DIGITIZER": "off",
                "DKB_FEATURE_TREE_INDEX": "false",
                "DKB_FEATURE_BENCH_PHOTO_DIAG": "True",
                "DKB_FEATURE_EM_MANIFOLD": "no",
                "DKB_FEATURE_BGE_M3_MULTI_HEAD": "1",
                "DKB_FEATURE_KNOWLEDGE_GAP": "  ",
            },
        )
        assert env_over["retrieval_xray"] is True
        assert env_over["late_chunking"] is False
        assert env_over["file_watcher"] is True
        assert env_over["plot_digitizer"] is False
        assert env_over["tree_index"] is False
        assert env_over["bench_photo_diag"] is True
        assert env_over["em_manifold"] is False
        assert env_over["bge_m3_multi_head"] is True
        assert env_over["knowledge_gap"] is True  # whitespace ignored -> default

        with pytest.raises(ValueError, match="invalid boolean"):
            resolve_features(env={"DKB_FEATURE_TREE_INDEX": "maybe"})

        with pytest.raises(ValueError, match="must be a boolean"):
            resolve_features(overrides={"tree_index": "true"}, env={})  # type: ignore[dict-item]


def test_unknown_feature_graceful_and_config_rejection(tmp_path: Path) -> None:
    with patch("design_kb.plugins.registry.discover_plugin_features", return_value=[]):
        assert is_feature_enabled("does_not_exist", env={}) is False
        cfg = LibraryConfig(home=tmp_path / "lib")
        assert cfg.feature_enabled("does_not_exist") is False
        with pytest.raises(ValueError, match="non-empty string"):
            cfg.set_feature("   ", True)
        with pytest.raises(ValueError, match="must be a boolean"):
            cfg.set_feature("tree_index", 1)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="unknown feature"):
            cfg.set_feature("does_not_exist", True)


def test_list_features_structure_and_extras_check(tmp_path: Path) -> None:
    cfg = LibraryConfig(home=tmp_path / "lib")
    cfg.features["late_chunking"] = True
    env = {"DKB_FEATURE_FILE_WATCHER": "1"}
    with patch("design_kb.plugins.registry.discover_plugin_features", return_value=[]):
        items = list_features(config=cfg, env=env)
    assert len(items) == 31
    required_keys = {
        "feature_id",
        "category",
        "enabled",
        "default_enabled",
        "source",
        "available",
        "missing_extras",
        "module_path",
        "description_en",
        "description_zh",
        "third_party",
    }
    by_id = {item["feature_id"]: item for item in items}
    for item in items:
        assert set(item.keys()) == required_keys
        assert item["third_party"] is False
        assert isinstance(item["available"], bool)
        assert isinstance(item["missing_extras"], list)

    assert by_id["retrieval_xray"]["source"] == "default"
    assert by_id["late_chunking"]["source"] == "config"
    assert by_id["late_chunking"]["enabled"] is True
    assert by_id["file_watcher"]["source"] == "env"
    assert by_id["file_watcher"]["enabled"] is True

    with patch("design_kb.features.shutil.which", side_effect=lambda cmd: "/bin/marker_single" if cmd == "marker_single" else None):
        assert _extra_available("mineru|marker") is True
        assert _extra_available("mineru") is False
        assert _extra_available("marker") is True


# ------------------------------------------------------------ plugin discovery
def test_plugins_discovery_handles_broken_and_valid_entries(tmp_path: Path) -> None:
    # Existing RFAuto plugin exports must remain untouched.
    assert PLUGIN_ENTRY_POINT_GROUP == "design_kb.plugins"
    assert callable(rfauto_kb_gate) and isinstance(rfauto_kb_hook, RfAutoKbHook)
    assert RfAutoKbGate is not None and RfAutoKbHook is not None

    third_party_spec = FeatureSpec(
        feature_id="vendor_smith_chart",
        category="rf_brain",
        default_enabled=False,
        requires_extras=(),
        module_path="vendor_pkg.smith",
        description_en="Vendor Smith chart plugin.",
        description_zh="第三方史密斯圆图插件。",
    )
    colliding_spec = FeatureSpec(
        feature_id="retrieval_xray",
        category="plugin",
        default_enabled=False,
    )

    class _BadEP:
        name = "broken"
        value = "broken_pkg:plugin"

        def load(self):
            raise RuntimeError("boom on import")

    class _SpecEP:
        name = "vendor"
        value = "vendor_pkg:spec"

        def load(self):
            return {"features": [third_party_spec, colliding_spec]}

    class _FactoryEP:
        name = "factory"
        value = "factory_pkg:make"

        def load(self):
            return lambda: [
                {
                    "feature_id": "factory_helper",
                    "category": "automation",
                    "default_enabled": True,
                    "description_en": "Factory feature.",
                    "description_zh": "工厂特性。",
                },
                {"feature_id": "", "default_enabled": True},  # invalid, skipped
            ]

    with patch(
        "design_kb.plugins.registry.metadata.entry_points",
        return_value=[_BadEP(), _SpecEP(), _FactoryEP()],
    ):
        loaded = discover_plugins()
        assert [p["name"] for p in loaded] == ["vendor", "factory"]
        plugin_specs = discover_plugin_features()
        assert [s.feature_id for s in plugin_specs] == [
            "vendor_smith_chart",
            "retrieval_xray",
            "factory_helper",
        ]
        listed = list_features(config=LibraryConfig(home=tmp_path / "lib"), env={})
        by_id = {item["feature_id"]: item for item in listed}
        assert len(listed) == 33
        assert by_id["vendor_smith_chart"]["third_party"] is True
        assert by_id["factory_helper"]["third_party"] is True
        # Built-in feature must NOT be overwritten by colliding plugin entry.
        assert by_id["retrieval_xray"]["third_party"] is False
        assert by_id["retrieval_xray"]["default_enabled"] is True


# ----------------------------------------------------------- config [features]
def test_config_features_round_trip_and_validation(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    cfg = LibraryConfig(home=home)
    cfg.save()
    raw_empty = cfg.path.read_text(encoding="utf-8")
    assert "[features]" not in raw_empty

    with patch("design_kb.plugins.registry.discover_plugin_features", return_value=[]):
        cfg.set_feature("plot_digitizer", True)
        cfg.set_feature("auto_dossier", False)
        assert cfg.feature_enabled("plot_digitizer") is True
        assert cfg.feature_enabled("auto_dossier") is False

    cfg.save()
    saved_text = cfg.path.read_text(encoding="utf-8")
    assert "[features]" in saved_text
    assert saved_text.index("auto_dossier = false") < saved_text.index("plot_digitizer = true")

    reloaded = LibraryConfig.load(home)
    assert reloaded.features == {"auto_dossier": False, "plot_digitizer": True}

    bad_cfg_home = tmp_path / "bad_lib"
    bad_cfg_home.mkdir()
    (bad_cfg_home / "dkb.toml").write_text('[features]\nauto_dossier = "yes"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="features.auto_dossier"):
        LibraryConfig.load(bad_cfg_home)

    bad_sec_home = tmp_path / "bad_sec"
    bad_sec_home.mkdir()
    (bad_sec_home / "dkb.toml").write_text('features = "oops"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="section 'features'"):
        LibraryConfig.load(bad_sec_home)


# ---------------------------------------------------------- schema v11 & store
def test_schema_v11_fresh_and_v10_lossless_migration(tmp_path: Path) -> None:
    # Fresh v11 database.
    fresh_path = tmp_path / "fresh.sqlite3"
    fresh = Store.open(fresh_path)
    try:
        assert SCHEMA_VERSION == 12
        assert fresh.conn.execute("PRAGMA user_version").fetchone()[0] == 12
        tables = {r[0] for r in fresh.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "asset_sparse_vectors",
            "visual_page_index",
            "tree_summaries",
            "pack_priors",
            "pack_waveform_features",
            "pack_hypergraph",
        }.issubset(tables)
        indexes = {r[0] for r in fresh.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"idx_visual_page_file", "idx_tree_summaries_file"}.issubset(indexes)
        note_cols = {r[1] for r in fresh.conn.execute("PRAGMA table_info(design_notes)")}
        assert {"event_time", "fidelity_tier"}.issubset(note_cols)
    finally:
        fresh.close()

    # Simulate an existing schema v10 database with populated assets, notes, and dense vectors.
    mig_path = tmp_path / "v10.sqlite3"
    store = Store.open(mig_path)
    asset_ids = store.replace_assets(
        "f1",
        [AssetDraft(kind="section", title="Keep me", locator="s1", text="Preserve this text.")],
        content_sha256="sha-keep",
        connector_id="c",
        connector_version="1",
    )
    note_id = store.add_note("Preserved note", [(asset_ids[0], "Preserve")])
    store.set_vector(asset_ids[0], "dense-v1", [0.25, 0.75])
    store.commit()
    store.close()

    # Downgrade schema in-place to v10 shape.
    raw = sqlite3.connect(str(mig_path))
    raw.executescript(
        "DROP TABLE asset_sparse_vectors;"
        "DROP TABLE visual_page_index;"
        "DROP TABLE tree_summaries;"
        "CREATE TABLE design_notes_v10 AS SELECT "
        "note_id, scope_template, scope_band, claim, status, origin, model, "
        "valid_at, invalid_at, valid_from, valid_until, superseded_by, "
        "validated_count, refuted_count, reason, created_at, updated_at FROM design_notes;"
        "DROP TABLE design_notes;"
        "ALTER TABLE design_notes_v10 RENAME TO design_notes;"
        "PRAGMA user_version = 10;"
    )
    raw.commit()
    raw.close()

    migrated = Store.open(mig_path)
    try:
        assert migrated.conn.execute("PRAGMA user_version").fetchone()[0] == 12
        tables = {r[0] for r in migrated.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"asset_sparse_vectors", "visual_page_index", "tree_summaries"}.issubset(tables)
        note_cols = {r[1] for r in migrated.conn.execute("PRAGMA table_info(design_notes)")}
        assert {"event_time", "fidelity_tier"}.issubset(note_cols)
        assert migrated.get_asset(asset_ids[0])["title"] == "Keep me"
        note = migrated.get_note(note_id)
        assert note is not None and note["claim"] == "Preserved note"
        assert note["event_time"] == "" and note["fidelity_tier"] == ""
        assert migrated.vectors("dense-v1") == [(asset_ids[0], [0.25, 0.75])]
    finally:
        migrated.close()


def test_store_v11_helpers_round_trip(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "helpers.sqlite3")
    try:
        a1, a2 = store.replace_assets(
            "f1",
            [
                AssetDraft(kind="section", title="A1", locator="s1", text="one"),
                AssetDraft(kind="section", title="A2", locator="s2", text="two"),
            ],
            content_sha256="h1",
            connector_id="c",
            connector_version="1",
        )

        # Sparse vectors
        store.upsert_sparse_vector(a1, "bge-m3", {"patch": 0.9, "antenna": 0.5})
        store.upsert_sparse_vector(a2, "bge-m3", {"filter": 0.8})
        store.upsert_sparse_vector(a1, "bge-m3", {"patch": 1.0})  # overwrite
        store.upsert_sparse_vector(a1, "splade", {"gain": 0.4})
        assert store.sparse_vectors("bge-m3") == sorted(
            [(a1, {"patch": 1.0}), (a2, {"filter": 0.8})], key=lambda item: item[0]
        )
        assert store.sparse_vectors("bge-m3", asset_ids=[a2]) == [(a2, {"filter": 0.8})]
        assert store.sparse_vectors("bge-m3", asset_ids=[]) == []
        store._delete_assets([a1])
        assert store.sparse_vectors("bge-m3") == [(a2, {"filter": 0.8})]
        assert store.sparse_vectors("splade") == []

        # Visual page index
        store.upsert_visual_page(
            "p2", "file-a", 2, "colpali", b"\x01\x02", width=800, height=1000, n_patches=4, patch_dim=8,
            meta={"dpi": 150},
        )
        store.upsert_visual_page(
            "p1", "file-a", 1, "colpali", b"\x03\x04", width=800, height=1000, n_patches=4, patch_dim=8,
        )
        store.upsert_visual_page(
            "p3", "file-b", 1, "colqwen", b"\x05\x06",
        )
        store.upsert_visual_page(
            "p1", "file-a", 1, "colpali", b"\x09\x09", width=1024, height=1280, n_patches=6, patch_dim=8,
            meta={"dpi": 200},
        )
        pages = store.visual_pages(encoder="colpali", file_id="file-a")
        assert [p["page_id"] for p in pages] == ["p1", "p2"]
        assert pages[0]["patches_blob"] == b"\x09\x09"
        assert pages[0]["meta"] == {"dpi": 200}
        assert pages[0]["width"] == 1024
        assert len(store.visual_pages()) == 3

        # Tree summaries
        store.upsert_tree_summary(
            "n-leaf", "file-a", parent_node_id="n-root", level=0, title="Leaf",
            summary="Leaf summary", child_asset_ids=[a2], metrics={"tokens": 120}, model="det",
        )
        store.upsert_tree_summary(
            "n-root", "file-a", parent_node_id="", level=1, title="Root",
            summary="Root summary", child_asset_ids=[a2], metrics={"nodes": 1}, model="det",
        )
        store.upsert_tree_summary(
            "n-other", "file-b", level=0, title="Other", summary="Elsewhere",
        )
        store.upsert_tree_summary(
            "n-root", "file-a", parent_node_id="", level=1, title="Root updated",
            summary="Updated", child_asset_ids=[a2], metrics={"nodes": 2}, model="llm",
        )
        nodes = store.tree_summaries_for_file("file-a")
        assert [n["node_id"] for n in nodes] == ["n-leaf", "n-root"]
        assert nodes[0]["child_asset_ids"] == [a2]
        assert nodes[1]["title"] == "Root updated"
        assert nodes[1]["metrics"] == {"nodes": 2}
        assert nodes[1]["model"] == "llm"
    finally:
        store.close()


def test_no_silent_dot_design_kb_creation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("DKB_HOME", raising=False)
    # Run feature listing and plugin discovery without touching ~/.design-kb.
    _ = list_features(env={})
    _ = discover_plugins()
    _ = discover_plugin_features()
    _ = resolve_features(env={})
    _ = SimpleNamespace(features={})
    assert not (fake_home / ".design-kb").exists()
    assert not json.dumps(list(FEATURE_BY_ID)).startswith("null")
