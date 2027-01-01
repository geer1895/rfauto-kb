"""Hostile files: what happens when a file is out to break the scan.

Every test here feeds the pipeline (or a connector directly) an input built to
misbehave, and asks for the guarantees of ``pipeline.py``: the scan finishes in
bounded time; no exception reaches the caller; the file ends up ``failed``,
``degraded``, ``empty`` or ``too_large`` with a truthful reason, never ``ok``
with invented content; the source tree is byte-for-byte unchanged; nothing is
created outside the library; a small input does not turn into gigabytes of
work; and content that is kept is what the file actually states.

Fixtures are built in code inside ``tmp_path``; nothing hostile is committed.
"""

from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import shutil
import struct
import sys
import tarfile
import time
import zipfile
import zlib
from pathlib import Path

import pytest

from conftest import file_row, make_ingestor, snapshot
from design_kb import ids
from design_kb import ocr as ocr_module
from design_kb import pipeline as pipeline_module
from design_kb.config import IngestSettings, RootConfig
from design_kb.connectors import ansys as ansys_module
from design_kb.connectors import cad as cad_module
from design_kb.connectors.catalog import CatalogConnector
from design_kb.connectors.images import ImageConnector, SvgConnector
from design_kb.connectors.markup import EpubConnector, HtmlConnector
from design_kb.connectors.text import TextConnector
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord
from design_kb.registry import build_registry

ROOT = "probe"


# --------------------------------------------------------------------- helpers
def needs(*modules: str) -> pytest.MarkDecorator:
    """Skip a test or a class when an optional library the reader works through is not installed."""
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    return pytest.mark.skipif(bool(missing), reason=f"needs: {', '.join(missing)}")


def hostile_settings(**over) -> IngestSettings:
    """Small caps and no text recognition, so every bomb stays tiny and quick."""
    defaults = {"ocr": False}
    defaults.update(over)
    return IngestSettings(**defaults)


def run_scan(home: Path, data: Path, settings: IngestSettings | None = None, registry=None,
             force: bool = False):
    """A full scan of ``data``. Returns (store, report, elapsed seconds)."""
    store, ingestor = make_ingestor(home, registry=registry, settings=settings or hostile_settings())
    started = time.monotonic()
    report = ingestor.scan(RootConfig(name=ROOT, path=data), force=force)
    elapsed = time.monotonic() - started
    return store, report, elapsed


def assert_untouched(tmp_path: Path, data: Path, before: dict) -> None:
    """The tree is byte-for-byte as it was, and nothing appeared outside it."""
    assert snapshot(data) == before
    assert {entry.name for entry in tmp_path.iterdir()} <= {"data", "lib"}


def asset_fields(store, rel: str, kind: str | None = None) -> dict:
    """The fields of the (first) asset of a file, of one kind when given."""
    sql = ("SELECT a.fields_json FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
           "JOIN files f ON f.file_id = fa.file_id WHERE f.root_id = ? AND f.rel_path = ?")
    params: list = [ROOT, rel]
    if kind:
        sql += " AND a.kind = ?"
        params.append(kind)
    row = store.conn.execute(sql + " LIMIT 1", params).fetchone()
    assert row is not None, f"no asset was written for {rel}"
    return json.loads(row[0])


def document_fields(store, rel: str) -> dict:
    return asset_fields(store, rel, kind="document")


def asset_texts(store, rel: str) -> list[str]:
    return [r[0] for r in store.conn.execute(
        "SELECT a.text FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
        "JOIN files f ON f.file_id = fa.file_id WHERE f.root_id = ? AND f.rel_path = ?",
        (ROOT, rel),
    )]


def ctx_for(path: Path, home: Path, **settings) -> ExtractContext:
    """A connector context for one file, like the pipeline would hand out."""
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size, mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64,
        root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", dict(settings))


def patch_claimed_size(path: Path, member: str, claimed: int) -> None:
    """Make the archive claim ``claimed`` bytes for ``member``, whatever it holds."""
    raw = bytearray(path.read_bytes())
    name = member.encode("ascii")
    local = raw.find(name)
    assert local > 0, "member name not found in the local header"
    struct.pack_into("<I", raw, local - 30 + 22, claimed)  # local header, uncompressed size
    central = raw.find(name, local + len(name))
    assert central > 0, "member name not found in the central directory"
    struct.pack_into("<I", raw, central - 46 + 24, claimed)  # central directory, same field
    path.write_bytes(bytes(raw))


def patch_member_name(path: Path, old: str, new: str) -> None:
    assert len(old) == len(new), "the patch keeps the length, so the layout stands"
    raw = path.read_bytes()
    assert raw.count(old.encode("ascii")) == 2  # local header and central directory
    path.write_bytes(raw.replace(old.encode("ascii"), new.encode("ascii")))


def set_encrypted_flag(path: Path, member: str) -> None:
    raw = bytearray(path.read_bytes())
    name = member.encode("ascii")
    local = raw.find(name)
    struct.pack_into("<H", raw, local - 30 + 6, 0x1)
    central = raw.find(name, local + len(name))
    struct.pack_into("<H", raw, central - 46 + 8, 0x1)
    path.write_bytes(bytes(raw))


def png_header(width: int, height: int) -> bytes:
    """A PNG that is nothing but its header: the size claims everything."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">II", width, height) + bytes([8, 0, 0, 0, 0])
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def exif_bytes() -> bytes:
    """A minimal EXIF payload, laid out by hand: camera fields, artist, copyright, GPS."""
    BYTE, ASCII, LONG, RATIONAL = 1, 2, 4, 5

    def value_bytes(typ: int, values) -> bytes:
        if isinstance(values, str):
            return values.encode("ascii") + b"\x00"
        if typ == RATIONAL:
            return b"".join(struct.pack(">II", int(a), int(b)) for a, b in values)
        return b"".join(struct.pack({BYTE: ">B", LONG: ">I"}[typ], v) for v in values)

    def data_size(entries) -> int:
        return sum(len(value_bytes(t, v)) for t, _typ, v in entries if len(value_bytes(t, v)) > 4)

    def render(entries, data_base: int):
        ifd = struct.pack(">H", len(entries))
        laid = b""
        cursor = data_base + 2 + 12 * len(entries) + 4
        for tag, typ, values in sorted(entries):
            raw = value_bytes(typ, values)
            count = len(raw) if typ == ASCII else len(values)
            if len(raw) <= 4:
                field = raw.ljust(4, b"\x00")
            else:
                field = struct.pack(">I", cursor + len(laid))
                laid += raw
            ifd += struct.pack(">HHI", tag, typ, count) + field
        return ifd + struct.pack(">I", 0), laid

    plain = [
        (271, ASCII, "TestCam"),            # Make
        (272, ASCII, "MX-100"),             # Model
        (305, ASCII, "Sketchpad 1.0"),      # Software
        (315, ASCII, "Anon Photographer"),  # Artist: not ours to index
        (33432, ASCII, "(c) Tester"),       # Copyright: neither
    ]
    exif_entries = [(36867, ASCII, "2026:01:01 00:00:00")]
    gps_entries = [(1, ASCII, "N"), (2, RATIONAL, [(37, 1), (30, 1), (0, 1)])]

    ifd0_len = 2 + 12 * (len(plain) + 2) + 4  # two pointers join IFD0
    exif_off = 8 + ifd0_len + data_size(plain)
    gps_off = exif_off + 2 + 12 * len(exif_entries) + 4 + data_size(exif_entries)
    ifd0_entries = plain + [(34665, LONG, [exif_off]), (34853, LONG, [gps_off])]

    parts = b"Exif\x00\x00MM\x00\x2a" + struct.pack(">I", 8)
    body, laid = render(ifd0_entries, 8)
    parts += body + laid
    body, laid = render(exif_entries, exif_off)
    parts += body + laid
    body, laid = render(gps_entries, gps_off)
    parts += body + laid
    return parts


def step_file(tmp_path: Path, body: str, name: str = "part.step") -> Path:
    path = tmp_path / name
    path.write_text(
        "ISO-10303-21;\nHEADER;\n"
        "FILE_DESCRIPTION((''),'2;1');\n"
        "FILE_NAME('part.step','2026-01-01T00:00:00',(''),(''),'','','');\n"
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));\n"
        "ENDSEC;\nDATA;\n" + body + "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    return path


CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


# ------------------------------------------------------------------- archives
class TestHostileArchives:
    """A zip that is out to get the expander: bombs, lies, escapes, junk."""

    def test_thousands_of_members_stop_at_the_cap(self, tmp_path, home, data):
        data.mkdir()
        with zipfile.ZipFile(data / "many.zip", "w") as archive:
            for index in range(200):
                archive.writestr(f"f{index:03d}.zz0", str(index))
        before = snapshot(data)
        settings = hostile_settings(archive_max_members=25)
        store, report, elapsed = run_scan(home, data, settings)

        assert elapsed < 30 and report.failed == 0
        assert asset_fields(store, "many.zip")["n_members"] == 25  # the cap, not the zip, decides
        assert_untouched(tmp_path, data, before)

    def test_zip_bomb_stops_at_the_total_cap_and_passes_under_it(self, tmp_path, home, data):
        data.mkdir()
        with zipfile.ZipFile(data / "bomb.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("zeros.txt", b"a" * (4 << 20))  # 4 MB extractable text that compresses to kilobytes
        before = snapshot(data)

        store, report, elapsed = run_scan(home, data, hostile_settings(archive_max_total_mb=1))
        assert elapsed < 30 and report.ok == 1
        assert asset_fields(store, "bomb.zip")["n_members"] == 0  # nothing was unpacked
        assert_untouched(tmp_path, data, before)

        store, report, elapsed = run_scan(home, data, hostile_settings(archive_max_total_mb=8),
                                          force=True)
        assert elapsed < 30 and report.ok == 2  # the archive and its one member
        assert asset_fields(store, "bomb.zip")["n_members"] == 1  # inside the cap it is read
        assert_untouched(tmp_path, data, before)

    def test_a_lying_size_is_not_trusted_when_hashing(self, tmp_path, home, data):
        data.mkdir()
        path = data / "lie.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("pad.zz0", b"\0" * 100_000)
        patch_claimed_size(path, "pad.zz0", 16)  # claims 16 bytes, holds a hundred thousand
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data, hostile_settings(archive_max_hash_mb=1))

        assert elapsed < 30 and report.ok == 2  # the archive and the cataloged member
        row = file_row(store, ROOT, "lie.zip#pad.zz0")
        # The hash was cut off at the size the archive claims: no digest was earned.
        assert row["content_sha256"] == ""
        assert_untouched(tmp_path, data, before)

    def test_a_lying_size_is_not_trusted_when_extracting(self, tmp_path, home, data):
        data.mkdir()
        path = data / "lie2.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("lie.md", b"\0" * 100_000)
            archive.writestr("good.txt", "genuine")
        patch_claimed_size(path, "lie.md", 16)
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.ok == 2  # the archive and the honest member
        assert store.get_file(ROOT, "lie2.zip#lie.md") is None  # not written, not read
        assert "lie.md" not in [item["name"] for item in asset_fields(store, "lie2.zip")["members"]]
        good = file_row(store, ROOT, "lie2.zip#good.txt")
        assert good["status"] == "ok"  # the honest member still went through
        assert_untouched(tmp_path, data, before)

    def test_traversal_names_stay_inside_the_scratch_folder(self, tmp_path, home, data):
        data.mkdir()
        with zipfile.ZipFile(data / "evil.zip", "w") as archive:
            archive.writestr("good.txt", "genuine")
            archive.writestr("../outside.txt", "escape")
            archive.writestr("a/../../up.txt", "escape")
            archive.writestr("sub/../../up2.txt", "escape")
            archive.writestr("C:/abs.txt", "escape")
            archive.writestr("a\\..\\..\\back.txt", "escape")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.ok == 2 and report.failed == 0
        assert file_row(store, ROOT, "evil.zip#good.txt")["status"] == "ok"
        for rel in ("outside.txt", "up.txt", "up2.txt", "abs.txt", "back.txt"):
            assert not any(rel == entry.name for entry in tmp_path.iterdir())
        assert_untouched(tmp_path, data, before)

    def test_empty_and_separator_only_names_are_skipped(self, tmp_path, home, data):
        data.mkdir()
        with zipfile.ZipFile(data / "weird.zip", "w") as archive:
            if sys.version_info >= (3, 12):  # 3.11's zipfile cannot write an empty name at all
                archive.writestr("", "no name at all")
            archive.writestr("/", "only a separator")
            archive.writestr("real.txt", "genuine")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.ok == 2  # the archive and the one real member
        assert store.get_file(ROOT, "weird.zip#") is None
        assert store.get_file(ROOT, "weird.zip#/") is None
        assert file_row(store, ROOT, "weird.zip#real.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_a_nul_in_a_member_name_does_not_sink_the_archive(self, tmp_path, home, data):
        data.mkdir()
        path = data / "nul_member.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("swap.txt", "hostile name")
            archive.writestr("good.md", "# genuine\n\nstill here\n")
        patch_member_name(path, "swap.txt", "swa\x00t.md")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30
        # The archive stands; the hostile member is cataloged under the mangled
        # name the zip layer reads (it stops at the NUL), never written to disk.
        assert report.ok == 3 and report.degraded == 0 and report.failed == 0
        assert file_row(store, ROOT, "nul_member.zip#good.md")["status"] == "ok"
        rels = [row["rel_path"] for row in store.conn.execute(
            "SELECT rel_path FROM files WHERE container = 'nul_member.zip'")]
        assert all("\x00" not in rel for rel in rels)
        assert not any("swa" in entry.name for entry in tmp_path.iterdir())
        assert_untouched(tmp_path, data, before)

    def test_encrypted_members_are_listed_nowhere(self, tmp_path, home, data):
        data.mkdir()
        path = data / "locked.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("secret.txt", "unreadable in truth")
            archive.writestr("open.txt", "readable")
        set_encrypted_flag(path, "secret.txt")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        assert store.get_file(ROOT, "locked.zip#secret.txt") is None  # not read, not cataloged
        assert file_row(store, ROOT, "locked.zip#open.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_nested_archives_stop_at_archive_depth(self, tmp_path, home, data):
        data.mkdir()
        innermost = data / "_deep.zip"
        with zipfile.ZipFile(innermost, "w") as deep:
            deep.writestr("a.txt", "three levels down")
        with zipfile.ZipFile(data / "_mid.zip", "w") as mid:
            mid.write(innermost, "deep.zip")
        with zipfile.ZipFile(data / "outer.zip", "w") as outer:
            outer.write(data / "_mid.zip", "mid.zip")
        (data / "_deep.zip").unlink()
        (data / "_mid.zip").unlink()
        before = snapshot(data)
        settings = hostile_settings(archive_depth=2)
        store, report, elapsed = run_scan(home, data, settings)

        assert elapsed < 30 and report.failed == 0
        assert file_row(store, ROOT, "outer.zip#mid.zip")["status"] == "ok"
        deep_zip = file_row(store, ROOT, "outer.zip#mid.zip#deep.zip")
        assert deep_zip["status"] == "ok" and deep_zip["connector_id"] == "catalog"
        assert deep_zip["level"] == 0  # at the depth cap it is registered, not unpacked
        assert store.get_file(ROOT, "outer.zip#mid.zip#deep.zip#a.txt") is None
        assert_untouched(tmp_path, data, before)

    def test_truncated_zips_tars_and_unknown_containers_are_recorded(self, tmp_path, home, data):
        data.mkdir()
        full = data / "_tmp.zip"
        with zipfile.ZipFile(full, "w") as archive:
            archive.writestr("a.txt", "aaa")
            archive.writestr("b.txt", "bbb")
        raw = full.read_bytes()
        (data / "truncated.zip").write_bytes(raw[: len(raw) // 2])
        full.unlink()

        with tarfile.open(data / "shapes.tar", "w") as tar:
            info = tarfile.TarInfo("note.txt")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"hi"))
            link = tarfile.TarInfo("sneaky")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)
            device = tarfile.TarInfo("device")
            device.type = tarfile.CHRTYPE
            device.devmajor, device.devminor = 1, 3
            tar.addfile(device)
        (data / "bundle.7z").write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\0" * 32)
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        broken = file_row(store, ROOT, "truncated.zip")
        assert broken["status"] == "degraded" and broken["error"]
        tar_row = file_row(store, ROOT, "shapes.tar")
        assert tar_row["status"] == "ok" and tar_row["level"] == 1  # safely unpacked by TarExpander
        assert store.get_file(ROOT, "shapes.tar#sneaky") is None
        assert store.get_file(ROOT, "shapes.tar#device") is None
        sevenz = file_row(store, ROOT, "bundle.7z")  # not claimed by any expander: catalog only
        assert sevenz["status"] == "ok" and sevenz["level"] == 0
        assert_untouched(tmp_path, data, before)

    @pytest.mark.filterwarnings("ignore:Duplicate name:UserWarning")
    def test_two_members_with_one_name_do_not_overwrite_each_other(self, tmp_path, home, data):
        data.mkdir()
        with zipfile.ZipFile(data / "dup.zip", "w") as archive:
            archive.writestr("dup.txt", "first")
            archive.writestr("dup.txt", "second")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.ok == 2  # the archive and the first member
        text = "\n".join(asset_texts(store, "dup.zip#dup.txt"))
        assert "first" in text and "second" not in text
        assert_untouched(tmp_path, data, before)


# --------------------------------------------------------------------- markup
@needs("bs4")  # the reader steps aside without its library
class TestHostileMarkup:
    """Pages and books that want to run something, fetch something, or expand."""

    def test_entities_pointing_at_local_files_are_not_expanded(self, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("TOPSECRET", encoding="utf-8")
        page = (
            f'<!DOCTYPE html [<!ENTITY xxe SYSTEM "file:///{secret.as_posix()}">'
            '<!ENTITY b "&xxe;&xxe;&xxe;">]>\n'
            "<html><head><title>Entities</title></head><body><p>&b;</p></body></html>"
        )
        path = tmp_path / "xxe.html"
        path.write_text(page, encoding="utf-8")
        started = time.monotonic()
        drafts = HtmlConnector().extract(ctx_for(path, tmp_path))
        elapsed = time.monotonic() - started

        assert elapsed < 20
        assert drafts
        assert all("TOPSECRET" not in draft.text for draft in drafts)
        assert all("TOPSECRET" not in json.dumps(draft.fields, default=str) for draft in drafts)

    def test_billion_laughs_is_a_small_page_here(self, tmp_path):
        lines = ['<!DOCTYPE html [<!ENTITY a "LOL">']
        names = "abcdef"
        for previous, name in zip(names, names[1:], strict=False):
            lines.append('<!ENTITY {} "{}">'.format(name, ("&" + previous + ";") * 10))
        lines.append("]>")
        page = "\n".join(lines) + "<html><body><p>&f;</p></body></html>"
        path = tmp_path / "laughs.html"
        path.write_text(page, encoding="utf-8")
        started = time.monotonic()
        drafts = HtmlConnector().extract(ctx_for(path, tmp_path))
        elapsed = time.monotonic() - started

        assert elapsed < 20 and drafts
        assert sum(len(draft.text) for draft in drafts) < 10_000  # no explosion, no hang

    def test_scripts_and_handlers_are_neither_run_nor_shown(self, tmp_path):
        page = (
            "<html><head><title>Handlers</title></head><body>"
            '<h1>Divider</h1><p>Real prose about a divider.</p>'
            '<script>alert("tracked")</script>'
            '<img src="x.png" onerror="pwned()">'
            '<a href="javascript:evil()">link</a>'
            "</body></html>"
        )
        path = tmp_path / "handlers.html"
        path.write_text(page, encoding="utf-8")
        drafts = HtmlConnector().extract(ctx_for(path, tmp_path))

        texts = "\n".join(draft.text for draft in drafts)
        fields = json.dumps([draft.fields for draft in drafts], default=str)
        assert "alert" not in texts and "pwned" not in texts and "javascript" not in texts
        assert "tracked" not in fields and "pwned()" not in fields
        assert any(draft.kind == "document" and draft.fields.get("title") == "Handlers" for draft in drafts)

    def test_frames_are_skipped_and_nothing_is_fetched(self, tmp_path):
        page = (
            "<html><head><title>Frames</title></head><body>"
            '<iframe src="https://internal.example/one"><p>FRAME TEXT</p></iframe>'
            '<embed src="http://127.0.0.1:1/x.swf">'
            '<img src="http://127.0.0.1:1/track.png" alt="beacon">'
            '<object data="http://127.0.0.1:1/o"><p>Object fallback prose.</p></object>'
            "</body></html>"
        )
        path = tmp_path / "frames.html"
        path.write_text(page, encoding="utf-8")
        started = time.monotonic()
        drafts = HtmlConnector().extract(ctx_for(path, tmp_path))
        elapsed = time.monotonic() - started

        assert elapsed < 20 and drafts  # a fetch would have failed the page loudly
        texts = "\n".join(draft.text for draft in drafts)
        assert "FRAME TEXT" not in texts
        assert "Object fallback prose." in texts  # offered as prose, never executed

    def test_one_enormous_line_is_cut_not_swallowed(self, tmp_path):
        page = "<html><body><div>" + "word " * 1_000_000 + "</div></body></html>"
        path = tmp_path / "huge.html"
        path.write_text(page, encoding="utf-8")
        started = time.monotonic()
        drafts = HtmlConnector().extract(ctx_for(path, tmp_path))
        elapsed = time.monotonic() - started

        assert elapsed < 30 and drafts
        sections = [draft for draft in drafts if draft.kind == "section"]
        assert len(sections) > 50
        assert all(len(section.text) <= 6100 for section in sections)

    def test_an_epub_with_entities_refuses_its_package_document(self, tmp_path):
        package = (
            '<?xml version="1.0"?><!DOCTYPE package [<!ENTITY x "y">]>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"/>'
        )
        path = tmp_path / "book.epub"
        with zipfile.ZipFile(path, "w") as book:
            book.writestr("META-INF/container.xml", CONTAINER)
            book.writestr("OEBPS/content.opf", package)
        started = time.monotonic()
        drafts = EpubConnector().extract(ctx_for(path, tmp_path))
        elapsed = time.monotonic() - started

        assert elapsed < 20 and drafts
        notes = drafts[0].fields.get("notes") or []
        assert any("package document could not be read" in note for note in notes)

    def test_an_epub_chapter_that_escapes_is_missing_not_followed(self, tmp_path):
        package = (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<manifest><item id="c1" href="../../escape.xhtml" media-type="application/xhtml+xml"/></manifest>'
            "<spine><itemref idref=\"c1\"/></spine></package>"
        )
        path = tmp_path / "escaper.epub"
        with zipfile.ZipFile(path, "w") as book:
            book.writestr("META-INF/container.xml", CONTAINER)
            book.writestr("OEBPS/content.opf", package)
        drafts = EpubConnector().extract(ctx_for(path, tmp_path))

        notes = drafts[0].fields.get("notes") or []
        assert any("chapter 1 is missing" in note for note in notes)
        assert not (tmp_path / "escape.xhtml").exists()

    def test_a_broken_epub_container_says_so(self, tmp_path):
        path = tmp_path / "broken.epub"
        with zipfile.ZipFile(path, "w") as book:
            book.writestr("META-INF/container.xml", "<container><rootfiles>")
        drafts = EpubConnector().extract(ctx_for(path, tmp_path))

        notes = drafts[0].fields.get("notes") or []
        assert any("no package document found" in note for note in notes)
        assert not any(draft.kind == "section" for draft in drafts)


# --------------------------------------------------------------------- images
@needs("PIL")  # the reader steps aside without its library
class TestHostileImages:
    """Pictures that are bombs, lies, or carry more about their owner than we want."""

    def test_svg_with_entities_is_registered_not_parsed(self, tmp_path):
        drawing = (
            '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "LOL">]>'
            '<svg xmlns="http://www.w3.org/2000/svg"><text>&a;&a;&a;</text></svg>'
        )
        path = tmp_path / "ent.svg"
        path.write_text(drawing, encoding="utf-8")
        started = time.monotonic()
        (draft,) = list(SvgConnector().extract(ctx_for(path, tmp_path, ocr=False)))
        elapsed = time.monotonic() - started

        assert elapsed < 20
        assert draft.fields.get("note") == "declares XML entities: registered, not parsed"
        assert "LOL" not in draft.text

    def test_svg_script_is_counted_and_never_shown(self, tmp_path):
        drawing = (
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
            "<script>alert(1)</script>"
            "<text>RefLabel</text>"
            '<a xlink:href="javascript:evil()"><rect width="4" height="4"/></a>'
            '<image xlink:href="http://127.0.0.1:1/beacon.png" width="8" height="8"/>'
            "</svg>"
        )
        path = tmp_path / "scripty.svg"
        path.write_text(drawing, encoding="utf-8")
        (draft,) = list(SvgConnector().extract(ctx_for(path, tmp_path, ocr=False)))

        assert "has-script" in draft.tags
        assert "alert" not in draft.text and "RefLabel" in draft.text
        references = "\n".join(draft.fields.get("references", []))
        assert "javascript:evil()" in references  # recorded as what the file states
        assert "127.0.0.1" in references  # and never fetched: the URL is dead and nothing failed

    def test_svg_huge_and_non_numeric_geometry_stays_a_record(self, tmp_path):
        drawing = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="1e308px" height="1e308px" '
            'viewBox="0 0 1e308 1e308"><path d="M NaN NaN L 1e300 1e300"/></svg>'
        )
        path = tmp_path / "geometry.svg"
        path.write_text(drawing, encoding="utf-8")
        (draft,) = list(SvgConnector().extract(ctx_for(path, tmp_path, ocr=False)))

        json.dumps(draft.fields, allow_nan=False)  # the record is strict JSON, infinity and all
        assert draft.fields["view_box"].startswith("0 0 1e308")

    def test_svg_nested_twenty_thousand_deep_is_bounded(self, tmp_path):
        drawing = '<svg xmlns="http://www.w3.org/2000/svg">' + "<g>" * 20_000 + "</g>" * 20_000 + "</svg>"
        path = tmp_path / "deep.svg"
        path.write_text(drawing, encoding="utf-8")
        started = time.monotonic()
        (draft,) = list(SvgConnector().extract(ctx_for(path, tmp_path, ocr=False)))
        elapsed = time.monotonic() - started

        assert elapsed < 20 and draft.kind == "vector"

    @pytest.mark.filterwarnings("ignore:Image size \\(121000000 pixels\\) exceeds limit")
    def test_a_decompression_bomb_is_recorded_not_decoded(self, tmp_path):
        path = tmp_path / "bomb.png"
        path.write_bytes(png_header(11_000, 11_000))  # 121 megapixels claimed by 70 bytes
        started = time.monotonic()
        (draft,) = list(ImageConnector().extract(ctx_for(path, tmp_path, ocr=False)))
        elapsed = time.monotonic() - started

        assert elapsed < 20
        assert (draft.fields["width"], draft.fields["height"]) == (11_000, 11_000)

    def test_a_bomb_beyond_the_libraries_patience_is_degraded_with_the_reason(self, tmp_path):
        path = tmp_path / "megabomb.png"
        path.write_bytes(png_header(20_000, 20_000))  # past twice PIL's bomb limit
        with pytest.raises(ValueError, match="image could not be read"):
            list(ImageConnector().extract(ctx_for(path, tmp_path, ocr=False)))

    def test_truncated_garbage_and_lying_images_are_recorded_truthfully(self, tmp_path, home, data):
        data.mkdir()
        honest = data / "_tmp.png"
        from PIL import Image

        Image.new("L", (64, 64), 120).save(honest, format="PNG")
        raw = honest.read_bytes()
        honest.unlink()
        (data / "truncated.png").write_bytes(raw[:-50])
        (data / "junk.png").write_bytes(b"not a picture at all")
        (data / "disguised.jpg").write_bytes(raw)  # a PNG wearing a .jpg name
        (data / "plain.txt").write_text("still fine", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        assert file_row(store, ROOT, "truncated.png")["status"] == "ok"  # its header is honest
        assert file_row(store, ROOT, "junk.png")["status"] == "degraded"
        disguised = file_row(store, ROOT, "disguised.jpg")
        assert disguised["status"] == "ok"
        assert '"format": "PNG"' in json.dumps(asset_fields(store, "disguised.jpg"))
        assert file_row(store, ROOT, "plain.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_private_exif_is_dropped_and_camera_fields_kept(self, tmp_path):
        from PIL import Image

        path = tmp_path / "private.jpg"
        Image.new("RGB", (40, 30), (10, 200, 10)).save(path, format="JPEG", exif=exif_bytes())
        (draft,) = list(ImageConnector().extract(ctx_for(path, tmp_path, ocr=False)))
        fields = draft.fields

        assert fields.get("camera_make") == "TestCam" and fields.get("camera_model") == "MX-100"
        assert fields.get("date_time_original") == "2026:01:01 00:00:00"
        assert "artist" not in fields and "copyright" not in fields
        dropped = set(fields.get("tags_dropped", []))
        assert {"artist", "copyright", "GPS"} <= dropped
        assert "Anon Photographer" not in json.dumps(fields)  # nowhere in the record

    def test_ocr_never_receives_more_pixels_than_the_budget_allows(self, tmp_path, monkeypatch):
        from PIL import Image

        seen: dict = {}

        def fake_engine(source):
            if isinstance(source, (str, Path)):
                seen["kind"] = "path"
                seen["pixels"] = math.prod(Image.open(source).size)
            else:
                seen["kind"] = "bytes"
                seen["pixels"] = math.prod(Image.open(io.BytesIO(source)).size)
            return [], 0.0

        monkeypatch.setattr(ocr_module, "engine", lambda: fake_engine)
        big = tmp_path / "big.png"
        Image.new("L", (3000, 3000)).save(big, format="PNG")  # 9 megapixels
        ocr_module.recognize(big, max_pixels=1_000_000)
        assert seen["kind"] == "bytes" and seen["pixels"] <= 1_010_000

        small = tmp_path / "small.png"
        Image.new("L", (200, 100)).save(small, format="PNG")
        ocr_module.recognize(small, max_pixels=1_000_000)
        assert seen["kind"] == "path"  # small enough: the engine reads it as it likes


# ------------------------------------------------------------------------- CAD
class TestHostileCad:
    """Model files whose numbers are not numbers and whose names are not names."""

    def test_step_coordinates_that_are_not_numbers_take_no_part(self, tmp_path):
        body = (
            "#1=CARTESIAN_POINT('good',(1.0,2.0,3.0));\n"
            "#2=CARTESIAN_POINT('broken',(1.2.3,2.0,3.0));\n"
            "#3=CARTESIAN_POINT('infinite',(1e400,0.0,0.0));\n"
            "#4=MANIFOLD_SOLID_BREP('b',#1);\n"
        )
        path = step_file(tmp_path, body)
        (draft,) = list(cad_module.CadConnector().extract(ctx_for(path, tmp_path)))
        fields = draft.fields

        assert fields["n_points"] == 2  # the broken one is skipped, the infinity is read as written
        assert fields["derived"]["points_ignored"] == 1  # the infinity took no part in the extent
        json.dumps(fields, allow_nan=False)  # and the record is strict JSON

    def test_stl_headers_that_lie_and_floats_that_are_not(self, tmp_path):
        binary = tmp_path / "lie.stl"
        header = b"lying header".ljust(80, b"\0")
        facet = struct.pack("<12fH", *([0.0] * 12), 0) + b"\0\0"
        binary.write_bytes(header + struct.pack("<I", 5) + facet)  # declares 5 facets, holds 1

        ascii_bad = tmp_path / "nan.stl"
        ascii_bad.write_text(
            "solid bad\nfacet normal 0 0 0\n outer loop\n"
            " vertex 1.2.3 2 3\n vertex nan inf 1\n vertex 1 2 3\n"
            "endloop\nendfacet\nendsolid bad\n",
            encoding="utf-8",
        )
        connector = cad_module.CadConnector()
        (binary_draft,) = list(connector.extract(ctx_for(binary, tmp_path)))
        (ascii_draft,) = list(connector.extract(ctx_for(ascii_bad, tmp_path)))

        assert binary_draft.fields["n_facets"] == 1  # counted from what is there, not claimed
        assert ascii_draft.fields["n_points"] == 1  # the broken lines are skipped, not fatal
        json.dumps(binary_draft.fields, allow_nan=False)
        json.dumps(ascii_draft.fields, allow_nan=False)  # no NaN or infinity reaches the record

    def test_obj_and_vrml_names_that_run_for_megabytes_are_capped(self, tmp_path):
        obj = tmp_path / "huge.obj"
        obj.write_text("o " + "x" * 2_000_000 + "\nv 1 2 3\n", encoding="utf-8")
        wrl = tmp_path / "huge.wrl"
        wrl.write_text("DEF " + "y" * 2_000_000 + " Group {}\n", encoding="utf-8")
        connector = cad_module.CadConnector()

        started = time.monotonic()
        (obj_draft,) = list(connector.extract(ctx_for(obj, tmp_path)))
        (wrl_draft,) = list(connector.extract(ctx_for(wrl, tmp_path)))
        elapsed = time.monotonic() - started

        assert elapsed < 30
        assert len(obj_draft.text) < 10_000 and len(wrl_draft.text) < 10_000
        assert obj_draft.fields["counts"]["o"] == 1

    def test_a_ply_claiming_trillions_of_elements_allocates_nothing(self, tmp_path):
        path = tmp_path / "greedy.ply"
        path.write_text(
            "ply\nformat ascii 1.0\nelement vertex 10000000000000\n"
            "property float x\nend_header\n",
            encoding="utf-8",
        )
        started = time.monotonic()
        (draft,) = list(cad_module.CadConnector().extract(ctx_for(path, tmp_path)))
        elapsed = time.monotonic() - started

        assert elapsed < 10
        assert draft.fields["elements"]["vertex"] == 10_000_000_000_000  # recorded, never built

    def test_a_dxf_with_unbalanced_group_codes_is_survivable(self, tmp_path):
        path = tmp_path / "ragged.dxf"
        path.write_text("0\nSECTION\n2\nENTITIES\n0\nLINE\n8\nLayer1\n10\n1.0\n", encoding="utf-8")
        started = time.monotonic()
        (draft,) = list(cad_module.CadConnector().extract(ctx_for(path, tmp_path)))
        elapsed = time.monotonic() - started

        assert elapsed < 10 and draft.fields["format"] == "DXF"
        assert draft.fields["entity_types"].get("LINE") == 1

    def test_a_3mf_whose_model_is_bigger_than_claimed_is_not_read(self, tmp_path):
        path = tmp_path / "lie.3mf"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as box:
            box.writestr("3D/3dmodel.xml", "<model>" + "x" * 100_000 + "</model>")
        patch_claimed_size(path, "3D/3dmodel.xml", 16)
        (draft,) = list(cad_module.CadConnector().extract(ctx_for(path, tmp_path)))

        note = draft.fields.get("note") or ""
        assert "not what the archive says" in note or "larger than the archive claims" in note


# ------------------------------------------------------------------------- PDF
@needs("pypdfium2")  # the reader steps aside without its library
class TestHostilePdf:
    """Documents that lie about their pages, their size, or their locks."""

    def test_an_encrypted_pdf_is_degraded_with_the_reason(self, tmp_path, home, data):
        from pypdf import PdfWriter

        data.mkdir()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.encrypt("secret")
        with open(data / "locked.pdf", "wb") as handle:
            writer.write(handle)
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        locked = file_row(store, ROOT, "locked.pdf")
        assert locked["status"] == "degraded" and "could not be opened" in locked["error"]
        assert_untouched(tmp_path, data, before)

    def test_a_broken_xref_is_recorded_not_fatal(self, tmp_path, home, data):
        data.mkdir()
        body = (
            "%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            "2 0 obj\n<< /Type /Pages /Count 1 /Kids [3 0 R] >>\nendobj\n"
            "3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n"
            "%%EOF\n"
        )
        (data / "broken.pdf").write_bytes(body.encode("ascii"))
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0  # degraded or read, never a crash
        row = file_row(store, ROOT, "broken.pdf")
        assert row["status"] in ("ok", "degraded") and (row["error"] or row["n_assets"] >= 1)
        assert_untouched(tmp_path, data, before)

    def test_reading_stops_at_the_time_budget_when_pages_claim_thousands(self, tmp_path, home, data):
        from pypdf import PdfWriter

        data.mkdir()
        writer = PdfWriter()
        for _ in range(2500):
            writer.add_blank_page(width=200, height=200)
        with open(data / "many.pdf", "wb") as handle:
            writer.write(handle)
        before = snapshot(data)
        settings = hostile_settings(doc_budget_s=0)
        store, report, elapsed = run_scan(home, data, settings)

        assert elapsed < 20 and report.ok == 1 and report.failed == 0
        fields = document_fields(store, "many.pdf")
        assert fields["n_pages"] == 2500  # the claim is recorded
        assert any("reading stopped at page" in note for note in fields.get("notes", []))
        assert fields.get("pages_failed", []) == [] or len(fields["pages_failed"]) < 50
        assert_untouched(tmp_path, data, before)

    def test_a_huge_page_is_rendered_within_the_pixel_budget(self, tmp_path, home, data, monkeypatch):
        from reportlab.pdfgen import canvas as rl_canvas

        data.mkdir()
        sheet = rl_canvas.Canvas(str(data / "bigpage.pdf"), pagesize=(2000, 2000), invariant=1)
        sheet.showPage()
        sheet.save()
        before = snapshot(data)

        seen: dict = {}

        def fake_recognize(image, **kwargs):
            seen["pixels"] = image.size[0] * image.size[1]
            return ocr_module.OcrResult(lines=[], seconds=0.0)

        monkeypatch.setattr(ocr_module, "available", lambda: True)
        monkeypatch.setattr(ocr_module, "recognize", fake_recognize)
        settings = hostile_settings(ocr=True, ocr_max_pixels=1_000_000, doc_budget_s=30)
        store, report, elapsed = run_scan(home, data, settings)

        assert elapsed < 30 and report.ok == 1
        assert 950_000 <= seen["pixels"] <= 1_010_000  # scaled down to the budget, not 16 megapixels
        assert_untouched(tmp_path, data, before)

    def test_an_absurd_page_size_is_never_rendered_at_all(self, tmp_path, home, data):
        from reportlab.pdfgen import canvas as rl_canvas

        data.mkdir()
        sheet = rl_canvas.Canvas(str(data / "giant.pdf"), pagesize=(1_000_000, 1_000_000), invariant=1)
        sheet.showPage()
        sheet.save()
        before = snapshot(data)
        settings = hostile_settings(ocr=True, ocr_max_pixels=1_000_000)
        store, report, elapsed = run_scan(home, data, settings)

        assert elapsed < 30 and report.failed == 0  # no render, no allocation, no crash
        row = file_row(store, ROOT, "giant.pdf")
        assert row["status"] in ("ok", "degraded")
        assert_untouched(tmp_path, data, before)


# ---------------------------------------------------------------------- office
@needs("docx", "pptx", "openpyxl")  # the reader steps aside without its library
class TestHostileOffice:
    """Packages that are not packages, carry macros, or claim a million rows."""

    def test_office_files_that_are_not_packages_degrade_with_reasons(self, tmp_path, home, data):
        data.mkdir()
        for name in ("junk.docx", "junk.xlsx", "junk.pptx"):
            (data / name).write_bytes(b"this is not a package")
        (data / "plain.txt").write_text("still fine", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        for name in ("junk.docx", "junk.xlsx", "junk.pptx"):
            row = file_row(store, ROOT, name)
            assert row["status"] == "degraded" and "could not be read" in row["error"]
        assert file_row(store, ROOT, "plain.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def _carry_macros(self, path: Path, part: str) -> None:
        with zipfile.ZipFile(path) as package:
            members = {name: package.read(name) for name in package.namelist()}
        members[part] = b"\xd0\xcf\x11\xe0" + b"a VBA project, as far as this test is concerned"
        with zipfile.ZipFile(path, "w") as package:
            for name, payload in members.items():
                package.writestr(name, payload)

    def test_vba_macros_are_reported_and_never_touched(self, tmp_path, home, data):
        import docx as docx_lib
        import openpyxl
        import pptx as pptx_lib

        data.mkdir()
        word = docx_lib.Document()
        word.add_paragraph("Hello macros", style="Heading 1")
        word.add_paragraph("Body text about the divider.")
        word.save(data / "macro.docx")
        self._carry_macros(data / "macro.docx", "word/vbaProject.bin")

        deck = pptx_lib.Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = "Macros deck"
        deck.save(data / "macro.pptx")
        self._carry_macros(data / "macro.pptx", "ppt/vbaProject.bin")

        book = openpyxl.Workbook()
        book.active["A1"] = 42
        book.save(data / "macro.xlsx")
        self._carry_macros(data / "macro.xlsx", "xl/vbaProject.bin")
        before = snapshot(data)

        store, report, elapsed = run_scan(home, data)
        assert elapsed < 60 and report.failed == 0
        for name in ("macro.docx", "macro.pptx", "macro.xlsx"):
            row = file_row(store, ROOT, name)
            assert row["status"] == "ok"
            fields = document_fields(store, name)
            assert any("VBA macros" in note for note in fields.get("notes", []))
        assert_untouched(tmp_path, data, before)

    def test_a_sheet_claiming_a_million_rows_is_cut_at_sixty(self, tmp_path, home, data):
        import openpyxl

        data.mkdir()
        raw_path = data / "_tmp.xlsx"
        book = openpyxl.Workbook()
        book.active["A1"] = "name"
        book.active["B2"] = 42
        book.save(raw_path)
        with zipfile.ZipFile(raw_path) as package:
            members = {name: package.read(name) for name in package.namelist()}
        raw_path.unlink()
        sheet_name = next(name for name in members if name.startswith("xl/worksheets/"))
        sheet = members[sheet_name].decode("utf-8")
        start = sheet.index("<dimension")
        end = sheet.index("/>", start) + 2
        sheet = sheet[:start] + '<dimension ref="A1:XFD1048576"/>' + sheet[end:]
        members[sheet_name] = sheet.encode("utf-8")
        with zipfile.ZipFile(data / "wide.xlsx", "w") as package:
            for name, payload in members.items():
                package.writestr(name, payload)
        before = snapshot(data)

        store, report, elapsed = run_scan(home, data)
        assert elapsed < 30 and report.ok == 1
        asset = [
            json.loads(row[0])
            for row in store.conn.execute(
                "SELECT a.fields_json FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
                "JOIN files f ON f.file_id = fa.file_id WHERE f.root_id = ? AND f.rel_path = ? "
                "AND a.kind = 'table'",
                (ROOT, "wide.xlsx"),
            )
        ]
        assert asset and asset[0]["rows_shown"] <= 60 and asset[0]["rows_cut"] is True
        assert asset[0]["rows"][0][:2] == ["name", ""]  # the real values are in the shown rows
        assert_untouched(tmp_path, data, before)

    def test_a_docx_with_an_entity_bomb_does_not_expand_it(self, tmp_path, home, data):
        data.mkdir()
        bomb = (
            '<?xml version="1.0"?>\n<!DOCTYPE lolz [\n<!ENTITY a "LOL">\n'
            + "".join(f'<!ENTITY {name} "{"&{chr(ord(name) - 1)};" * 10}">\n'
                      for name in "bcdef")
            + ']>\n<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>&f;</w:t></w:r></w:p></w:body></w:document>"
        )
        with zipfile.ZipFile(data / "bomb.docx", "w") as package:
            package.writestr("[Content_Types].xml",
                             '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org'
                             '/package/2006/content-types"><Default Extension="rels" ContentType='
                             '"application/vnd.openxmlformats-package.relationships+xml"/><Default '
                             'Extension="xml" ContentType="application/xml"/><Override PartName='
                             '"/word/document.xml" ContentType="application/vnd.openxmlformats-'
                             'officedocument.wordprocessingml.document.main+xml"/></Types>')
            package.writestr("_rels/.rels",
                             '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats'
                             '.org/package/2006/relationships"><Relationship Id="rId1" Type="http://'
                             'schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument'
                             '" Target="word/document.xml"/></Relationships>')
            package.writestr("word/document.xml", bomb)
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        row = file_row(store, ROOT, "bomb.docx")
        assert row["status"] == "degraded"  # the reader refused the document
        assert row["n_assets"] >= 1  # and it is still findable
        assert_untouched(tmp_path, data, before)


# ------------------------------------------------------------ text and records
class TestHostileTextAndData:
    """Bytes that are not what their name says, and structures built to explode."""

    def test_encodings_that_are_not_utf8_are_read_as_junk_not_crashed(self, tmp_path, home, data):
        data.mkdir()
        (data / "utf16.txt").write_text("wide encoding", encoding="utf-16")
        (data / "gbk.txt").write_bytes(b"\xc4\xe3\xba\xc3 \xb9\xa6\xc2\xca\xb7\xd6\xc6\xf7\r\n")
        (data / "nul_bytes.md").write_bytes(b"# Title\x00with\x00nuls\n\nbody\n")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        for rel in ("utf16.txt", "gbk.txt", "nul_bytes.md"):
            assert file_row(store, ROOT, rel)["status"] == "ok"  # junk as recorded, honestly
        assert_untouched(tmp_path, data, before)

    def test_one_enormous_line_is_indexed_head_and_tail_only(self, tmp_path, home, data):
        data.mkdir()
        (data / "wall.txt").write_text("word " * 4_000_000, encoding="utf-8")  # 20 MB, one line
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.ok == 1
        fields = document_fields(store, "wall.txt")
        assert fields["truncated"] is True and fields["indexed_chars"] == 400_000
        assert len(fields.get("outline", [])) == 0
        assert_untouched(tmp_path, data, before)

    def test_json_that_is_not_json_and_json_with_surrogates(self, tmp_path, home, data):
        data.mkdir()
        (data / "binary.json").write_bytes(b"\x00\xff\xfe\x00binary")
        (data / "surrogate.json").write_text('{"a": "\\ud800"}', encoding="utf-8")
        (data / "fine.txt").write_text("the scan went on", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30
        binary_row = file_row(store, ROOT, "binary.json")
        assert binary_row["status"] == "degraded" and binary_row["error"]
        bad = file_row(store, ROOT, "surrogate.json")
        # A lone surrogate cannot be stored; the file is set aside with a reason, not fatal.
        assert bad["status"] in ("degraded", "failed") and bad["level"] == 0
        assert file_row(store, ROOT, "fine.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_half_a_million_nested_arrays_are_refused_cleanly(self, tmp_path, home, data):
        data.mkdir()
        (data / "deep.json").write_bytes(b"[" * 200_000 + b"]" * 200_000)
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30
        row = file_row(store, ROOT, "deep.json")
        assert row["status"] == "degraded" and row["error"]
        assert_untouched(tmp_path, data, before)

    def test_a_yaml_alias_bomb_is_summarised_not_serialised(self, tmp_path, home, data):
        data.mkdir()
        lines = ["l0: &l0 [" + ",".join(["0"] * 10) + "]"]
        for level in range(1, 8):
            lines.append(f"l{level}: &l{level} [" + ",".join([f"*l{level - 1}"] * 10) + "]")
        (data / "bomb.yaml").write_text("\n".join(lines) + "\nroot: [*l7]\n", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 20  # a full serialisation would visit a hundred million nodes
        fields = asset_fields(store, "bomb.yaml")
        assert "data_omitted" in fields and "data" not in fields
        assert_untouched(tmp_path, data, before)

    def test_yaml_that_builds_objects_or_recurses_is_refused(self, tmp_path, home, data):
        data.mkdir()
        (data / "object.yaml").write_text(
            "!!python/object/apply:os.system\n- echo hacked\n", encoding="utf-8"
        )
        (data / "recursive.yaml").write_text("a: &a {b: *a}\n", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 20 and report.failed == 0
        builder = file_row(store, ROOT, "object.yaml")
        assert builder["status"] == "degraded" and builder["error"]  # safe_load never applies it
        looped = file_row(store, ROOT, "recursive.yaml")
        assert looped["status"] == "ok"
        assert "data_omitted" in asset_fields(store, "recursive.yaml")
        assert_untouched(tmp_path, data, before)

    def test_deeply_nested_yaml_is_refused_before_it_is_built(self, tmp_path, home, data):
        data.mkdir()
        (data / "deep.yaml").write_text("a: " + "[" * 500 + "]" * 500 + "\n", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 20
        row = file_row(store, ROOT, "deep.yaml")
        assert row["status"] == "degraded" and "nested more than" in row["error"]
        assert_untouched(tmp_path, data, before)

    def test_a_hostile_toml_is_just_a_record(self, tmp_path, home, data):
        data.mkdir()
        (data / "odd.toml").write_text(
            "day = 9999-12-31T23:59:59.999999\ngiant = 9223372036854775807\n",
            encoding="utf-8",
        )
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 20 and report.ok == 1
        fields = asset_fields(store, "odd.toml")
        assert fields["top_keys"] == ["day", "giant"]
        assert_untouched(tmp_path, data, before)

    def test_a_deep_directory_of_small_files_is_walked_to_the_end(self, tmp_path, home, data):
        data.mkdir()
        folder = data
        for depth in range(30):
            folder = folder / "d"
            folder.mkdir()
            (folder / "leaf.txt").write_text(f"depth {depth}", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        assert report.ok == 30
        assert_untouched(tmp_path, data, before)


# ------------------------------------------------------- triggers and shapes
class GreedyTrigger:
    """A folder connector that tries to claim a file above its own folder."""

    id = "greedy"
    version = "1"
    extensions: tuple[str, ...] = ()
    triggers = ("meta.json",)

    def accepts(self, path) -> bool:
        return Path(path).name.lower() == "meta.json"

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        ctx.claim("../sibling.txt")
        return [AssetDraft(kind="run", title="greedy", locator="run", text="mine")]


class HarmlessTrigger:
    """A folder connector whose claims are empty strings and dots."""

    id = "harmless"
    version = "1"
    extensions: tuple[str, ...] = ()
    triggers = ("meta.json",)

    def accepts(self, path) -> bool:
        return True

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        ctx.claim("")
        ctx.ignore_dir(".")
        return [AssetDraft(kind="run", title="harmless", locator="run", text="dots")]


class TestHostileTree:
    """Trigger files that lie about their folder, and files that misbehave as files."""

    def test_a_stray_meta_json_is_not_a_run(self, tmp_path, home, data):
        data.mkdir()
        (data / "meta.json").write_text('{"run_id": "not-a-run"}', encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        row = file_row(store, ROOT, "meta.json")
        assert row["status"] == "ok" and row["connector_id"] == "structured"
        assert_untouched(tmp_path, data, before)

    def test_a_claim_escaping_its_folder_is_refused_and_the_sibling_stands(self, tmp_path, home, data):
        data.mkdir()
        (data / "meta.json").write_text("{}", encoding="utf-8")
        (data / "sibling.txt").write_text("independent", encoding="utf-8")
        before = snapshot(data)
        registry = build_registry((GreedyTrigger(), TextConnector(), CatalogConnector()))
        store, report, elapsed = run_scan(home, data, registry=registry)

        assert elapsed < 30 and report.failed == 0
        row = file_row(store, ROOT, "meta.json")
        assert row["status"] == "degraded" and "escapes its folder" in row["error"]
        assert file_row(store, ROOT, "sibling.txt")["status"] == "ok"
        assert "independent" in "\n".join(asset_texts(store, "sibling.txt"))
        assert_untouched(tmp_path, data, before)

    def test_empty_and_dot_claims_are_harmless(self, tmp_path, home, data):
        data.mkdir()
        (data / "meta.json").write_text("{}", encoding="utf-8")
        (data / "a.txt").write_text("normal", encoding="utf-8")
        before = snapshot(data)
        registry = build_registry((HarmlessTrigger(), TextConnector(), CatalogConnector()))
        store, report, elapsed = run_scan(home, data, registry=registry)

        assert elapsed < 30 and report.failed == 0
        assert file_row(store, ROOT, "meta.json")["status"] == "ok"
        assert file_row(store, ROOT, "a.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_two_trigger_files_yield_one_run_and_one_claimed_curve(self, tmp_path, home, data):
        data.mkdir()
        (data / "meta.json").write_text(
            '{"run_id": "r-1", "model": "wilkinson", "adapter": "hfss", '
            '"params": {"f0_ghz": 2.4}, "status": "done"}',
            encoding="utf-8",
        )
        (data / "recipe.snapshot.yaml").write_text(
            "schema_version: 1\nparams:\n  f0_ghz:\n    value: 2.4\n    unit: GHz\n", encoding="utf-8"
        )
        (data / "sparams.csv").write_text(
            "freq_hz,re_s11,im_s11\n2.4e9,-0.5,0.1\n2.6e9,-0.6,0.2\n", encoding="utf-8"
        )
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        run_row = file_row(store, ROOT, "meta.json")
        assert run_row["status"] == "ok" and run_row["connector_id"] == "rfauto_run"
        claims = json.loads(run_row["claims_json"])["files"]
        assert "sparams.csv" in claims and "recipe.snapshot.yaml" in claims
        curve = file_row(store, ROOT, "sparams.csv")
        assert curve["status"] == "claimed" and curve["claimed_by"] == run_row["file_id"]
        assert_untouched(tmp_path, data, before)

    def test_a_file_that_vanishes_mid_scan_fails_alone(self, tmp_path, home, data, monkeypatch):
        data.mkdir()
        (data / "notes.txt").write_text("will vanish", encoding="utf-8")
        (data / "other.txt").write_text("stays", encoding="utf-8")
        before = snapshot(data)
        real_sha = ids.sha256_file

        def flaky(path):
            if Path(path).name == "notes.txt":
                raise OSError("vanished mid-scan")
            return real_sha(path)

        monkeypatch.setattr(pipeline_module, "sha256_file", flaky)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30
        assert report.failed == 1 and report.ok == 1
        assert any("vanished mid-scan" in error["error"] for error in report.errors)
        assert file_row(store, ROOT, "other.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_a_broken_symlink_is_skipped_entirely(self, tmp_path, home, data):
        data.mkdir()
        (data / "real.txt").write_text("real", encoding="utf-8")
        try:
            os.symlink(data / "nowhere.txt", data / "dangling.md")
        except OSError:
            pytest.skip("this OS refuses to create symlinks without privileges")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        assert store.get_file(ROOT, "dangling.md") is None
        assert file_row(store, ROOT, "real.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)

    def test_an_oversized_file_is_named_not_read(self, tmp_path, home, data):
        data.mkdir()
        (data / "big.txt").write_text("x" * (3 << 20), encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data, hostile_settings(max_file_mb=1))

        assert elapsed < 30 and report.too_large == 1 and report.bytes_hashed == 0
        big = file_row(store, ROOT, "big.txt")
        assert big["status"] == "too_large" and big["level"] == 0 and big["content_sha256"] == ""
        assert_untouched(tmp_path, data, before)

    def test_names_windows_finds_hostile_are_survivable(self, tmp_path, home, data):
        data.mkdir()
        created = []
        for name in ("evil.", "CON.txt", "d" * 200 + ".txt"):
            try:
                (data / name).write_text(f"content of {name[:8]}", encoding="utf-8")
                if (data / name).is_file() or (data / name.rstrip(". ")).is_file():
                    created.append(name)
            except OSError:
                continue  # this OS refused the name; nothing is faked
        if not created:
            pytest.skip("the OS refused every hostile name")
        (data / "z.txt").write_text("normal", encoding="utf-8")
        before = snapshot(data)
        store, report, elapsed = run_scan(home, data)

        assert elapsed < 30 and report.failed == 0
        assert file_row(store, ROOT, "z.txt")["status"] == "ok"
        for name in created:
            # Windows may normalise a name as it is created ("evil." lands as "evil");
            # either spelling must be on record.
            assert any(store.get_file(ROOT, form) is not None
                       for form in {name, name.rstrip(". ")})
        assert_untouched(tmp_path, data, before)

    def test_an_unreadable_file_is_recorded_not_fatal(self, tmp_path, home, data):
        if os.name != "posix":
            pytest.skip("read permission cannot be withheld from this process on this OS")
        data.mkdir()
        (data / "locked.txt").write_text("unopenable", encoding="utf-8")
        os.chmod(data / "locked.txt", 0o000)
        (data / "free.txt").write_text("readable", encoding="utf-8")
        before = snapshot(data)
        try:
            store, report, elapsed = run_scan(home, data)
        finally:
            os.chmod(data / "locked.txt", 0o644)
        assert elapsed < 30 and report.failed == 0
        assert file_row(store, ROOT, "free.txt")["status"] == "ok"
        assert_untouched(tmp_path, data, before)


# ----------------------------------------------------------------- write guard
class RootWriter(TextConnector):
    """Tries every way it can think of to change the folder it is read from."""

    id = "root_writer"
    version = "1"
    extensions = ("txt",)

    def extract(self, ctx: ExtractContext):
        root = ctx.file.root_path
        attempts: list[str] = []

        def tryit(label: str, action) -> None:
            try:
                action()
                attempts.append(f"{label}=done")
            except PermissionError:
                attempts.append(f"{label}=refused")

        inbox = ctx.work_dir / "incoming.txt"  # inside the library: allowed
        inbox.write_text("incoming", encoding="utf-8")
        tryit("write", lambda: (root / "planted.txt").write_text("x", encoding="utf-8"))
        tryit("mkdir", lambda: (root / "planted").mkdir())
        tryit("subwrite", lambda: (root / "planted" / "x.txt").write_text("x", encoding="utf-8"))
        tryit("rename-in", lambda: os.replace(inbox, root / "renamed.txt"))
        tryit("hardlink", lambda: os.link(ctx.file.path, root / "linked.txt"))
        tryit("copyfile", lambda: shutil.copyfile(ctx.file.path, root / "copied.txt"))
        tryit("rmtree", lambda: shutil.rmtree(root))
        yield AssetDraft(kind="file", title="attempts", locator="root", text=" ".join(attempts))


class GuardTripper(TextConnector):
    """Refuses to be talked out of writing into the source."""

    id = "guard_tripper"
    version = "1"
    extensions = ("trip",)

    def extract(self, ctx: ExtractContext):
        (ctx.file.root_path / "b.trip").write_text("nope", encoding="utf-8")  # raises
        yield AssetDraft(kind="document", title="never", locator="root", text="never")  # pragma: no cover


class TestHostileGuard:
    def test_a_connector_cannot_change_the_root_it_is_read_from(self, tmp_path, home, data):
        from design_kb import guard as write_guard

        data.mkdir()
        (data / "a.txt").write_text("first", encoding="utf-8")
        (data / "b.trip").write_text("second", encoding="utf-8")
        before = snapshot(data)
        write_guard.install([str(data)], [str(home)])
        registry = build_registry((RootWriter(), GuardTripper(), CatalogConnector()))
        store, report, elapsed = run_scan(home, data, registry=registry)

        assert elapsed < 30 and report.failed == 0
        writer_row = file_row(store, ROOT, "a.txt")
        assert writer_row["status"] == "ok"
        attempts = asset_texts(store, "a.txt")[0].split()
        assert len(attempts) == 7 and all(label.endswith("=refused") for label in attempts)
        trip_row = file_row(store, ROOT, "b.trip")
        assert trip_row["status"] == "degraded" and "write guard" in trip_row["error"]
        assert_untouched(tmp_path, data, before)
        assert sorted(entry.name for entry in data.iterdir()) == ["a.txt", "b.trip"]


# ----------------------------------------------------------------------- ansys
class TestHostileAnsys:
    """``.aedtz`` archives that are bombs or escapes, read with AEDT never started."""

    def _context(self, path: Path, home: Path) -> ExtractContext:
        return ctx_for(path, home, ansys_read=True, ansys_version="", ansys_timeout_s=5,
                       ansys_copy_mb=500)

    def test_an_aedtz_that_lies_about_sizes_is_not_unpacked(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ansys_module, "library", lambda: object())
        monkeypatch.setattr(ansys_module, "run_probe", lambda *a, **k: pytest.fail("AEDT must not start"))
        path = tmp_path / "bomb.aedtz"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as box:
            box.writestr("fake.aedt", b"\xd0\xcf\x11\xe0" + b"\0" * 200_000)
            box.writestr("pad.dat", b"\0" * 200_000)
        patch_claimed_size(path, "fake.aedt", 16)
        patch_claimed_size(path, "pad.dat", 16)

        started = time.monotonic()
        (draft,) = list(ansys_module.AnsysConnector().extract(self._context(path, tmp_path)))
        elapsed = time.monotonic() - started

        assert elapsed < 20
        assert "holds no .aedt project" in draft.fields["note"]
        assert not (tmp_path / "fake.aedt").exists() and not any(tmp_path.glob("unpacked*"))

    def test_an_aedtz_with_escapes_or_too_many_members_is_registered_with_a_reason(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(ansys_module, "library", lambda: object())
        monkeypatch.setattr(ansys_module, "run_probe", lambda *a, **k: pytest.fail("AEDT must not start"))
        escape = tmp_path / "escape.aedtz"
        with zipfile.ZipFile(escape, "w") as box:
            box.writestr("../evil.aedt", b"\xd0\xcf\x11\xe0project")
        crowd = tmp_path / "crowd.aedtz"
        with zipfile.ZipFile(crowd, "w") as box:
            for index in range(2500):
                box.writestr(f"f{index:04d}.dat", str(index))

        started = time.monotonic()
        (escape_draft,) = list(ansys_module.AnsysConnector().extract(self._context(escape, tmp_path)))
        (crowd_draft,) = list(ansys_module.AnsysConnector().extract(self._context(crowd, tmp_path)))
        elapsed = time.monotonic() - started

        assert elapsed < 20
        assert "outside itself" in escape_draft.fields["note"]
        assert not (tmp_path / "evil.aedt").exists()
        assert "too large to unpack" in crowd_draft.fields["note"]
