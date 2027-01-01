"""Hardening regressions for dirty encodings, BOM-tagged text vs binary, and schema lock."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from design_kb.connectors.ansys import parse_aedt_static
from design_kb.connectors.antenna import AntennaPatternConnector
from design_kb.connectors.ibis import IbisConnector
from design_kb.connectors.instrument import InstrumentTraceConnector
from design_kb.connectors.sonnet import SonnetConnector
from design_kb.connectors.sparam_file import SParamFileConnector
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.store import SCHEMA_VERSION
from design_kb.textutil import has_binary_nul, text_hash


def _make_ctx(tmp_path: Path, filename: str, data: bytes) -> ExtractContext:
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / filename
    path.write_bytes(data)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    rec = FileRecord(
        path=path,
        rel_path=filename,
        name=filename,
        ext=ext,
        size=len(data),
        mtime_ns=path.stat().st_mtime_ns,
        content_sha256=text_hash(data.decode("latin1")),
        root_id="test",
        root_path=src,
    )
    return ExtractContext(
        file=rec,
        work_dir=tmp_path / "work",
        derived_dir=tmp_path / "derived",
        settings={},
    )


def test_schema_version_and_core_deps_locked() -> None:
    assert SCHEMA_VERSION == 17
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].split("=")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}


def test_has_binary_nul_distinguishes_bom_text_from_binary() -> None:
    assert has_binary_nul(b"\x00\x01\x02\x03binary") is True
    assert has_binary_nul(b"plain ascii\nline 2\n") is False
    # Valid UTF-16LE / UTF-16BE / UTF-32LE BOM text must NOT be misclassified as binary.
    assert has_binary_nul(b"\xff\xfe" + "带通滤波器_10GHz\n".encode("utf-16-le")) is False
    assert has_binary_nul(b"\xfe\xff" + "带通滤波器_10GHz\n".encode("utf-16-be")) is False
    assert has_binary_nul(b"\xff\xfe\x00\x00" + "贴片天线\n".encode("utf-32-le")) is False
    # Forged UTF-16LE BOM followed by binary control garbage must still be rejected.
    assert has_binary_nul(b"\xff\xfe\x01\x00\x02\x00\x03\x00") is True


def test_aedt_gbk_utf16_and_ole_binary(tmp_path: Path) -> None:
    aedt_gbk_txt = (
        "$begin 'AnsoftProject'\r\n"
        "\tCreated='2020'\r\n"
        "\t$begin 'ProjectVariables'\r\n"
        "\t\tVariableProp('w_线宽', 'UD', '微带线宽', '1.2mm')\r\n"
        "\t$end 'ProjectVariables'\r\n"
        "\t$begin 'HFSSModel'\r\n"
        "\t\tName='带通滤波器_实测'\r\n"
        "\t\tSolutionType='DrivenModal'\r\n"
        "\t$end 'HFSSModel'\r\n"
        "$end 'AnsoftProject'\r\n"
    )
    p_gbk = tmp_path / "gbk_proj.hfss"
    p_gbk.write_bytes(aedt_gbk_txt.encode("gb18030"))
    parsed_gbk = parse_aedt_static(p_gbk)
    assert parsed_gbk is not None
    assert parsed_gbk["designs"][0]["name"] == "带通滤波器_实测"

    aedt_u16_txt = (
        "$begin 'AnsoftProject'\r\n"
        "\t$begin 'HFSSModel'\r\n"
        "\t\tName='贴片天线_U16'\r\n"
        "\t\tSolutionType='DrivenModal'\r\n"
        "\t$end 'HFSSModel'\r\n"
        "$end 'AnsoftProject'\r\n"
    )
    p_u16 = tmp_path / "u16_proj.aedt"
    p_u16.write_bytes(b"\xff\xfe" + aedt_u16_txt.encode("utf-16-le"))
    parsed_u16 = parse_aedt_static(p_u16)
    assert parsed_u16 is not None
    assert parsed_u16["designs"][0]["name"] == "贴片天线_U16"

    p_ole = tmp_path / "legacy_ole.hfss"
    p_ole.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
    assert parse_aedt_static(p_ole) is None


def test_connectors_gbk_and_utf16_no_mojibake(tmp_path: Path) -> None:
    # MDIF & CITIFILE in GB18030
    mdf_bytes = (
        "! 中文注释：实测扫频\n"
        "BEGIN ACDATA\n"
        "% F(real) S11(complex) S21(complex)\n"
        "1.0e9 0.1 0.0 0.9 0.0\n"
        "2.0e9 0.2 0.0 0.8 0.0\n"
        "END\n"
    ).encode("gb18030")
    sp_conn = SParamFileConnector()
    mdf_drafts = list(sp_conn.extract(_make_ctx(tmp_path, "gbk_中文.mdf", mdf_bytes)))
    assert len(mdf_drafts) == 1
    assert "\ufffd" not in mdf_drafts[0].text

    cti_bytes = (
        "CITIFILE A.01.00\n"
        "NAME s_param\n"
        "! 中文注释：滤波器\n"
        "VAR FREQ MAG 2\n"
        "DATA S[1,1] RI\n"
        "DATA S[2,1] RI\n"
        "VAR_LIST_BEGIN\n1.0e9\n2.0e9\nVAR_LIST_END\n"
        "BEGIN\n0.1,0.0\n0.2,0.0\nEND\n"
        "BEGIN\n0.9,0.0\n0.8,0.0\nEND\n"
    ).encode("gb18030")
    cti_drafts = list(sp_conn.extract(_make_ctx(tmp_path, "gbk_中文.cti", cti_bytes)))
    assert len(cti_drafts) == 1
    assert "\ufffd" not in cti_drafts[0].text

    # IBIS in UTF-16LE BOM
    ibs_txt = (
        "[IBIS Ver] 6.1\n"
        "[File Name] chip_u16.ibs\n"
        "[Component] 测试芯片\n"
        "[Manufacturer] 示例厂商\n"
        "[Model] IO_STD\n"
        "Model_type I/O\n"
        "[End]\n"
    )
    ibis_draft = next(
        iter(
            IbisConnector().extract(
                _make_ctx(tmp_path, "chip_u16.ibs", b"\xff\xfe" + ibs_txt.encode("utf-16-le"))
            )
        )
    )
    assert ibis_draft.fields["component"] == "测试芯片"
    assert "\ufffd" not in ibis_draft.text

    # Sonnet in GB18030
    son_txt = (
        "FTYP SONPROJ 17.52\n"
        "VER 17.52\n"
        "BOX 10.0 20.0 100 100 10 0\n"
        "MET \"顶层铜\" 1 COND 5.8E7\n"
        "END BOX\n"
    )
    son_draft = next(
        iter(SonnetConnector().extract(_make_ctx(tmp_path, "filter_gbk.son", son_txt.encode("gb18030"))))
    )
    assert "\ufffd" not in son_draft.text

    # Antenna .pat in UTF-16LE BOM
    pat_lines = ["# Frequency: 2.4 GHz", "# Units: dBi", "# 方向图中文"]
    for ang in range(0, 360, 10):
        pat_lines.append(f"{ang} {-0.02 * ((ang - 180) ** 2):.2f}")
    ant_draft = next(
        iter(
            AntennaPatternConnector().extract(
                _make_ctx(
                    tmp_path,
                    "ant_u16.pat",
                    b"\xff\xfe" + "\n".join(pat_lines).encode("utf-16-le"),
                )
            )
        )
    )
    assert ant_draft.fields["frequency_hz"] == pytest.approx(2.4e9)
    assert "\ufffd" not in ant_draft.text

    # Instrument .spa in GB18030 & forged BOM binary rejected
    spa_txt = "CENTER: 2.4 GHz\nSPAN: 100 MHz\n# 频谱中文\n2.35e9 -90.0\n2.40e9 -10.0\n2.45e9 -92.0\n"
    spa_draft = next(
        iter(InstrumentTraceConnector().extract(_make_ctx(tmp_path, "sa_gbk.spa", spa_txt.encode("gb18030"))))
    )
    assert spa_draft.fields["peak_freq_hz"] == pytest.approx(2.4e9)
    assert "\ufffd" not in spa_draft.text

    with pytest.raises(ValueError):
        list(
            InstrumentTraceConnector().extract(
                _make_ctx(tmp_path, "fake_bom.spa", b"\xff\xfe\x01\x00\x02\x00\x03\x00")
            )
        )


def test_cad_dxf_step_and_markup_gb18030_no_mojibake(tmp_path: Path) -> None:
    from design_kb.connectors import cad, markup

    dxf_bytes = (
        "0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nLAYER\n"
        "0\nLAYER\n2\n顶层铜箔_微带\n0\nENDTAB\n0\nENDSEC\n"
        "0\nSECTION\n2\nENTITIES\n"
        "0\nLINE\n8\n顶层铜箔_微带\n10\n0\n20\n0\n11\n10\n21\n0\n"
        "0\nENDSEC\n0\nEOF\n"
    ).encode("gb18030")
    dxf_fields, dxf_names, _ = cad._dxf(_make_ctx(tmp_path, "board_gbk.dxf", dxf_bytes))
    assert "顶层铜箔_微带" in dxf_fields["layers"]
    assert all("\ufffd" not in nm for nm in dxf_names)

    step_bytes = (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('滤波器外壳中文'),'2;1');\n"
        "FILE_NAME('腔体模型.step','2026-01-01',(''),(''),'','','');\n"
        "ENDSEC;\n"
        "DATA;\n"
        "#1=PRODUCT('腔体滤波器','F001','带通测试',());\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    ).encode("gb18030")
    step_fields, step_names, _ = cad._step(_make_ctx(tmp_path, "cavity_gbk.step", step_bytes))
    assert step_fields["products"][0]["name"] == "腔体滤波器"
    assert all("\ufffd" not in nm for nm in step_names)

    bs4 = markup.library()
    if bs4 is not None:
        html_bytes = "<html><head><title>测试报告</title></head><body>射频实测数据</body></html>".encode(
            "gb18030"
        )
        soup = markup.parse(html_bytes, bs4)
        txt = soup.get_text()
        assert "射频实测数据" in txt
        assert "\ufffd" not in txt

