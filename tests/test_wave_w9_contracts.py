"""Wave W9 (Q1 Milestone) contract tests for rfauto-kb 1.6.0 (Contract C-160KB-1).

Covers:
1. Pure-stdlib mmap-CSR disk graph store (`build_mmap_csr`, `MmapCsrGraph`,
   `open_mmap_csr`): exact <= 1e-12 parity with in-memory `ppr_expand`, stale
   DB stamp rejection, and deterministic Windows handle release allowing temp
   directory removal.
2. BibTeX parser (nested braces/quotes), XXE-hardened arXiv Atom XML parser,
   4-stage `paper -> equation -> curve -> repro_run` provenance graph, and
   strictly opt-in GROBID client (offline graceful fallback + mocked TEI XML).
3. Smith chart digitization (exact Möbius mapping + honest `outside_unit_circle`
   without silent clamping), polar pattern SVG digitization, paired mag+phase
   Touchstone v1.1 export (with mandatory provenance headers), and Markdown/SVG
   datasheet table extraction.
4. Version 1.6.0, SCHEMA_VERSION 14, mandatory core deps strictly 2 (`typer`,
   `pyyaml`), MCP 3-way parity (56 == 56 == 56), zero-optional-dep isolation.
"""

from __future__ import annotations

import math
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

from design_kb import __version__, citations, graph, mcp_content, orchestrator
from design_kb import plot_digitizer as pdig
from design_kb.formula_normalizer import normalize_formula_key
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_w9_version_deps_and_mcp_parity() -> None:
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


def test_w9_mmap_csr_ppr_parity_and_windows_handle_release(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "g.sqlite3")
    # Build a synthetic multi-hop weighted graph with 250 nodes.
    edges = []
    for i in range(240):
        edges.append((f"n_{i:04d}", f"n_{i + 1:04d}", "uses_template", 1.0))
        if i % 4 == 0:
            edges.append((f"n_{i:04d}", f"hub_{i // 20:02d}", "applies_to_template", 0.75))
    store.conn.executemany(
        "INSERT OR REPLACE INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at) "
        "VALUES (?, ?, ?, ?, 'test', '2026-12-23T00:00:00+00:00')",
        edges,
    )
    store.commit()

    csr_dir = tmp_path / "csr_out"
    meta = graph.build_mmap_csr(store, csr_dir)
    assert meta["ok"] is True
    assert meta["edge_count"] == len(edges)
    assert meta["derived"] is True and meta["is_health_verdict"] is False

    mem_ppr = graph.ppr_expand(store, ["n_0000"], alpha=0.5, steps=10, top_k=12)
    with graph.open_mmap_csr(csr_dir, store=store) as g:
        assert g is not None
        nbs = g.neighbors("n_0000")
        assert len(nbs) >= 2
        csr_ppr = g.personalized_pagerank(["n_0000"], alpha=0.5, steps=10, top_k=12)

    assert len(csr_ppr) == len(mem_ppr)
    for m_item, c_item in zip(mem_ppr, csr_ppr, strict=True):
        assert m_item["id"] == c_item["id"]
        assert abs(m_item["score"] - c_item["score"]) <= 1e-12

    # Mutating edges makes the stamp stale -> open_mmap_csr returns None cleanly.
    store.conn.execute(
        "INSERT INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at) "
        "VALUES ('n_0001', 'n_0099', 'derived_from', 0.5, 'test', '2026-12-23T00:00:00+00:00')"
    )
    store.commit()
    assert graph.open_mmap_csr(csr_dir, store=store) is None

    # Verify Windows mmap & file handles were completely released (rmtree must succeed!).
    shutil.rmtree(csr_dir)
    assert not csr_dir.exists()
    store.close()


def test_w9_bibtex_arxiv_paper_graph_and_opt_in_grobid(tmp_path: Path) -> None:
    bib = r"""
    @article{pozar2011mw,
      title = {Microwave Engineering: {Coupled-Line} Filters},
      author = {David M. Pozar and Jane Roe},
      journal = "IEEE Trans. Microw. Theory Tech.",
      year = {2011},
      doi = {10.1109/TMTT.2011.0001},
      eprint = {2401.12345}
    }
    """
    bib_entries = citations.parse_bibtex_entries(bib)
    assert len(bib_entries) == 1
    e0 = bib_entries[0]
    assert e0["cite_key"] == "pozar2011mw"
    assert "{Coupled-Line}" in e0["title"]
    assert e0["authors"] == ["David M. Pozar", "Jane Roe"]
    assert e0["arxiv_id"] == "2401.12345"

    atom = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2501.00042v1</id>
        <published>2025-01-03T00:00:00Z</published>
        <title>Dispersion Scaling for RF Filters</title>
        <summary>Buckingham-Pi scaling study.</summary>
        <author><name>A. Engineer</name></author>
      </entry>
    </feed>
    """
    ax_entries = citations.parse_arxiv_metadata(atom)
    assert len(ax_entries) == 1
    assert ax_entries[0]["arxiv_id"] == "2501.00042v1"
    assert ax_entries[0]["year"] == "2025"

    with pytest.raises(ValueError, match="DTD/ENTITY"):
        citations.parse_arxiv_metadata("<!DOCTYPE foo><feed/>")

    eq_key = normalize_formula_key(r"\varepsilon_{\mathrm{eff}} = \frac{\varepsilon_r + 1}{2}")
    assert "eps" in eq_key and "frac" not in eq_key

    pgraph = citations.extract_and_link_paper_graph(
        [*bib_entries, *ax_entries],
        equations=[r"\varepsilon_{\mathrm{eff}} = \frac{\varepsilon_r + 1}{2}"],
        digitized_curve_ids=["fig3_s21"],
        repro_run_ids=["run_helm_001"],
    )
    assert pgraph["n_nodes"] == 5
    assert pgraph["n_edges"] == 4
    rels = {edge["rel"] for edge in pgraph["edges"]}
    assert rels == {"defines_equation", "digitized_as", "reproduced_by"}
    assert pgraph["derived"] is True and pgraph["is_health_verdict"] is False

    # GROBID disabled by default: zero network call, graceful fallback.
    pdf_file = tmp_path / "paper.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
    off = citations.parse_pdf_via_grobid(pdf_file)
    assert off["ok"] is False and off["fallback"] == "grobid_disabled"

    # GROBID opt-in with injected offline TEI XML responder.
    fake_tei = """<TEI xmlns="http://www.tei-c.org/ns/1.0">
      <teiHeader><fileDesc><titleStmt><title type="main">Sample RF Paper</title></titleStmt></fileDesc></teiHeader>
      <text><body><formula>Z_0 = sqrt(L/C)</formula></body></text>
    </TEI>"""
    on = citations.parse_pdf_via_grobid(
        pdf_file,
        endpoint="http://127.0.0.1:8070",
        http_post=lambda _url, _data, _timeout: fake_tei,
    )
    assert on["ok"] is True
    assert on["title"] == "Sample RF Paper"
    assert on["formulas"] == ["Z_0 = sqrt(L/C)"]


def test_w9_smith_polar_magphase_and_datasheet_table(tmp_path: Path) -> None:
    # 1) Smith chart SVG: center = 50+j0, Gamma=0.5+0j -> 150 Ohm VSWR=3, outside point flagged!
    smith_svg = """
    <svg xmlns="http://www.w3.org/2000/svg" width="300" height="300">
      <circle cx="150" cy="150" r="100" fill="none" stroke="black"/>
      <polyline points="150,150 200,150 280,150" fill="none" stroke="blue"/>
    </svg>
    """
    sm = pdig.digitize_smith_svg(smith_svg, z0_ohm=50.0)
    assert sm["n_points"] == 3
    assert sm["n_outside_unit_circle"] == 1
    assert abs(sm["points"][0]["r_ohm"] - 50.0) < 1e-3
    assert abs(sm["points"][1]["r_ohm"] - 150.0) < 1e-3
    assert abs(sm["points"][1]["vswr"] - 3.0) < 1e-3
    assert sm["points"][2]["outside_unit_circle"] is True
    assert sm["points"][2]["gamma_mag"] > 1.2  # Never silently clamped!

    # 2) Polar radiation pattern SVG.
    polar_svg = """
    <svg xmlns="http://www.w3.org/2000/svg" width="300" height="300">
      <circle cx="150" cy="150" r="100" fill="none" stroke="black"/>
      <polyline points="150,50 200,150 150,200 100,150" fill="none" stroke="red"/>
    </svg>
    """
    pol = pdig.digitize_polar_svg(polar_svg, r_min_db=-40.0, r_max_db=0.0)
    assert pol["n_points"] == 4
    assert max(pol["values_db"]) == 0.0
    assert pol["derived"] is True and pol["is_health_verdict"] is False

    # 3) Paired mag+phase Touchstone v1.1 .s2p export.
    s2p_out = tmp_path / "paired.s2p"
    freqs = [2.0, 2.4, 2.8]
    exp = pdig.export_mag_phase_touchstone(
        freqs,
        [-12.0, -22.0, -13.0],
        [-30.0, -90.0, -150.0],
        s2p_out,
        s21_mag_db=[-1.0, -0.4, -0.9],
        s21_phase_deg=[-20.0, -60.0, -100.0],
        confidence={"coverage_frac": 0.98},
        source_asset_id="asset_demo",
    )
    assert exp["ok"] is True and exp["n_ports"] == 2
    s2p_text = s2p_out.read_text(encoding="utf-8")
    assert "! derived=True" in s2p_text
    assert "! not_a_solver_result=True" in s2p_text
    assert "! is_health_verdict=False" in s2p_text
    assert "! coverage_frac=0.98" in s2p_text
    assert "# GHz S DB R 50" in s2p_text

    # 4) Datasheet Markdown & SVG table extraction.
    md_tbl = """
    | Parameter | Condition | Min | Typ | Max | Unit |
    | --- | --- | --- | --- | --- | --- |
    | Gain | 28 GHz | 16.5 | 18.0 | 19.5 | dB |
    | NF | 28 GHz | | 2.4 | 3.0 | dB |
    """
    tb = pdig.extract_datasheet_table(md_tbl)
    assert tb["n_rows"] == 2
    assert tb["rows"][0]["parameter"] == "Gain"
    assert tb["rows"][0]["typ"] == "18.0"
    assert tb["rows"][1]["unit"] == "dB"
    assert tb["derived"] is True and math.isfinite(float(tb["rows"][0]["max"]))


def test_w9_zero_optional_deps_import_isolation() -> None:
    for mod in (
        "design_kb.graph",
        "design_kb.citations",
        "design_kb.formula_normalizer",
        "design_kb.plot_digitizer",
    ):
        __import__(mod)
    assert "rfauto" not in sys.modules
