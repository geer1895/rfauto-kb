"""Full built-in connector matrix test: metadata, routing, resilience, and zero misrouting."""

from __future__ import annotations

from pathlib import Path

from design_kb.connectors import default_registry
from design_kb.contracts import ExtractContext, FileRecord


def _ctx(path: Path, home: Path) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="matrix",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp", home / "derived", {})


def test_every_registered_connector_has_valid_identity_and_no_duplicates() -> None:
    reg = default_registry()
    plugins = reg.all()
    ids = [p.id for p in plugins]
    assert len(ids) == len(set(ids))
    assert len(plugins) >= 40
    for plugin in plugins:
        assert plugin.id and isinstance(plugin.id, str)
        assert plugin.version and isinstance(plugin.version, str)
        assert hasattr(plugin, "extract") or hasattr(plugin, "expand")
        exts = tuple(getattr(plugin, "extensions", ()))
        for ext in exts:
            assert ext == ext.lower() and not ext.startswith(".")


def test_new_rf_eda_instrument_routing_and_no_misrouting() -> None:
    reg = default_registry()
    expected = {
        "s12p": "sparam_file",
        "s32p": "sparam_file",
        "xnp": "sparam_file",
        "p2d": "sparam_file",
        "ffd": "antenna",
        "ffe": "antenna",
        "msi": "antenna",
        "pln": "antenna",
        "pat": "antenna",
        "ibs": "ibis",
        "isf": "instrument_trace",
        "trc": "instrument_trace",
        "wfm": "instrument_trace",
        "spa": "instrument_trace",
        "wrk": "ads",
        "dsn": "ads",
        "ds": "ads",
        "hfss": "ansys",
        "son": "sonnet",
        "cvg": "ipc2581",
        "gto": "gerber",
        "gtp": "gerber",
        "gko": "gerber",
        "g1": "gerber",
        "xln": "excellon",
    }
    for ext, cid in expected.items():
        got = reg.resolve(ext)
        assert got is not None and got.id == cid, f".{ext} resolved to {got!r}, expected {cid}"

    assert reg.expander_for("zap") is not None
    assert reg.expander_for("zap").id == "zip"


def test_ipc2581_accepts_only_ipc2581_xml(tmp_path: Path) -> None:
    reg = default_registry()
    generic_xml = tmp_path / "plain.xml"
    generic_xml.write_text('<?xml version="1.0"?><root><item>hi</item></root>', encoding="utf-8")
    assert reg.resolve("xml", generic_xml) is None

    ipc_xml = tmp_path / "board.xml"
    ipc_xml.write_text(
        '<?xml version="1.0"?><IPC-2581 revision="B"><Content/></IPC-2581>',
        encoding="utf-8",
    )
    resolved = reg.resolve("xml", ipc_xml)
    assert resolved is not None and resolved.id == "ipc2581"


def test_all_new_connectors_survive_corrupt_bytes_cleanly(tmp_path: Path) -> None:
    reg = default_registry()
    samples = [
        ("bad.ffd", "antenna"),
        ("bad.ibs", "ibis"),
        ("bad.isf", "instrument_trace"),
        ("bad.trc", "instrument_trace"),
        ("bad.wfm", "instrument_trace"),
        ("bad.wrk", "ads"),
        ("bad.cvg", "ipc2581"),
        ("bad.son", "sonnet"),
        ("bad.xnp", "sparam_file"),
    ]
    for name, cid in samples:
        p = tmp_path / name
        p.write_bytes(b"\x00\x01\x02\x03garbage\xff\xfe")
        conn = reg.get(cid)
        assert conn is not None
        try:
            drafts = list(conn.extract(_ctx(p, tmp_path)))
            assert drafts is not None
        except ValueError:
            pass
