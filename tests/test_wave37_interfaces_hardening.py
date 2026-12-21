"""Wave 37B regression tests: retrieval, orchestrator, features, RFAuto plugin, MCP & CLI hardening."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from unittest.mock import patch

import anyio
from typer.testing import CliRunner

from design_kb.cli import app as cli_app
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.features import BUILTIN_FEATURES, FEATURE_BY_ID
from design_kb.mcp_budget import (
    _PAGEABLE_LIST_FIELDS,
    _TRIM_TEXT_FIELDS,
    apply_token_budget,
)
from design_kb.mcp_content import validate_result
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES, _collect_asset_ids, build_design_brief
from design_kb.plugins.rfauto import RfAutoKbGate, RfAutoKbHook
from design_kb.search import SearchQuery, _batch_parent_context, _run_search, hybrid_search
from design_kb.store import Store


def _unwrap_tool_result(result: object) -> dict:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return dict(structured)
    raise AssertionError(f"Expected structured_content on {result!r}")


def _add_file(store: Store, root_dir: Path, rel_path: str, sha: str, drafts: list[AssetDraft]) -> list[str]:
    fpath = root_dir / rel_path
    fpath.parent.mkdir(parents=True, exist_ok=True)
    fpath.write_text(f"synthetic:{rel_path}", encoding="utf-8")
    fid = store.upsert_file(
        FileRecord(
            path=fpath,
            rel_path=rel_path,
            name=fpath.name,
            ext=fpath.suffix.lstrip("."),
            size=max(1, fpath.stat().st_size),
            mtime_ns=1_000_000_000,
            content_sha256=sha,
            root_id="r1",
            root_path=root_dir,
        )
    )
    return store.replace_assets(
        fid,
        drafts,
        content_sha256=sha,
        connector_id="text",
        connector_version="1",
    )


def _seed_library(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    home = tmp_path / "lib"
    home.mkdir()
    root_dir = tmp_path / "docs"
    root_dir.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r1", "docs", str(root_dir), False, {})
        eval_ids = _add_file(
            store,
            root_dir,
            "run_summary.json",
            "sha-run",
            [
                AssetDraft(
                    kind="eval_point",
                    title="Wilkinson feasible 1",
                    locator="p1",
                    text="Wilkinson power divider 2.4 GHz on RO4350B S11 -22 dB",
                    fields={
                        "template_family": "wilkinson_power_divider",
                        "band": "2.3-2.5 GHz",
                        "substrate": "RO4350B",
                        "solver": "hfss",
                        "fidelity_tier": "hfss",
                        "feasible": True,
                        "status": "ok",
                        "f_min_ghz": 2.3,
                        "f_max_ghz": 2.5,
                        "s11_max_db": -22.0,
                        "s21_min_db": -3.2,
                        "n_ports": 3,
                        "params": {"arm_len_mm": 19.0, "width_mm": 1.1},
                        "dimensionless": {"fbw_10db_pct": 8.3, "q_loaded": 12.0, "er": 3.48},
                    },
                ),
                AssetDraft(
                    kind="eval_point",
                    title="Wilkinson failed 1",
                    locator="p2",
                    text="Wilkinson power divider mismatch failure S11 -4 dB",
                    fields={
                        "template_family": "wilkinson_power_divider",
                        "band": "2.3-2.5 GHz",
                        "substrate": "RO4350B",
                        "solver": "openems",
                        "fidelity_tier": "openems",
                        "feasible": False,
                        "status": "failed",
                        "f_min_ghz": 2.3,
                        "f_max_ghz": 2.5,
                        "s11_max_db": -4.0,
                        "s21_min_db": -7.5,
                        "n_ports": 3,
                        "params": {"arm_len_mm": 15.0, "width_mm": 0.9},
                    },
                ),
            ],
        )
        rule_ids = _add_file(
            store,
            root_dir,
            "rules.md",
            "sha-rules",
            [
                AssetDraft(
                    kind="rule",
                    title="Mismatch isolation rule",
                    locator="r1",
                    text="Keep isolation resistor centered to avoid return loss degradation.",
                    fields={
                        "id": "R-01",
                        "templates": ["wilkinson_power_divider"],
                        "symptoms": ["poor_return_loss"],
                        "description": "Check quarter-wave length when S11 degrades.",
                    },
                    tags=["wilkinson_power_divider", "poor_return_loss", "return_loss"],
                )
            ],
        )
        _add_file(
            store,
            root_dir,
            "hfss.log",
            "sha-log",
            [
                AssetDraft(
                    kind="log",
                    title="HFSS adaptive convergence",
                    locator="l1",
                    text=(
                        "Target Max Delta S = 0.02\n"
                        "Pass | Tetrahedra | Max Mag. Delta S\n"
                        "1    | 1200       | 0.1000\n"
                        "2    | 1800       | 0.0150\n"
                        "Adaptive solution converged.\n"
                    ),
                )
            ],
        )
        note_id = store.add_note(
            "RO4350B matched well at 2.4 GHz.",
            [(eval_ids[0], "S11 -22 dB")],
            scope_template="wilkinson_power_divider",
        )
        store.set_note_status(note_id, "approved")
        store.commit()
    finally:
        store.close()
    return home, root_dir, {"good": eval_ids[0], "bad": eval_ids[1], "rule": rule_ids[0]}


# ------------------------------------------------------------------ features.py
def test_all_30_feature_module_paths_resolvable() -> None:
    assert len(BUILTIN_FEATURES) == 30
    assert FEATURE_BY_ID["retrieval_xray"].module_path == "design_kb.search"
    assert FEATURE_BY_ID["sketch_search"].module_path == "design_kb.waveforms"
    missing = [
        (spec.feature_id, spec.module_path)
        for spec in BUILTIN_FEATURES
        if not spec.module_path or importlib.util.find_spec(spec.module_path) is None
    ]
    assert missing == [], f"Unresolvable feature module paths: {missing}"


# ------------------------------------------------------------------ orchestrator.py
def test_explicit_tool_categories_match_live_mcp_tools(tmp_path: Path) -> None:
    home, _root_dir, _meta = _seed_library(tmp_path)
    removed = {
        "dkb_solver_convergence",
        "dkb_datasheet_compare",
        "dkb_rational_fingerprint",
        "dkb_orchestrator_manifest",
        "dkb_bench",
    }
    assert removed.isdisjoint(_EXPLICIT_TOOL_CATEGORIES)
    assert _EXPLICIT_TOOL_CATEGORIES["dkb_manifest"] == "orchestration"
    assert _EXPLICIT_TOOL_CATEGORIES["dkb_convergence"] == "rf_brain"
    assert _EXPLICIT_TOOL_CATEGORIES["dkb_compare_parts"] == "rf_brain"

    async def exercise() -> None:
        server = build_server(home, profile="full")
        live_tools = {t.name for t in await server.list_tools()}
        assert set(_EXPLICIT_TOOL_CATEGORIES) == live_tools

    anyio.run(exercise)


def test_build_design_brief_collects_only_real_citations(tmp_path: Path) -> None:
    home, _root_dir, meta = _seed_library(tmp_path)
    store = Store.open(home / "dkb.sqlite3")
    try:
        # _collect_asset_ids must never treat arbitrary Sequence[str] as asset_ids.
        sink: list[str] = []
        seen: set[str] = set()
        _collect_asset_ids(["RO4350B", "FR4"], sink, seen)
        assert sink == []

        fake_ds = {
            "parts": ["RO4350B", "FR4"],
            "metrics": ["dk", "df"],
            "matrix": {
                "dk": {
                    "RO4350B": {
                        "value": 3.48,
                        "asset_id": "ds_primary_1",
                        "all_values": [
                            {"value": 3.48, "asset_id": "ds_primary_1"},
                            {"value": 3.66, "asset_id": "ds_alt_2"},
                        ],
                    },
                    "FR4": None,
                }
            },
            "conflicts": [
                {
                    "part": "RO4350B",
                    "metric": "dk",
                    "asset_ids": ["ds_primary_1", "ds_conflict_3"],
                }
            ],
        }
        fake_risk = {
            "overall_risk": "moderate",
            "warnings": [
                {
                    "archetype_id": "a1",
                    "citations": [{"asset_id": "risk_cit_1"}],
                    "linked_rules": [{"asset_id": "risk_rule_2"}],
                }
            ],
        }
        with (
            patch("design_kb.datasheet_compare.compare_parts", return_value=fake_ds),
            patch("design_kb.failure_radar.check_candidate_risk", return_value=fake_risk),
        ):
            brief = build_design_brief(
                store,
                template="wilkinson_power_divider",
                band="2.3-2.5 GHz",
                candidate_params={"arm_len_mm": 15.0, "width_mm": 0.9},
                part_names=["RO4350B", "FR4"],
            )
        cits = set(brief["citations"])
        assert {
            "ds_primary_1",
            "ds_alt_2",
            "ds_conflict_3",
            "risk_cit_1",
            "risk_rule_2",
            meta["bad"],
        }.issubset(cits)
        for non_id in ("RO4350B", "FR4", "dk", "df"):
            assert non_id not in cits
    finally:
        store.close()


# ------------------------------------------------------------------ search.py
def test_search_drilldown_deepening_blind_spot_and_no_reappend(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    home.mkdir()
    root_dir = tmp_path / "docs"
    root_dir.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r1", "docs", str(root_dir), False, {})
        primary_ids = _add_file(
            store,
            root_dir,
            "guide.md",
            "sha-guide",
            [
                AssetDraft(
                    kind="section",
                    title="Alpha filter guide overview",
                    locator="s1",
                    text="Alpha filter resonator coupling note.",
                ),
                AssetDraft(
                    kind="section",
                    title="Alpha filter detail sibling",
                    locator="s2",
                    text="Detailed filter substrate stackup thickness value 0.508 mm.",
                ),
            ],
        )
        # Add extra candidate docs so deepening actually has more fused items to read.
        _add_file(
            store,
            root_dir,
            "extra.md",
            "sha-extra",
            [
                AssetDraft(
                    kind="section",
                    title=f"Alpha filter note {i}",
                    locator=f"e{i}",
                    text=f"Alpha filter matching entry number {i}.",
                )
                for i in range(25)
            ],
        )
        store.commit()

        drilled_id = primary_ids[1]
        score_calls: list[list[str]] = []

        class FakeReranker:
            name = "fake-rerank"

            def score(self, query: str, passages: list[str]) -> list[float]:
                out: list[float] = []
                for p in passages:
                    # Drilled sibling sits in the [0.12, 0.15) blind spot.
                    if "stackup thickness" in p:
                        out.append(0.13)
                    elif "entry number 24" in p:
                        out.append(0.90)
                    else:
                        out.append(0.05)
                score_calls.append(passages)
                return out

        def _fake_drill(_store, _seed_ids, *, texts_map, **_kwargs):
            texts_map[drilled_id] = (
                "section",
                "Alpha filter detail sibling",
                "Detailed filter substrate stackup thickness value 0.508 mm.",
                "guide.md",
            )
            return [drilled_id]

        from design_kb.vectors import TokenHashingEncoder, embed

        enc = TokenHashingEncoder()
        embed(store, enc, ("section",))
        with patch("design_kb.search._drilldown_siblings", side_effect=_fake_drill):
            hits, _total = hybrid_search(
                store,
                SearchQuery(text="alpha filter", limit=5),
                encoder=enc,
                reranker=FakeReranker(),
                mode="hybrid",
            )
        # Deepening MUST have triggered despite the 0.13 drilled sibling!
        assert len(score_calls) >= 2
        # Dropped drilled sibling must NOT be re-appended with rr_val=None in the tail loop.
        assert all(hit["asset_id"] != drilled_id for hit in hits)
        # Verify full pool also never re-appends drilled_id with rr_val=None.
        with patch("design_kb.search._drilldown_siblings", side_effect=_fake_drill):
            full_hits, _ = hybrid_search(
                store,
                SearchQuery(text="alpha filter", limit=30),
                encoder=enc,
                reranker=FakeReranker(),
                mode="hybrid",
            )
        assert all(hit["asset_id"] != drilled_id for hit in full_hits)
    finally:
        store.close()


def test_search_stage1_offset_over_60_relaxes_instead_of_empty(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    home.mkdir()
    root_dir = tmp_path / "docs"
    root_dir.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r1", "docs", str(root_dir), False, {})
        # Build 100 docs matching commonfiller, 62 matching anchoralpha, and 4 matching anchorbeta.
        # Stage-1 returns 62 rows for anchoralpha (>= old cap 60, < real need_rows=70).
        drafts = [
            AssetDraft(
                kind="section",
                title=f"Coupler doc {i}",
                locator=f"s{i}",
                text=(
                    "microstrip coupler design note commonfiller "
                    + ("anchoralpha " if i < 62 else "")
                    + ("anchorbeta " if i < 4 else "")
                ),
            )
            for i in range(100)
        ]
        _add_file(store, root_dir, "bulk.md", "sha-bulk", drafts)
        store.commit()

        from design_kb.textutil import match_terms

        fts_meta: dict[str, object] = {}
        terms = match_terms("commonfiller anchoralpha anchorbeta")
        by_raw = {t.rstrip("*").strip('"'): t for t in terms}
        fake_plan = (
            [by_raw["anchoralpha"]],
            {
                by_raw["anchoralpha"]: 62,
                by_raw["anchorbeta"]: 4,
                by_raw["commonfiller"]: 100,
            },
            100,
        )
        with patch("design_kb.search._high_idf_plan", return_value=fake_plan):
            hits, total = _run_search(
                store,
                SearchQuery(text="commonfiller anchoralpha anchorbeta", limit=10, offset=60),
                _turbo_min_assets=1,
                _fts_meta=fts_meta,
            )
        # With need_rows=70 (> 62), Stage-1 must relax to Stage-2 over all 100 matching docs.
        assert fts_meta.get("fts_stage") == "stage2_full"
        assert total == 100
        assert len(hits) == 10
    finally:
        store.close()


def test_batch_parent_context_deterministic_order(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    home.mkdir()
    root_dir = tmp_path / "docs"
    root_dir.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r1", "docs", str(root_dir), False, {})
        ids = _add_file(
            store,
            root_dir,
            "multi.md",
            "sha-multi",
            [
                AssetDraft(
                    kind="document",
                    title="Doc Z",
                    locator="d_z",
                    text="Overview document Z with sufficient length to avoid short header penalty.",
                ),
                AssetDraft(
                    kind="document",
                    title="Doc A",
                    locator="d_a",
                    text="Overview document A with sufficient length to avoid short header penalty.",
                ),
                AssetDraft(
                    kind="section",
                    title="Target Section",
                    locator="s5",
                    text="Short target text.",
                ),
            ],
        )
        store.commit()
        expected_first_id = min(ids[0], ids[1])
        expected_title = "Doc Z" if expected_first_id == ids[0] else "Doc A"
        texts_map = {ids[2]: ("section", "Target Section", "Short target text.", "multi.md")}
        ctx = _batch_parent_context(store, [ids[2]], texts_map)
        assert expected_title in ctx[ids[2]]
    finally:
        store.close()


# ------------------------------------------------------------------ plugins/rfauto.py
def test_rfauto_plugin_readonly_limit_clamp_and_bool_like(tmp_path: Path) -> None:
    home, _root_dir, _meta = _seed_library(tmp_path)
    hook = RfAutoKbHook()
    gate = RfAutoKbGate()

    uris_seen: list[str] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        uris_seen.append(str(database))
        return real_connect(database, *args, **kwargs)

    with patch("design_kb.plugins.rfauto.sqlite3.connect", side_effect=spy_connect):
        pre = hook.on_event(
            "pre_solve",
            {"dkb_home": str(home), "template": "wilkinson_power_divider", "limit": -5},
        )
        gate_res = gate.check({"dkb_home": str(home), "template": "wilkinson_power_divider"})

    assert pre["ok"] is True and pre["skipped"] is False
    # Clamped negative limit returns at least 1 approved note (not SQL LIMIT -5 returning all).
    assert len(pre["approved_notes"]) == 1
    assert gate_res == {"rfauto_kb_applicable": True, "rfauto_kb_has_prior": True}
    assert all(type(v) is bool for v in gate_res.values())
    assert len(uris_seen) == 2
    assert all("mode=ro" in uri and "immutable=1" not in uri for uri in uris_seen)

    # Emulate numpy.bool_ without requiring numpy.
    class bool_:
        def __init__(self, val: bool) -> None:
            self._v = val

        def __bool__(self) -> bool:
            return self._v

    np_false = gate.check({"dkb_home": str(home), "physics_verified": bool_(False)})
    assert np_false == {"rfauto_kb_applicable": True, "rfauto_kb_physics_verified": False}
    assert all(type(v) is bool for v in np_false.values())

    py_false = gate.check({"dkb_home": str(home), "physics_verified": False})
    assert py_false == {"rfauto_kb_applicable": True, "rfauto_kb_physics_verified": False}
    assert all(type(v) is bool for v in py_false.values())


# ------------------------------------------------------------------ mcp_budget.py
def test_mcp_budget_fields_nested_compaction_and_honest_truncated() -> None:
    assert {"records", "designs", "conflicts"}.issubset(_PAGEABLE_LIST_FIELDS)
    assert {"markdown", "latex_tables", "svg_summary"}.issubset(_TRIM_TEXT_FIELDS)

    # 1. Nested sections / matrix / xray.candidates compaction + records/designs/conflicts.
    long_md = "RF dossier analysis paragraph. " * 40
    payload = {
        "ok": True,
        "records": [{"asset_id": f"rec{i}", "snippet": long_md} for i in range(10)],
        "designs": [{"asset_id": f"des{i}", "body": long_md} for i in range(6)],
        "conflicts": [{"asset_id": f"cnf{i}", "text": long_md} for i in range(6)],
        "markdown": long_md,
        "latex_tables": long_md,
        "svg_summary": long_md,
        "xray": {"candidates": [{"asset_id": f"x{i}", "snippet": long_md} for i in range(12)]},
        "sections": {
            "failure_radar": {
                "status": "ok",
                "archetypes": [{"asset_id": f"a{i}", "text": long_md} for i in range(8)],
            }
        },
        "matrix": {
            f"m{i}": {"RO4350B": {"value": float(i), "snippet": long_md}}
            for i in range(10)
        },
    }
    compacted = apply_token_budget(payload, max_tokens=500)
    assert compacted["_budget"]["truncated"] is True
    assert compacted["_budget"]["omitted_items"] > 0
    assert len(compacted["markdown"]) <= 240
    assert len(compacted["xray"]["candidates"]) < 12
    assert len(compacted["sections"]["failure_radar"]["archetypes"]) < 8
    assert len(compacted["matrix"]) < 10

    # 2. Honest truncated=False when nothing could be trimmed or omitted.
    unshrinkable = {"ok": True, "code": "X" * 400, "number": 42}
    res_un = apply_token_budget(unshrinkable, max_tokens=50)
    assert "_budget" in res_un
    assert res_un["_budget"]["omitted_items"] == 0
    assert res_un["_budget"]["truncated"] is False


# ------------------------------------------------------------------ mcp_server.py
def test_mcp_server_live_store_brief_args_compat_guard_and_antenna_ok(tmp_path: Path) -> None:
    home, root_dir, _meta = _seed_library(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("no access", encoding="utf-8")

    async def exercise() -> None:
        server = build_server(home, profile="full")

        # Confirm the 4 Wave-34 tools reuse live store instead of _open_home_readonly.
        with patch(
            "design_kb.service._open_home_readonly",
            side_effect=AssertionError("must reuse live store"),
        ):
            manifest = _unwrap_tool_result(await server.call_tool("dkb_manifest", {"include_tools": True}))
            assert manifest["ok"] is True

            brief = _unwrap_tool_result(
                await server.call_tool(
                    "dkb_design_brief",
                    {
                        "template": "wilkinson_power_divider",
                        "band": "2.3-2.5 GHz",
                        "target_features": {"fbw_10db_pct": 8.0, "q_loaded": 12.0},
                        "candidate_params": {"arm_len_mm": 15.0, "width_mm": 0.9},
                    },
                )
            )
            assert brief["ok"] is True
            assert brief["sections"]["em_manifold"]["query_source"] == "caller_target_features"
            assert "candidate_risk" in brief["sections"]["failure_radar"]
            assert validate_result("dkb_design_brief", brief) == []

            conv = _unwrap_tool_result(await server.call_tool("dkb_convergence", {"solver": "auto"}))
            assert conv["ok"] is True

            cmp_res = _unwrap_tool_result(
                await server.call_tool("dkb_compare_parts", {"names": ["RO4350B", "FR4"]})
            )
            assert cmp_res["ok"] is True

        # dkb_compat rejects outside-root folders, allows registered roots.
        denied = _unwrap_tool_result(await server.call_tool("dkb_compat", {"folder": str(outside)}))
        assert denied["ok"] is False and "outside registered roots" in denied["error"]
        allowed = _unwrap_tool_result(await server.call_tool("dkb_compat", {"folder": str(root_dir)}))
        assert allowed["ok"] is True

        # dkb_antenna_patterns reports ok=False when asset_id is missing (found=False).
        missing_ant = _unwrap_tool_result(
            await server.call_tool("dkb_antenna_patterns", {"asset_id": "nonexistent_ant_id"})
        )
        assert missing_ant["found"] is False
        assert missing_ant["ok"] is False

    anyio.run(exercise)


# ------------------------------------------------------------------ cli/design.py & AGENTS.md
def test_sparam_hygiene_nonexistent_path_exits_2_without_creating_db(tmp_path: Path) -> None:
    empty_home = tmp_path / "fresh_home"
    missing_file = tmp_path / "missing" / "filter.s2p"
    runner = CliRunner()
    res = runner.invoke(cli_app, ["--home", str(empty_home), "sparam-hygiene", str(missing_file)])
    assert res.exit_code == 2
    assert not (empty_home / "dkb.sqlite3").exists()

    # Bare filename with .s2p extension also exits 2 without creating DB.
    res_bare = runner.invoke(cli_app, ["--home", str(empty_home), "sparam-hygiene", "ghost.s2p"])
    assert res_bare.exit_code == 2
    assert not (empty_home / "dkb.sqlite3").exists()


def test_agents_md_cli_flags_and_lf_no_bom() -> None:
    agents_path = Path(__file__).resolve().parent.parent / "AGENTS.md"
    raw = agents_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert "dkb demo --folder /path/to/demo" in text
    assert "dkb demo --dir" not in text
    assert "dkb --home /path/to/lib eval --set FILE --json" in text
    assert "dkb --home /path/to/lib eval FILE --json" not in text
