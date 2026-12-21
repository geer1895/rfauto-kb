from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

from design_kb.ansys_probe import _select_design_class
from design_kb.connectors import ansys
from design_kb.connectors.ansys import AnsysConnector, parse_aedt_static
from design_kb.connectors.archive import TarExpander, ZipExpander
from design_kb.contracts import ArchiveMember, ExtractContext, FileRecord, Level

SAMPLE_AEDT = """$begin 'AnsoftProject'
\tCreated='Mon Jan 01 12:00:00 2024'
\tProductVersion='2025.1'
\tName='MultiSolverDemo'
\t$begin 'Properties'
\t\tVariableProp('$sub_h', 'UD', '', '0.8mm')
\t$end 'Properties'
\t$begin 'Definitions'
\t\t$begin 'Materials'
\t\t\t$begin 'copper'
\t\t\t\tconductivity='58000000'
\t\t\t$end 'copper'
\t\t\t$begin 'rogers_ro4350'
\t\t\t\tpermittivity='3.48'
\t\t\t$end 'rogers_ro4350'
\t\t$end 'Materials'
\t$end 'Definitions'
\t$begin 'HFSSModel'
\t\tName='PatchAnt'
\t\tSolutionType='DrivenModal'
\t\t$begin 'Properties'
\t\t\tVariableProp('patch_len', 'UD', '', 'L0 / 2')
\t\t\tVariableProp('patch_w', 'UD', '', '30mm')
\t\t$end 'Properties'
\t\t$begin 'Boundaries'
\t\t\t$begin 'Port1'
\t\t\t\tBoundType='Wave Port'
\t\t\t$end 'Port1'
\t\t\t$begin 'Rad1'
\t\t\t\tBoundType='Radiation'
\t\t\t$end 'Rad1'
\t\t$end 'Boundaries'
\t\t$begin 'AnalysisSetups'
\t\t\t$begin 'Setup1'
\t\t\t\t$begin 'Sweeps'
\t\t\t\t\t$begin 'Sweep1'
\t\t\t\t\t$end 'Sweep1'
\t\t\t\t$end 'Sweeps'
\t\t\t$end 'Setup1'
\t\t$end 'AnalysisSetups'
\t$end 'HFSSModel'
\t$begin 'Maxwell3DModel'
\t\tName='CoilInd'
\t\tSolutionType='EddyCurrent'
\t$end 'Maxwell3DModel'
\t$begin 'Q3DModel'
\t\tName='PkgTrace'
\t$end 'Q3DModel'
\t$begin 'CircuitDesign'
\t\tName='MatchNet'
\t$end 'CircuitDesign'
\t$begin 'IcepakModel'
\t\tName='ThermalBlock'
\t$end 'IcepakModel'
$end 'AnsoftProject'
"""


def _ctx(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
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
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def test_parse_aedt_static_extracts_l1_structure(tmp_path: Path) -> None:
    proj = tmp_path / "demo.aedt"
    proj.write_text(SAMPLE_AEDT, encoding="utf-8")

    parsed = parse_aedt_static(proj)
    assert parsed is not None
    assert parsed["project"] == "MultiSolverDemo"
    assert parsed["aedt_version"] == "2025.1"
    assert parsed["project_variables"] == {"$sub_h": "0.8mm"}
    assert parsed["materials"] == ["copper", "rogers_ro4350"]

    designs = {d["name"]: d for d in parsed["designs"]}
    assert list(designs) == ["PatchAnt", "CoilInd", "PkgTrace", "MatchNet", "ThermalBlock"]
    hfss = designs["PatchAnt"]
    assert hfss["type"] == "HFSS"
    assert hfss["solution_type"] == "DrivenModal"
    assert hfss["variables"] == {"patch_len": "L0 / 2", "patch_w": "30mm"}
    assert hfss["excitations"] == ["Port1"]
    assert hfss["boundaries"] == ["Rad1"]
    assert hfss["setups"] == {"Setup1": ["Sweep1"]}
    assert designs["CoilInd"]["type"] == "Maxwell 3D"
    assert designs["PkgTrace"]["type"] == "Q3D Extractor"
    assert designs["MatchNet"]["type"] == "Circuit"
    assert designs["ThermalBlock"]["type"] == "Icepak"


def test_ansys_connector_static_l1_by_default_and_for_aedtz(tmp_path: Path, monkeypatch) -> None:
    proj = tmp_path / "demo.aedt"
    proj.write_text(SAMPLE_AEDT, encoding="utf-8")
    drafts = list(AnsysConnector().extract(_ctx(proj, tmp_path)))
    assert drafts[0].kind == "em_project"
    assert drafts[0].level == Level.PARSED
    assert drafts[0].method == "deterministic"
    assert drafts[0].fields["n_designs"] == 5
    assert "PatchAnt" in drafts[0].text
    assert drafts[1].locator == "design:PatchAnt"
    assert drafts[1].fields["variables"]["patch_len"] == "L0 / 2"

    # When ansys_read is True but PyAEDT missing, still gives L1 static parse
    monkeypatch.setattr(ansys, "library", lambda: None)
    drafts_no_pyaedt = list(AnsysConnector().extract(_ctx(proj, tmp_path, ansys_read=True)))
    assert drafts_no_pyaedt[0].level == Level.PARSED

    # .aedtz archive containing text .aedt
    bundle = tmp_path / "demo.aedtz"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("sub/demo.aedt", SAMPLE_AEDT.encode("utf-8"))
    aedtz_drafts = list(AnsysConnector().extract(_ctx(bundle, tmp_path)))
    assert aedtz_drafts[0].kind == "em_project"
    assert aedtz_drafts[0].level == Level.PARSED
    assert aedtz_drafts[0].fields["project"] == "MultiSolverDemo"

    # Binary OLE .aedt returns None from static parser
    binary = tmp_path / "old.aedt"
    binary.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 64)
    assert parse_aedt_static(binary) is None

    # .aedtz is no longer claimed by ZipExpander
    assert "aedtz" not in ZipExpander.extensions


def test_ansys_probe_selects_design_class() -> None:
    class FakeCore:
        Hfss = type("Hfss", (), {})
        Maxwell3d = type("Maxwell3d", (), {})
        Q3d = type("Q3d", (), {})
        Circuit = type("Circuit", (), {})
        Icepak = type("Icepak", (), {})

    assert _select_design_class(FakeCore, "HFSS") is FakeCore.Hfss
    assert _select_design_class(FakeCore, "Maxwell 3D") is FakeCore.Maxwell3d
    assert _select_design_class(FakeCore, "Q3D Extractor") is FakeCore.Q3d
    assert _select_design_class(FakeCore, "Circuit") is FakeCore.Circuit
    assert _select_design_class(FakeCore, "Icepak") is FakeCore.Icepak
    assert _select_design_class(FakeCore, "Unknown") is FakeCore.Hfss


def test_tar_expander_and_zip_virtual_total_fix(tmp_path: Path) -> None:
    exp = TarExpander()
    assert exp.accepts(Path("a.tar"))
    assert exp.accepts(Path("a.tgz"))
    assert exp.accepts(Path("a.tar.gz"))
    assert exp.accepts(Path("a.tar.bz2"))
    assert exp.accepts(Path("a.tar.xz"))
    assert not exp.accepts(Path("a.txt.gz"))

    tar_path = tmp_path / "pack.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        good_data = b"# GHZ S RI R 50\n1.0 0.1 0\n"
        info = tarfile.TarInfo("data/test.s1p")
        info.size = len(good_data)
        tf.addfile(info, io.BytesIO(good_data))

        bin_data = b"x" * 100
        binfo = tarfile.TarInfo("misc/blob.bin")
        binfo.size = len(bin_data)
        tf.addfile(binfo, io.BytesIO(bin_data))

        evil = tarfile.TarInfo("../escape.s1p")
        evil.size = 4
        tf.addfile(evil, io.BytesIO(b"nope"))

        link = tarfile.TarInfo("data/link.s1p")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tf.addfile(link)

    ctx = _ctx(tar_path, tmp_path, interesting=("s1p",), archive_max_total_mb=1)
    out = list(exp.expand(ctx))
    extracted = [item for item in out if isinstance(item, tuple)]
    virtual = [item for item in out if isinstance(item, ArchiveMember)]
    assert len(extracted) == 1 and extracted[0][1] == "data/test.s1p"
    assert len(virtual) == 1 and virtual[0].name == "misc/blob.bin"
    assert not (tmp_path / "escape.s1p").exists()

    # ZipExpander virtual members must NOT exhaust archive_max_total_mb
    zpath = tmp_path / "virt.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("ignore.bin", b"a" * (2 << 20))
        zf.writestr("keep.txt", b"hello")
    zctx = _ctx(zpath, tmp_path / "z", interesting=("txt",), archive_max_total_mb=1)
    zout = list(ZipExpander().expand(zctx))
    assert any(isinstance(x, ArchiveMember) and x.name == "ignore.bin" for x in zout)
    assert any(isinstance(x, tuple) and x[1] == "keep.txt" for x in zout)
