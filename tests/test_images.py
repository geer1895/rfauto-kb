from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.config import IngestSettings, LibraryConfig
from design_kb.connectors import default_registry, images
from design_kb.contracts import ExtractContext, FileRecord, Level

pytest.importorskip("PIL")

SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
     xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
     width="100mm" height="50mm" viewBox="0 0 100 50" version="1.1">
  <title>Two-port divider layout</title>
  <desc>Top copper layer of the divider.</desc>
  <g id="layer1" inkscape:label="Top copper">
    <path id="arm" d="M0 0 L10 10"/>
    <text x="2" y="4">PORT 1</text>
    <text x="80" y="4">PORT 2</text>
    <text x="40" y="30">50 <tspan>ohm</tspan></text>
  </g>
  <image xlink:href="data:image/png;base64,iVBORw0KGgo="/>
  <use xlink:href="frame.svg#mark"/>
  <script>alert("x")</script>
</svg>
"""


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path, **settings) -> list:
    return list(connector.extract(context(path, home, **settings)))


def photo(path: Path, size: tuple[int, int] = (320, 240)) -> Path:
    from PIL import Image

    exif = Image.Exif()
    exif[271], exif[272], exif[306], exif[315] = "TestCam", "Model X", "2026:11:25 10:00:00", " Somebody "
    exif[34853] = {1: "N", 2: (48.0, 1.0), 3: "E", 4: (2.0, 1.0)}  # where it was taken
    exif[0x8769] = {33437: (28, 10), 34855: 200}
    Image.new("RGB", size, (20, 90, 160)).save(path, format="JPEG", exif=exif)
    return path


def written(path: Path, lines: list[str]) -> Path:
    from PIL import Image

    from pdfkit import text_image

    data, width, height = text_image(lines)
    Image.frombytes("RGB", (width, height), data).save(path, format="PNG")
    return path


def test_a_photo_keeps_what_it_shows_and_the_shot_but_not_where_or_who(tmp_path: Path) -> None:
    source = photo(tmp_path / "board.jpg")
    (image,) = read(images.ImageConnector(), source, tmp_path, ocr=False)

    assert image.kind == "image" and image.title == "board.jpg (320 x 240)"
    assert (image.fields["width"], image.fields["height"], image.fields["format"]) == (320, 240, "JPEG")
    assert image.fields["camera_make"] == "TestCam" and image.fields["camera_model"] == "Model X"
    assert image.fields["date_time"] == "2026:11:25 10:00:00"
    assert image.fields["f_number"] == pytest.approx(2.8) and image.fields["iso"] == 200
    assert image.fields["tags_dropped"] == ["GPS", "artist"]
    assert "Somebody" not in image.text and "48" not in image.text
    assert image.level == Level.PARSED and image.fields["ocr"] == {"status": "off"}


def test_the_text_in_a_picture_is_read_and_marked_as_read(tmp_path: Path) -> None:
    if not images.ocr.available():
        pytest.skip("the ocr extra is not installed")
    source = written(tmp_path / "label.png", ["Wilkinson divider 2.4 GHz", "Rogers RO4350B"])
    (image,) = read(images.ImageConnector(), source, tmp_path)
    assert "Wilkinson divider 2.4 GHz" in image.text and image.fields["ocr"]["status"] == "read"
    assert image.level == Level.DOCUMENT and image.method == "ocr" and "ocr" in image.tags
    assert image.fields["ocr"]["lines"] == 2 and image.fields["ocr"]["unsure_lines"] == 0


def test_without_the_engine_a_picture_says_its_text_was_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                ) -> None:
    monkeypatch.setattr(images.ocr, "available", lambda: False)
    monkeypatch.setattr(images.ocr, "unavailable_reason", lambda: "no engine")
    (image,) = read(images.ImageConnector(), written(tmp_path / "label.png", ["some text"]), tmp_path)
    assert image.level == Level.PARSED and image.fields["ocr"]["status"] == "unavailable"
    assert "some text" not in image.text


def test_an_icon_is_not_sent_to_text_recognition(tmp_path: Path) -> None:
    (image,) = read(images.ImageConnector(), photo(tmp_path / "dot.png", (16, 16)), tmp_path)
    assert image.fields["ocr"] == {"status": "skipped", "reason": "smaller than 64 x 64 pixels"}


def test_an_animated_picture_counts_its_frames(tmp_path: Path) -> None:
    from PIL import Image

    source = tmp_path / "blink.gif"
    frames = [Image.new("RGB", (80, 60), (index * 60, 0, 0)) for index in range(3)]
    frames[0].save(source, save_all=True, append_images=frames[1:], duration=100)
    (image,) = read(images.ImageConnector(), source, tmp_path, ocr=False)
    assert image.fields["frames"] == 3 and image.fields["format"] == "GIF"


def test_a_file_that_is_not_a_picture_is_reported_not_swallowed(tmp_path: Path) -> None:
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
    with pytest.raises(ValueError, match="image could not be read"):
        read(images.ImageConnector(), broken, tmp_path)


def test_an_svg_is_read_for_its_size_its_labels_its_layers_and_its_make_up(tmp_path: Path) -> None:
    source = tmp_path / "layout.svg"
    source.write_text(SVG, encoding="utf-8")
    (drawing,) = read(images.SvgConnector(), source, tmp_path)

    assert drawing.kind == "vector" and drawing.title == "layout.svg (100 x 50 mm)"
    assert drawing.fields["width"] == [100.0, "mm"] and drawing.fields["height"] == [50.0, "mm"]
    assert drawing.fields["view_box"] == "0 0 100 50" and drawing.fields["svg_version"] == "1.1"
    assert drawing.fields["title"] == "Two-port divider layout"
    assert drawing.fields["description"] == "Top copper layer of the divider."
    assert drawing.fields["layers"] == ["Top copper"] and drawing.fields["ids"] == ["layer1", "arm"]
    assert drawing.fields["texts"] == ["PORT 1", "PORT 2", "50", "ohm"]
    assert drawing.fields["elements"]["path"] == 1 and drawing.fields["elements"]["text"] == 3
    assert drawing.fields["elements"]["script"] == 1 and "has-script" in drawing.tags
    assert drawing.fields["references"] == ["frame.svg#mark"] and drawing.fields["embedded_data_chars"] > 0
    assert "PORT 1" in drawing.text and "ohm" in drawing.text and "Top copper" in drawing.text
    assert drawing.level == Level.PARSED and "script" not in "".join(drawing.fields["texts"]).lower()


def test_an_svg_that_declares_entities_is_registered_and_not_parsed(tmp_path: Path) -> None:
    source = tmp_path / "bomb.svg"
    source.write_text('<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaa">]>'
                      '<svg xmlns="http://www.w3.org/2000/svg"><text>&a;</text></svg>', encoding="utf-8")
    (drawing,) = read(images.SvgConnector(), source, tmp_path)
    assert drawing.level == Level.CATALOG and "declares XML entities" in drawing.fields["note"]


def test_an_svg_that_is_broken_is_reported_not_swallowed(tmp_path: Path) -> None:
    broken = tmp_path / "broken.svg"
    broken.write_text("<svg><text>never closed</svg>", encoding="utf-8")
    with pytest.raises(ValueError, match="SVG could not be parsed"):
        read(images.SvgConnector(), broken, tmp_path)


def test_without_pillow_pictures_wait_at_the_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = images.library
    registry = default_registry()
    source = photo(tmp_path / "board.jpg")
    monkeypatch.setattr(images, "library", lambda name: None)
    assert registry.resolve("jpg", source) is None
    monkeypatch.setattr(images, "library", real)
    assert registry.resolve("jpg", source).__class__ is images.ImageConnector
    assert registry.resolve("svg", tmp_path / "x.svg").__class__ is images.SvgConnector


def test_the_new_settings_survive_a_round_trip(tmp_path: Path) -> None:
    config = LibraryConfig(home=tmp_path)
    config.ingest.ocr = False
    config.ingest.ocr_max_pages = 40
    config.ingest.office_converter = r"C:\Program Files\LibreOffice\program\soffice.exe"
    config.save()
    loaded = LibraryConfig.load(tmp_path)
    assert (loaded.ingest.ocr, loaded.ingest.ocr_max_pages) == (False, 40)
    assert loaded.ingest.office_converter.endswith("soffice.exe")
    assert IngestSettings().ocr is True and IngestSettings().office_converter == ""
