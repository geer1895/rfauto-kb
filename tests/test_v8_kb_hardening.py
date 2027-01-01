"""Counterexample-first regression & metamorphic tests for design-kb v8 hardening.

Covers:
1. connectors/office.py: per-slide / per-shape fault isolation in read_pptx and
   deterministic metamorphic asset equality across workers=1, 4, 8.
2. connectors/images.py: .jp2/.j2k extensions and universal 80 MP header guard
   (skips pixels/EXIF/OCR cleanly with metadata-only record).
3. family_exchange.py::run_hygiene_audit: deterministic created_at DESC, asset_id ASC
   tie-breaker across pagination pages (0 duplicates, 0 omissions).
4. Zero-schema-change exact_file_duplicates binary copy stats (SCHEMA_VERSION == 17)
   in store.py, dedup report --json, and stats --json, with strict NDA fail-closed isolation.
5. Deterministic solver / fidelity_tier provenance projection in ansys.py & sparam_file.py
   with strict seven-state safety (contract_verified is None, real_solver is None, N-6 blocks priors).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import IngestSettings, LibraryConfig, RootConfig
from design_kb.connectors import ansys, default_registry, images, office, sparam_file
from design_kb.contract_bridge import is_contract_untrusted_for_prior, is_contract_verified
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.family_exchange import run_hygiene_audit
from design_kb.pipeline import Ingestor
from design_kb.store import SCHEMA_VERSION, Store, extract_design_facet

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ctx(path: Path, home: Path, **settings: Any) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="r",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp" / "w", home / "derived" / "w", settings)


def _make_healthy_pptx(path: Path, label: str, n_slides: int = 2) -> Path:
    pptx = pytest.importorskip("pptx")
    deck = pptx.Presentation()
    deck.core_properties.title = f"Deck {label}"
    for i in range(1, n_slides + 1):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"{label} Slide {i}"
        slide.shapes.placeholders[1].text_frame.text = f"Healthy body text for {label} slide {i}."
        slide.notes_slide.notes_text_frame.text = f"Speaker note {label} {i}."
    deck.save(str(path))
    return path


def _make_bad_shape_pptx(path: Path) -> Path:
    """Create a real PPTX whose slide 1 contains an injected malformed shape XML missing <p:spPr>."""
    import zipfile

    pptx = pytest.importorskip("pptx")
    tmp_base = path.with_suffix(".tmp.pptx")
    deck = pptx.Presentation()
    s1 = deck.slides.add_slide(deck.slide_layouts[1])
    s1.shapes.title.text = "Slide With Bad Shape"
    s1.shapes.placeholders[1].text_frame.text = "Healthy text on slide 1 must survive."
    s2 = deck.slides.add_slide(deck.slide_layouts[1])
    s2.shapes.title.text = "Healthy Slide 2"
    s2.shapes.placeholders[1].text_frame.text = "Healthy body on slide 2 must survive."
    deck.save(str(tmp_base))

    # Inject a broken graphicFrame / sp without spPr into slide1.xml spTree
    broken_xml = (
        b'<p:sp><p:nvSpPr><p:cNvPr id="999" name="BrokenShape"/>'
        b'<p:cNvSpPr/><p:nvPr/></p:nvSpPr></p:sp>'
    )
    with zipfile.ZipFile(tmp_base, "r") as zin, zipfile.ZipFile(path, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "ppt/slides/slide1.xml":
                data = data.replace(b"</p:spTree>", broken_xml + b"</p:spTree>")
            zout.writestr(info, data)
    tmp_base.unlink(missing_ok=True)
    return path


# ---------------------------------------------------------------------------
# 1. connectors/office.py fault isolation & metamorphic thread-count parity
# ---------------------------------------------------------------------------


def test_read_pptx_isolates_raising_shape_and_records_degraded_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shape raising NotImplementedError must NOT discard healthy shapes or slides."""
    pptx_path = tmp_path / "mixed.pptx"
    _make_healthy_pptx(pptx_path, "Isolated", n_slides=2)

    class _BadShape:
        @property
        def shape_type(self):
            raise NotImplementedError("unsupported smartart shape")

        @property
        def has_text_frame(self):
            raise NotImplementedError("no text frame")

        @property
        def has_table(self):
            raise NotImplementedError("no table")

        @property
        def _element(self):
            raise ValueError("missing <p:spPr>")

        @property
        def top(self):
            raise ValueError("missing <p:spPr>")

    real_leaves = office._leaves

    def _patched_leaves(shapes, *args, **kwargs):
        # Inject one bad shape before yielding real shapes on every call
        yield _BadShape()
        yield from real_leaves(shapes, *args, **kwargs)

    monkeypatch.setattr(office, "_leaves", _patched_leaves)
    builder = office.DocumentBuilder(_ctx(pptx_path, tmp_path).file, fmt="pptx")
    office.read_pptx(pptx_path, builder, _ctx(pptx_path, tmp_path))

    # Both slides survived with their text intact
    assert len(builder.parts) == 2
    assert "Healthy body text for Isolated slide 1." in builder.parts[0].text
    assert "Healthy body text for Isolated slide 2." in builder.parts[1].text
    assert "degraded_shapes" in builder.info
    deg = builder.info["degraded_shapes"]
    assert deg["count"] >= 2
    assert isinstance(deg["items"], list) and len(deg["items"]) >= 1


def test_read_pptx_survives_corrupt_early_placeholder_before_healthy_shapes(tmp_path: Path) -> None:
    """Zero-monkeypatch repro: corrupt shape #0 (<p:ph type='bogusCustomPh'/>) must NOT drop shapes #1/#2."""
    import zipfile

    pptx = pytest.importorskip("pptx")
    base_path = tmp_path / "base_ph.pptx"
    bad_path = tmp_path / "corrupt_first_shape.pptx"
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Will Corrupt"
    slide.shapes.placeholders[1].text_frame.text = "Healthy Body Must Survive"
    tb = slide.shapes.add_textbox(0, 0, 1000000, 500000)
    tb.text_frame.text = "Healthy Textbox Must Survive"
    deck.save(str(base_path))

    with zipfile.ZipFile(base_path, "r") as zin, zipfile.ZipFile(bad_path, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "ppt/slides/slide1.xml":
                replaced = data.replace(b'type="title"', b'type="bogusCustomPh"')
                assert replaced != data
                data = replaced
            zout.writestr(info, data)

    builder = office.DocumentBuilder(_ctx(bad_path, tmp_path).file, fmt="pptx")
    office.read_pptx(bad_path, builder, _ctx(bad_path, tmp_path))
    assert len(builder.parts) == 1
    assert "Healthy Body Must Survive" in builder.parts[0].text
    assert "Healthy Textbox Must Survive" in builder.parts[0].text
    assert builder.info["degraded_shapes"]["count"] >= 1


def test_pptx_metamorphic_workers_1_4_8_identical(tmp_path: Path) -> None:
    """Scanning mixed healthy + bad-shape PPTX dir with workers=1, 4, 8 yields identical asset sets."""
    src = tmp_path / "decks"
    src.mkdir()
    for i in range(6):
        _make_healthy_pptx(src / f"healthy_{i:02d}.pptx", f"H{i}", n_slides=2)
    _make_bad_shape_pptx(src / "bad_xml_01.pptx")
    _make_bad_shape_pptx(src / "bad_xml_02.pptx")

    # Verify read_pptx uses a module lock for python-pptx/lxml thread-safety.
    assert hasattr(office, "_PPTX_LOCK")

    snapshots: dict[int, tuple[int, int, set[tuple[str, str, str]]]] = {}
    for workers in (1, 4, 8):
        home = tmp_path / f"lib_w{workers}"
        home.mkdir()
        store = Store.open(home / "dkb.sqlite3")
        try:
            ing = Ingestor(store, default_registry(), home, IngestSettings(ocr=False))
            rep = ing.scan(RootConfig(name="decks", path=src), workers=workers)
            assert rep.degraded == 0
            assert rep.failed == 0
            rows = store.conn.execute("SELECT asset_id, kind, locator FROM assets").fetchall()
            asset_set = {(str(r[0]), str(r[1]), str(r[2])) for r in rows}
            snapshots[workers] = (rep.ok, rep.assets_written, asset_set)
        finally:
            store.close()

    assert snapshots[1] == snapshots[4] == snapshots[8]
    assert len(snapshots[1][2]) > 0


# ---------------------------------------------------------------------------
# 2. connectors/images.py .jp2/.j2k & universal 80 MP header guard
# ---------------------------------------------------------------------------


def test_image_connector_supports_jp2_and_j2k() -> None:
    conn = images.ImageConnector()
    assert "jp2" in conn.extensions
    assert "j2k" in conn.extensions
    reg = default_registry()
    assert reg.resolve("jp2", Path("sample.jp2")).__class__ is images.ImageConnector
    assert reg.resolve("j2k", Path("sample.j2k")).__class__ is images.ImageConnector


def test_image_connector_80mp_header_guard_skips_pixels_exif_ocr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    PIL = pytest.importorskip("PIL")
    Image = PIL.Image

    fake_path = tmp_path / "huge.tif"
    fake_path.write_bytes(b"II*\x00" + b"\x00" * 32)

    class _HugeHeaderImg:
        size = (10_000, 9_000)  # 90 MP > 80 MP safety cap
        width = 10_000
        height = 9_000
        mode = "RGB"
        format = "TIFF"
        n_frames = 1
        info: dict[str, Any] = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def getexif(self):
            raise AssertionError("EXIF decode must NOT run for >80 MP images")

        def load(self):
            raise AssertionError("pixel decode must NOT run for >80 MP images")

    monkeypatch.setattr(Image, "open", lambda _p: _HugeHeaderImg())
    monkeypatch.setattr(
        images.ocr,
        "recognize",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("OCR must NOT run for >80 MP images")),
    )
    monkeypatch.setattr(images.ocr, "available", lambda: True)

    (draft,) = list(images.ImageConnector().extract(_ctx(fake_path, tmp_path, ocr=True)))
    assert draft.level == Level.PARSED
    assert draft.fields["width"] == 10_000
    assert draft.fields["height"] == 9_000
    assert draft.fields["megapixels"] == 90.0
    assert draft.fields["ocr"] == {"status": "skipped", "reason": "image exceeds 80 MP safety cap"}


def test_image_connector_decompression_bomb_error_raises_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Images past Pillow's hard 2x DecompressionBombError limit degrade with ValueError."""
    PIL = pytest.importorskip("PIL")
    Image = PIL.Image

    fake_path = tmp_path / "bomb.jp2"
    fake_path.write_bytes(b"\x00" * 32)

    def _raise_bomb(_p):
        raise Image.DecompressionBombError(
            "Image size (200000000 pixels) exceeds limit of 178956970 pixels"
        )

    monkeypatch.setattr(Image, "open", _raise_bomb)
    with pytest.raises(ValueError, match="image could not be read"):
        list(images.ImageConnector().extract(_ctx(fake_path, tmp_path, ocr=True)))


# ---------------------------------------------------------------------------
# 3. family_exchange.py::run_hygiene_audit deterministic tie-breaker
# ---------------------------------------------------------------------------


def test_hygiene_audit_tied_created_at_pagination_zero_dups_zero_omissions(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "tied.sqlite3")
    try:
        # Check SQL source directly uses deterministic tie-breaker AND verify via pagination.
        # Insert 120 assets with IDENTICAL created_at in shuffled order.
        ids = [f"aid-{i:03d}" for i in range(120)]
        tied_ts = "2026-06-15T12:00:00+00:00"
        shuffled = ids[60:] + ids[:60]
        store.conn.executemany(
            "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, "
            "level, method, evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    aid,
                    "design_run",
                    f"Tied {aid}",
                    "",
                    json.dumps({"template_family": "demo", "status": "failed"}),
                    "[]",
                    f"loc-{aid}",
                    2,
                    "deterministic",
                    "{}",
                    tied_ts,
                )
                for aid in shuffled
            ],
        )
        store.commit()

        seen_pages: list[str] = []
        for offset in range(0, 120, 17):
            res = run_hygiene_audit(store, limit=17, offset=offset)
            seen_pages.extend(item["asset_id"] for item in res["convergence_failures"])

        # Assert exact ascending asset_id tie-breaker order, 0 duplicates, 0 omissions.
        assert len(seen_pages) == 120
        assert len(set(seen_pages)) == 120
        assert seen_pages == sorted(ids)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Zero-schema-change exact_file_duplicates with NDA fail-closed isolation
# ---------------------------------------------------------------------------


def test_exact_file_duplicates_stats_dedup_and_nda_fail_closed(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 17
    home = tmp_path / "home"
    pub = tmp_path / "pub"
    nda = tmp_path / "nda"
    home.mkdir()
    pub.mkdir()
    nda.mkdir()

    # Duplicate public binary payload (3 copies of 1024 bytes -> 2 redundant, 2048 wasted)
    pub_payload = b"P" * 1024
    (pub / "orig.bin").write_bytes(pub_payload)
    (pub / "copy1.bin").write_bytes(pub_payload)
    (pub / "copy2.bin").write_bytes(pub_payload)

    # Zero-byte files must NEVER be counted as duplicates
    (pub / "empty1.bin").write_bytes(b"")
    (pub / "empty2.bin").write_bytes(b"")

    # NDA binary payload: 1 copy matching pub_payload (MUST NOT inflate pub copy count!)
    # plus 2 copies of an NDA-only payload (2048 bytes -> 1 redundant, 2048 wasted)
    (nda / "nda_same_as_pub.bin").write_bytes(pub_payload)
    nda_only = b"N" * 2048
    (nda / "secret_a.bin").write_bytes(nda_only)
    (nda / "secret_b.bin").write_bytes(nda_only)

    cfg = LibraryConfig(
        home=home,
        roots=[
            RootConfig(name="pub", path=pub, nda=False),
            RootConfig(name="nda", path=nda, nda=True),
        ],
    )
    cfg.save()
    runner = CliRunner()
    res_scan = runner.invoke(app, ["--home", str(home), "scan", "--no-guard", "--json"])
    assert res_scan.exit_code == 0, res_scan.output

    # Verify schema version stayed strictly 17
    conn = sqlite3.connect(home / "dkb.sqlite3")
    try:
        ver = conn.execute("PRAGMA user_version").fetchone()
        assert ver is not None and int(ver[0]) == 17
    finally:
        conn.close()

    # dkb stats --json (default: NDA excluded fail-closed)
    res_st_pub = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind", "--json"])
    assert res_st_pub.exit_code == 0, res_st_pub.output
    st_pub = json.loads(res_st_pub.output)
    assert "exact_file_duplicates" in st_pub
    ex_pub = st_pub["exact_file_duplicates"]
    assert ex_pub["exclude_nda"] is True
    assert ex_pub["cluster_count"] == 1
    assert ex_pub["redundant_copies"] == 2
    assert ex_pub["wasted_bytes"] == 2048
    pub_paths_joined = json.dumps(ex_pub["top_clusters"])
    assert "nda/" not in pub_paths_joined
    assert "secret_" not in pub_paths_joined

    # dkb stats --include-nda --json (local CLI only)
    res_st_all = runner.invoke(
        app, ["--home", str(home), "stats", "--by", "kind", "--include-nda", "--json"]
    )
    assert res_st_all.exit_code == 0, res_st_all.output
    ex_all = json.loads(res_st_all.output)["exact_file_duplicates"]
    assert ex_all["exclude_nda"] is False
    assert ex_all["cluster_count"] == 2
    assert ex_all["redundant_copies"] == 4  # 3 from pub_payload (4 total - 1) + 1 from nda_only
    assert ex_all["wasted_bytes"] == 3 * 1024 + 2048

    # dkb dedup report --json (default: NDA excluded fail-closed)
    res_dedup_pub = runner.invoke(app, ["--home", str(home), "dedup", "report", "--json"])
    assert res_dedup_pub.exit_code == 0, res_dedup_pub.output
    d_pub = json.loads(res_dedup_pub.output)
    assert "exact_file_duplicates" in d_pub
    assert d_pub["exact_file_duplicates"]["cluster_count"] == 1
    assert d_pub["exact_file_duplicates"]["redundant_copies"] == 2
    assert d_pub["exact_file_duplicates"]["wasted_bytes"] == 2048
    assert "secret_" not in json.dumps(d_pub["exact_file_duplicates"])

    # dkb dedup report --include-nda --json
    res_dedup_all = runner.invoke(
        app, ["--home", str(home), "dedup", "report", "--include-nda", "--json"]
    )
    assert res_dedup_all.exit_code == 0, res_dedup_all.output
    d_all = json.loads(res_dedup_all.output)
    assert d_all["exact_file_duplicates"]["cluster_count"] == 2
    assert d_all["exact_file_duplicates"]["redundant_copies"] == 4
    assert d_all["exact_file_duplicates"]["wasted_bytes"] == 5120


# ---------------------------------------------------------------------------
# 5. Deterministic solver / fidelity_tier provenance + seven-state N-6 safety
# ---------------------------------------------------------------------------


def test_ansys_static_projects_solver_fidelity_without_contract_verified(tmp_path: Path) -> None:
    aedt_text = (
        "$begin 'AnsoftProject'\n"
        "\tName='ProvDemo'\n"
        "\t$begin 'HFSSModel'\n"
        "\t\tName='Filter3D'\n"
        "\t\tSolutionType='DrivenModal'\n"
        "\t$end 'HFSSModel'\n"
        "\t$begin 'HFSS3DLayoutDesign'\n"
        "\t\tName='Board3D'\n"
        "\t$end 'HFSS3DLayoutDesign'\n"
        "\t$begin 'Q3DModel'\n"
        "\t\tName='PkgCap'\n"
        "\t$end 'Q3DModel'\n"
        "$end 'AnsoftProject'\n"
    )
    proj = tmp_path / "prov.aedt"
    proj.write_text(aedt_text, encoding="utf-8")
    drafts = list(ansys.AnsysConnector().extract(_ctx(proj, tmp_path)))
    by_design = {d.fields["design"]: d for d in drafts if d.kind == "design"}

    assert by_design["Filter3D"].fields["solver"] == "hfss"
    assert by_design["Filter3D"].fields["fidelity_tier"] == "em_3d"
    assert by_design["Board3D"].fields["solver"] == "hfss"
    assert by_design["Board3D"].fields["fidelity_tier"] == "em_3d"
    assert by_design["PkgCap"].fields["solver"] == "q3d"
    assert by_design["PkgCap"].fields["fidelity_tier"] == "em_3d"

    for d in by_design.values():
        assert d.fields["fidelity_derived"] is True
        assert d.fields["derived"] is True
        assert d.fields.get("contract_verified") is None
        assert is_contract_verified(d.fields) is None
        assert is_contract_untrusted_for_prior(d.fields) is True
        facet = extract_design_facet(d.kind, d.fields)
        assert facet is not None
        assert facet["contract_verified"] is None
        assert facet["real_solver"] is None
        assert facet["fidelity_tier"] == "em_3d"


@pytest.mark.parametrize(
    ("comment", "expected_solver", "expected_tier"),
    [
        ("! Measured on Rohde & Schwarz ZNB20 VNA", "", "vna_measurement"),
        ("! Rohde & Schwarz ZVA40 sweep", "", "vna_measurement"),
        ("! Keysight PNA-X N5245B", "", "vna_measurement"),
        ("! Keysight ENA E5071C Network Analyzer", "", "vna_measurement"),
        ("! Anritsu ShockLine MS46522B", "", "vna_measurement"),
        ("! Copper Mountain S5048", "", "vna_measurement"),
        ("! Exported from ANSYS HFSS 2025 R1", "hfss", "em_simulation"),
        ("! ANSYS Electronics Desktop export", "ansys", "em_simulation"),
        ("! CST Studio Suite 2024", "cst", "em_simulation"),
        ("! Generated by rfauto-helm v2.17.0", "rfauto-helm", "em_simulation"),
        ("! Sonnet em v18.54", "sonnet", "em_simulation"),
        ("! Ambiguous: HFSS vs CST comparison", "", ""),
        ("! Ambiguous: HFSS vs Rohde & Schwarz ZNB", "", ""),
        ("! Plain Touchstone data without tool header", "", ""),
    ],
)
def test_sparam_header_provenance_and_seven_state_safety(
    tmp_path: Path, comment: str, expected_solver: str, expected_tier: str
) -> None:
    s2p = tmp_path / "dut.s2p"
    s2p.write_text(
        f"{comment}\n# GHz S DB R 50\n"
        "2.0 -15.0 0.0 -0.5 0.0 -0.5 0.0 -15.0 0.0\n"
        "3.0 -18.0 0.0 -0.4 0.0 -0.4 0.0 -18.0 0.0\n",
        encoding="utf-8",
    )
    (draft,) = list(sparam_file.SParamFileConnector().extract(_ctx(s2p, tmp_path)))
    assert draft.fields.get("fidelity_tier", "") == expected_tier
    assert draft.fields.get("solver", "") == expected_solver
    assert isinstance(draft.fields["derived"], dict)  # extrema dict preserved!
    assert draft.fields.get("contract_verified") is None
    assert is_contract_verified(draft.fields) is None

    if expected_tier:
        assert draft.fields["fidelity_derived"] is True
        assert draft.fields["fidelity_provenance"]["derived"] is True
        assert is_contract_untrusted_for_prior(draft.fields) is True
        facet = extract_design_facet(draft.kind, draft.fields)
        assert facet is not None
        assert facet["contract_verified"] is None
        assert facet["real_solver"] is None
        assert facet["fidelity_tier"] == expected_tier
        assert facet["solver"] == expected_solver


def test_sparam_header_ignores_lines_after_first_30_comments(tmp_path: Path) -> None:
    comments = "\n".join(f"! filler comment line {i}" for i in range(30))
    s2p = tmp_path / "late.s2p"
    s2p.write_text(
        f"{comments}\n! ANSYS HFSS 2025\n# GHz S DB R 50\n"
        "2.0 -15.0 0.0 -0.5 0.0 -0.5 0.0 -15.0 0.0\n",
        encoding="utf-8",
    )
    (draft,) = list(sparam_file.SParamFileConnector().extract(_ctx(s2p, tmp_path)))
    assert draft.fields.get("fidelity_tier", "") == ""
    assert draft.fields.get("solver", "") == ""


def test_prior_pack_blocks_sqlite_hydrated_fidelity_derived_record(tmp_path: Path) -> None:
    """E2E SQLite Store + service.prior_pack must block unverified fidelity_derived=True records."""
    from design_kb.service import prior_pack

    store = Store.open(tmp_path / "prior_fd.sqlite3")
    try:
        # 1. SQLite json_extract integer 1 parity in direct helpers.
        assert is_contract_untrusted_for_prior({"fidelity_derived": 1}) is True
        facet = extract_design_facet(
            "design_run",
            {"template_family": "demo_fd", "fidelity_tier": "hfss", "fidelity_derived": 1},
        )
        assert facet is not None
        assert facet["real_solver"] is None
        assert facet["contract_verified"] is None

        # 2. E2E Store + service.prior_pack hydrated via _RUN_KEYS/_POINT_KEYS.
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, "
            "level, method, evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "run-fd-1",
                "design_run",
                "Unverified header-derived run",
                "",
                json.dumps({
                    "run_id": "r_fd_1",
                    "template_family": "demo_fd",
                    "fidelity_tier": "em_3d",
                    "fidelity_derived": True,
                    "derived": True,
                    "params": {"w_mm": 1.2},
                    "cost": 0.1,
                }),
                "[]",
                "root",
                1,
                "deterministic",
                "{}",
                "2026-06-01T00:00:00+00:00",
            ),
        )
        store.commit()
        pack = prior_pack(store, "demo_fd")
        assert pack["points"] == []
        assert pack["excluded"]["contract_unverified"] >= 1
    finally:
        store.close()


def test_invariants_schema_deps_and_skill_mirror() -> None:
    repo = Path(__file__).resolve().parents[1]
    assert SCHEMA_VERSION == 17
    data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert len(deps) == 2
    s1 = (repo / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    s2 = (repo / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert hashlib.sha256(s1).hexdigest() == hashlib.sha256(s2).hexdigest()
    assert b"\r\n" not in s1
