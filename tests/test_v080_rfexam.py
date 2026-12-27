"""v0.8.0 contract tests for Contract §42 C-080KB-RFEXAM.

Covers:
- IDEA-41: Wavelength/frequency scale-invariant waveform retrieval (mask/service/CLI/MCP/Web)
- IDEA-98: Complex impedance / Smith-region retrieval (reactance_sign, gamma_target, gamma_radius)
- IDEA-42: Contract-on-ingest lightweight quality tagging (passivity_ok, reciprocity_ok, detected_active, freq_span_ghz)
- IDEA-46: NDA-filtered negative priors (failed design_run post-mortems) in context_pack & prior_export
- IDEA-94: Structured tradeoff_matrix in compare_parts
- IDEA-96: NDA-safe component-to-board lineage BFS in causal_graph (+ MCP dkb_design_lineage)
- IDEA-97: Run-to-run geometric, S-parameter & contract verdict physical diff in compare
- IDEA-44: BEIR-aligned nDCG@10 (true cutoff 10) & unanswerable_abstention_rate in eval.py
- Hard invariants: version 0.8.0, SCHEMA_VERSION=15, 2 core deps, 87 top-level modules, MCP 7 / 56== 52== 52
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import threading
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.causal_graph import component_lineage
from design_kb.cli import app
from design_kb.compare import compare_assets, diff_design_runs
from design_kb.context import context_pack
from design_kb.contract_bridge import _extract_summary
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord
from design_kb.datasheet_compare import compare_parts
from design_kb.eval import diff_reports, evaluate, load_cases
from design_kb.prior_export import build_prior_spec
from design_kb.service import waveform_search
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.waveforms import extract_waveform_signature, search_by_mask, store_signature

REPO_ROOT = Path(__file__).resolve().parents[1]


def _add_asset(
    store: Store,
    root_name: str,
    root_path: Path,
    rel: str,
    drafts: list[AssetDraft],
    *,
    sha: str,
    nda: bool = False,
) -> list[str]:
    store.upsert_root(root_name, root_name, str(root_path), nda, {})
    target = root_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text("# synthetic fixture\n", encoding="utf-8")
    stat = target.stat()
    rec = FileRecord(
        path=target,
        rel_path=rel,
        name=target.name,
        ext=target.suffix.lstrip("."),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256=sha,
        root_id=root_name,
        root_path=root_path,
    )
    return store.replace_assets(
        store.upsert_file(rec),
        drafts,
        content_sha256=sha,
        connector_id="test",
        connector_version="1",
    )


def _seed_filter_signature(
    store: Store,
    root_path: Path,
    rel: str,
    *,
    f_center_ghz: float,
    bw_frac: float,
    sha: str,
    phase_rad: float | None = None,
    nda: bool = False,
    root_name: str = "pub",
) -> str:
    n_pts = 41
    f_lo = f_center_ghz * (1.0 - 0.25)
    f_hi = f_center_ghz * (1.0 + 0.25)
    freqs_hz = [(f_lo + (f_hi - f_lo) * i / (n_pts - 1)) * 1e9 for i in range(n_pts)]
    half_bw = 0.5 * f_center_ghz * bw_frac
    s11_db = [
        -22.0 if abs((f / 1e9) - f_center_ghz) <= half_bw else -4.0
        for f in freqs_hz
    ]
    s21_db = [
        -1.2 if abs((f / 1e9) - f_center_ghz) <= half_bw else -25.0
        for f in freqs_hz
    ]
    s11_ph = [phase_rad] * n_pts if phase_rad is not None else None
    ids = _add_asset(
        store,
        root_name,
        root_path,
        rel,
        [AssetDraft(kind="s_param", title=rel, locator="root", text=f"filter {f_center_ghz} GHz")],
        sha=sha,
        nda=nda,
    )
    sig = extract_waveform_signature(
        freqs_hz,
        s11_db=s11_db,
        s21_db=s21_db,
        s11_phase_rad=s11_ph,
        n_ports=2,
    )
    assert sig is not None
    # Override resonance meta explicitly so scale-factor math is exact.
    sig["meta"]["s11_min_freq_ghz"] = f_center_ghz
    store_signature(store, ids[0], sig, kind="s_param")
    store.commit()
    return ids[0]


# ----------------------------------------------------------------- IDEA-41
def test_idea41_scale_invariant_waveform_search_all_surfaces(tmp_path: Path) -> None:
    lib_home = tmp_path / "lib"
    lib_home.mkdir()
    root = tmp_path / "pub"
    store = Store.open(lib_home / "dkb.sqlite3")
    proto_id = _seed_filter_signature(
        store, root, "filter_3p5g.s2p", f_center_ghz=3.5, bw_frac=0.10, sha="a" * 64
    )
    _seed_filter_signature(
        store, tmp_path / "nda", "secret_3p5g.s2p", f_center_ghz=3.5, bw_frac=0.10, sha="b" * 64,
        nda=True, root_name="nda",
    )

    # Default allow_out_of_band=False & scale_invariant=False strictly excludes 10 GHz query.
    assert search_by_mask(
        store, f_min_ghz=9.5, f_max_ghz=10.5, s11_max_db=-10.0, s21_min_db=-3.0
    ) == []

    # scale_invariant=True retrieves 3.5 GHz prototype for both 10 GHz and 28 GHz masks.
    hits_10g = search_by_mask(
        store,
        f_min_ghz=9.5,
        f_max_ghz=10.5,
        s11_max_db=-10.0,
        s21_min_db=-3.0,
        scale_invariant=True,
    )
    assert len(hits_10g) == 1
    assert hits_10g[0]["asset_id"] == proto_id
    assert hits_10g[0]["satisfied"] is True
    assert hits_10g[0]["scale_invariant"] is True
    assert hits_10g[0]["scale_factor"] == pytest.approx(10.0 / 3.5, rel=1e-4)

    hits_28g = waveform_search(
        store,
        f_min_ghz=26.6,
        f_max_ghz=29.4,
        s11_max_db=-10.0,
        s21_min_db=-3.0,
        scale_invariant=True,
    )
    assert hits_28g["scale_invariant"] is True
    assert hits_28g["total"] == 1
    assert hits_28g["hits"][0]["scale_factor"] == pytest.approx(28.0 / 3.5, rel=1e-4)
    store.close()

    # CLI wave-search --scale-invariant
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--home", str(lib_home),
            "wave-search",
            "--f-min", "9.5", "--f-max", "10.5",
            "--s11-max=-10", "--s21-min=-3",
            "--scale-invariant", "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    cli_payload = json.loads(res.output)
    assert cli_payload["total"] == 1
    assert cli_payload["hits"][0]["scale_factor"] == pytest.approx(10.0 / 3.5, rel=1e-4)

    # MCP dkb_wave_search(scale_invariant=True)
    from design_kb.mcp_server import build_server

    server = build_server(lib_home, profile="compact")
    tool = server._tool_manager._tools["dkb_wave_search"]
    mcp_res = tool.fn(
        f_min_ghz=9.5, f_max_ghz=10.5, s11_max_db=-10.0, s21_min_db=-3.0, scale_invariant=True
    )
    assert mcp_res["ok"] is True
    assert mcp_res["total"] == 1
    assert mcp_res["hits"][0]["scale_factor"] == pytest.approx(10.0 / 3.5, rel=1e-4)

    # Web /api/wave-search?scale_invariant=1
    from design_kb.web.server import build_app

    httpd, wstore = build_app(lib_home, port=0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/wave-search?f_min=9.5&f_max=10.5&s11_max=-10&s21_min=-3&scale_invariant=1")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert len(body["results"]) == 1
        assert body["results"][0]["scale_factor"] == pytest.approx(10.0 / 3.5, rel=1e-4)
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        wstore.close()


# ----------------------------------------------------------------- IDEA-98
def test_idea98_complex_impedance_smith_region_retrieval(tmp_path: Path) -> None:
    root = tmp_path / "pub"
    store = Store.open(tmp_path / "dkb.sqlite3")
    ind_id = _seed_filter_signature(
        store, root, "ind.s2p", f_center_ghz=2.4, bw_frac=0.10, sha="1" * 64, phase_rad=math.pi / 3.0
    )
    cap_id = _seed_filter_signature(
        store, root, "cap.s2p", f_center_ghz=2.4, bw_frac=0.10, sha="2" * 64, phase_rad=-math.pi / 3.0
    )
    _seed_filter_signature(
        store, root, "mag_only.s2p", f_center_ghz=2.4, bw_frac=0.10, sha="3" * 64, phase_rad=None
    )

    ind_hits = search_by_mask(store, f_min_ghz=2.35, f_max_ghz=2.45, reactance_sign="inductive")
    assert [h["asset_id"] for h in ind_hits] == [ind_id]
    assert ind_hits[0]["smith_region"]["reactance_sign"] == "inductive"

    cap_hits = search_by_mask(store, f_min_ghz=2.35, f_max_ghz=2.45, reactance_sign="capacitive")
    assert [h["asset_id"] for h in cap_hits] == [cap_id]
    assert cap_hits[0]["smith_region"]["reactance_sign"] == "capacitive"

    mag = 10.0 ** (-22.0 / 20.0)
    t_ind = (mag * math.cos(math.pi / 3.0), mag * math.sin(math.pi / 3.0))
    rad_hits = search_by_mask(
        store, f_min_ghz=2.35, f_max_ghz=2.45, gamma_target=t_ind, gamma_radius=0.05
    )
    assert [h["asset_id"] for h in rad_hits] == [ind_id]
    assert rad_hits[0]["gamma_distance"] <= 0.05

    with pytest.raises(ValueError, match="reactance_sign"):
        search_by_mask(store, f_min_ghz=2.3, f_max_ghz=2.5, reactance_sign="invalid")
    store.close()


# ----------------------------------------------------------------- IDEA-42
def test_idea42_contract_on_ingest_quality_tags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary = _extract_summary({
        "overall_status": "WARN",
        "forensics_clean": False,
        "results": [
            {"rule_id": "checks.forensics.passivity", "status": "FAIL"},
            {"rule_id": "checks.forensics.reciprocity", "status": "PASS"},
        ],
        "metadata": {
            "detected_active": True,
            "f_min_ghz": 1.0,
            "f_max_ghz": 6.0,
            "root_causes": ["ACTIVE_DEVICE_GAIN"],
        },
    })
    assert summary["passivity_ok"] is False
    assert summary["reciprocity_ok"] is True
    assert summary["detected_active"] is True
    assert summary["freq_span_ghz"] == [1.0, 6.0]

    s2p = tmp_path / "lna.s2p"
    s2p.write_text(
        "# GHz S RI R 50\n1.0 0.1 0.0 2.0 0.0 0.05 0.0 0.1 0.0\n6.0 0.1 0.0 1.8 0.0 0.05 0.0 0.1 0.0\n",
        encoding="utf-8",
    )
    rec = FileRecord(
        path=s2p, rel_path="lna.s2p", name="lna.s2p", ext="s2p",
        size=s2p.stat().st_size, mtime_ns=s2p.stat().st_mtime_ns,
        content_sha256="c" * 64, root_id="pub", root_path=tmp_path,
    )
    import design_kb.contract_bridge as bridge
    from design_kb.connectors.sparam_file import SParamFileConnector

    # Available path
    monkeypatch.setattr(bridge, "audit_touchstone", lambda path: summary)
    ctx_on = ExtractContext(
        rec, work_dir=tmp_path / "w1", derived_dir=tmp_path / "d1", settings={"contract_check": True}
    )
    drafts = list(SParamFileConnector().extract(ctx_on))
    assert len(drafts) == 1
    assert drafts[0].fields["passivity_ok"] is False
    assert drafts[0].fields["reciprocity_ok"] is True
    assert drafts[0].fields["detected_active"] is True
    assert drafts[0].fields["freq_span_ghz"] == [1.0, 6.0]

    # Unavailable path -> graceful no-op
    monkeypatch.setattr(
        bridge, "audit_touchstone",
        lambda path: {"available": False, "physics_verified": None, "source": "absent"},
    )
    ctx_off = ExtractContext(
        rec, work_dir=tmp_path / "w2", derived_dir=tmp_path / "d2", settings={"contract_check": True}
    )
    drafts_off = list(SParamFileConnector().extract(ctx_off))
    assert len(drafts_off) == 1
    assert "passivity_ok" not in drafts_off[0].fields
    assert drafts_off[0].fields["contract_audit"]["available"] is False


# ----------------------------------------------------------------- IDEA-46
def test_idea46_negative_priors_nda_isolated(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    pub = tmp_path / "pub"
    nda = tmp_path / "nda"
    _add_asset(
        store, "pub", pub, "good/meta.json",
        [AssetDraft(
            kind="design_run", title="wilkinson pass", locator="run", text="good run",
            fields={
                "run_id": "r_good", "template_family": "wilkinson_power_divider",
                "fidelity_tier": "hfss", "band_ghz": [2.3, 2.5], "substrate": "RO4350B",
                "cost": 0.2, "verdict": "pass", "params": {"w_mm": 1.2},
            },
        )],
        sha="d" * 64,
    )
    _add_asset(
        store, "pub", pub, "bad/meta.json",
        [AssetDraft(
            kind="design_run", title="wilkinson fail", locator="run", text="failed passivity",
            fields={
                "run_id": "r_fail_pub", "template_family": "wilkinson_power_divider",
                "fidelity_tier": "hfss", "band_ghz": [2.3, 2.5], "substrate": "RO4350B",
                "cost": 5.0, "verdict": "fail", "params": {"w_mm": 0.4},
                "root_causes": ["PASSIVITY_VIOLATION"],
            },
        )],
        sha="e" * 64,
    )
    _add_asset(
        store, "nda", nda, "secret_bad/meta.json",
        [AssetDraft(
            kind="design_run", title="secret fail", locator="run", text="secret trap",
            fields={
                "run_id": "r_fail_nda", "template_family": "wilkinson_power_divider",
                "fidelity_tier": "hfss", "band_ghz": [2.3, 2.5], "substrate": "RO4350B",
                "cost": 9.0, "verdict": "fail", "params": {"w_mm": 0.1},
                "root_causes": ["SECRET_NDA_TRAP"],
            },
        )],
        sha="f" * 64, nda=True,
    )
    store.commit()

    prior = build_prior_spec(store, "wilkinson_power_divider", f0_ghz=2.4)
    neg_p = prior["negative_priors"]
    assert [x["run_id"] for x in neg_p] == ["r_fail_pub"]
    assert neg_p[0]["root_causes"] == ["PASSIVITY_VIOLATION"]
    assert "SECRET_NDA_TRAP" not in json.dumps(prior)

    ctx = context_pack(store, "wilkinson 2.4GHz")
    neg_c = ctx["negative_priors"]
    assert [x["run_id"] for x in neg_c] == ["r_fail_pub"]
    assert "SECRET_NDA_TRAP" not in json.dumps(ctx)
    store.close()


# ----------------------------------------------------------------- IDEA-94 / 96 / 97
def test_idea94_96_97_tradeoff_lineage_and_diff(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    pub = tmp_path / "pub"
    nda = tmp_path / "nda"

    # IDEA-94: compare_parts tradeoff_matrix
    _add_asset(
        store, "pub", pub, "ro4350b.md",
        [AssetDraft(
            kind="section", title="RO4350B specs", locator="s1",
            text="RO4350B: Dk = 3.48, Df = 0.0037, h_mm = 0.508, f_min_ghz = 1.0, f_max_ghz = 10.0, s21_db = -0.8",
        )],
        sha="4" * 64,
    )
    _add_asset(
        store, "pub", pub, "fr4.md",
        [AssetDraft(
            kind="section", title="FR4 specs", locator="s1",
            text="FR4: Dk = 4.4, Df = 0.02, h_mm = 1.6, f_min_ghz = 1.0, f_max_ghz = 6.0, s21_db = -2.4",
        )],
        sha="5" * 64,
    )
    cmp_parts = compare_parts(store, ["RO4350B", "FR4"])
    assert "tradeoff_matrix" in cmp_parts
    tm = {row["part"]: row for row in cmp_parts["tradeoff_matrix"]}
    assert tm["RO4350B"]["dk"] == pytest.approx(3.48)
    assert tm["RO4350B"]["bw_ghz"] == pytest.approx(9.0)
    assert tm["FR4"]["il_db"] == pytest.approx(-2.4)

    # IDEA-96: component_lineage (component -> run -> board, NDA blocked)
    comp_id = _add_asset(
        store, "pub", pub, "lna_comp.md",
        [AssetDraft(kind="part", title="QPA1000 LNA", locator="p1", text="MMIC LNA")],
        sha="6" * 64,
    )[0]
    run_id_a = _add_asset(
        store, "pub", pub, "run_a/meta.json",
        [AssetDraft(
            kind="design_run", title="frontend run A", locator="run", text="run A",
            fields={
                "run_id": "run_a", "template_family": "frontend", "verdict": "fail",
                "params": {"len_mm": 10.0, "w_mm": 1.0}, "cost": 1.5,
                "contract_audit": {"overall_status": "FAIL", "physics_verified": False,
                                   "passivity_ok": False, "failed_checks": ["passivity"]},
            },
        )],
        sha="7" * 64,
    )[0]
    run_id_b = _add_asset(
        store, "pub", pub, "run_b/meta.json",
        [AssetDraft(
            kind="design_run", title="frontend run B", locator="run", text="run B",
            fields={
                "run_id": "run_b", "template_family": "frontend", "verdict": "pass",
                "params": {"len_mm": 11.5, "w_mm": 1.0, "via_mm": 0.3}, "cost": 0.3,
                "contract_audit": {"overall_status": "PASS", "physics_verified": True,
                                   "passivity_ok": True, "failed_checks": []},
            },
        )],
        sha="8" * 64,
    )[0]
    board_id = _add_asset(
        store, "pub", pub, "main_board.kicad_pcb",
        [AssetDraft(kind="board", title="Main RF Board", locator="root", text="4-layer board")],
        sha="9" * 64,
    )[0]
    nda_board_id = _add_asset(
        store, "nda", nda, "secret_board.kicad_pcb",
        [AssetDraft(kind="board", title="SECRET Board", locator="root", text="nda board")],
        sha="0" * 64, nda=True,
    )[0]
    store.conn.executemany(
        "INSERT INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at) "
        "VALUES (?, ?, ?, 1.0, 'test', '2026-12-25T00:00:00Z')",
        [
            (comp_id, run_id_a, "used_in"),
            (run_id_a, board_id, "built_onto"),
            (comp_id, nda_board_id, "used_in"),
        ],
    )
    store.commit()

    lin = component_lineage(store, "QPA1000")
    node_ids = {n["id"] for n in lin["nodes"]}
    assert comp_id in node_ids
    assert run_id_a in node_ids
    assert board_id in node_ids
    assert nda_board_id not in node_ids
    assert [b["id"] for b in lin["boards"] if b["kind"] == "board"] == [board_id]
    assert lin["n_nda_excluded"] >= 1

    # IDEA-97: diff_design_runs & compare_assets physical_diff
    pdiff = diff_design_runs(store, "run_a", "run_b")
    assert pdiff["param_deltas"]["len_mm"]["delta"] == pytest.approx(1.5)
    assert pdiff["added_params"] == {"via_mm": 0.3}
    assert pdiff["metric_deltas"]["cost"]["delta"] == pytest.approx(-1.2)
    assert pdiff["verdict_diff"]["changed"] is True
    assert pdiff["verdict_diff"]["resolved_failed_checks"] == ["passivity"]

    cmp_res = compare_assets(store, [run_id_a, run_id_b])
    assert "physical_diff" in cmp_res
    assert cmp_res["physical_diff"]["verdict_diff"]["changed"] is True

    with pytest.raises(ValueError, match="NDA"):
        diff_design_runs(store, run_id_a, nda_board_id)
    store.close()


# ----------------------------------------------------------------- IDEA-44
def test_idea44_beir_ndcg10_and_unanswerable_abstention(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    pub = tmp_path / "pub"
    # Seed 8 docs matching "microstrip" with target placed low enough to appear past rank 5 (if needed)
    for i in range(1, 8):
        _add_asset(
            store, "pub", pub, f"doc_{i}.md",
            [AssetDraft(
                kind="section", title=f"microstrip note {i}", locator="s1",
                text="microstrip microstrip impedance matching stub " + ("specialtarget" if i == 7 else "filler"),
            )],
            sha=f"{i}" * 64,
        )
    store.commit()

    eval_yaml = tmp_path / "eval_beir.yaml"
    eval_yaml.write_text(
        "- id: ans1\n"
        "  query: microstrip impedance\n"
        "  expect:\n"
        "    file: doc_7.md\n"
        "- id: ood1\n"
        "  query: zxqvbnm_nonexistent_token_999\n"
        "  unanswerable: true\n",
        encoding="utf-8",
    )
    cases = load_cases(eval_yaml)
    rep = evaluate(store, cases, k=5, mode="word")
    assert rep["scored"] == 1
    assert rep["unanswerable_cases"] == 1
    assert rep["unanswerable_abstained"] == 1
    assert rep["unanswerable_abstention_rate"] == 1.0
    assert rep["ndcg_at_10"] is not None
    # Verify rank <= 10 gets positive nDCG@10 even if outside k=5.
    ans_row = next(r for r in rep["results"] if r.get("id") == "ans1")
    assert ans_row["ndcg_10"] is not None

    # diff_reports tracks both new metrics cleanly
    rep2 = {**rep, "ndcg_at_10": 0.9, "unanswerable_abstention_rate": 0.5}
    d = diff_reports(rep, rep2)
    metric_names = {m["metric"] for m in d["metrics"]}
    assert "ndcg_at_10" in metric_names
    assert "unanswerable_abstention_rate" in metric_names
    store.close()


# ----------------------------------------------------------------- Invariants
def test_v080_hard_invariants() -> None:
    assert __version__ == "0.11.0"
    assert SCHEMA_VERSION == 16
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.11.0"
    assert len(parsed["project"]["dependencies"]) == 2
    assert parsed["project"]["dependencies"] == ["typer>=0.12", "pyyaml>=6.0"]

    top_py = {p.name for p in (REPO_ROOT / "src" / "design_kb").glob("*.py")}
    assert len(top_py) == 78, f"Expected 78 top-level modules, got {len(top_py)}"

    skill_a = (REPO_ROOT / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    skill_b = (REPO_ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert hashlib.sha256(skill_a).digest() == hashlib.sha256(skill_b).digest()

    zh = (REPO_ROOT / "README_zh.md").read_text(encoding="utf-8")
    assert "全链路" not in zh
