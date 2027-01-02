"""HTML and EPUB: a page, and a book of such pages.

Both are read for their structure, not for their tags: title, headings,
running text, tables, figures with the caption next to them. Boilerplate is
left out: scripts, styles, navigation, the page header and footer. What is
left is cut into sections at the headings, each with its heading path.

Neither format has pages. A section is located by its heading: by the
heading's anchor when it has one, otherwise by its place in order.

An EPUB is a zip of XHTML chapters with a declared reading order. Each
chapter is read like an HTML page, and the book's own metadata and chapter
list are recorded with it. Its pictures are copied under the library.
"""

from __future__ import annotations

import posixpath
import re
import threading
import warnings
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import import_module
from typing import Any
from urllib.parse import unquote
from xml.etree import ElementTree

from ..contracts import AssetDraft, ExtractContext, Level
from .docbuilder import DocumentBuilder, clean_space, clip
from .pdf import _CAPTION

MAX_RESOURCE_MB = 64
MAX_PICTURE_MB = 8
MIN_PICTURE_PX = 24

_SKIP = {"script", "style", "noscript", "template", "nav", "header", "footer", "iframe", "canvas",
         "button", "select", "option"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_TEXT = {"p", "li", "pre", "blockquote", "dd", "dt", "summary", "label", "center", "address"}
_PICTURES = {"figure", "img", "svg"}
_STRUCTURAL = _HEADINGS | _TEXT | _PICTURES | {"table", "div", "section", "article", "main", "aside", "ul",
                                                "ol", "dl", "details"}
_TAG = re.compile(r"<[^>]+>")
_ENTITY = re.compile(r"<!ENTITY", re.IGNORECASE)
_XHTML = ("application/xhtml+xml", "text/html")


_CLOSERS = re.compile(r"\s+([,.;:!?%)\]}，。；：！？）」’])")
_OPENERS = re.compile(r"([(\[{“‘（「])\s+")
_MARKUP_LOCK = threading.Lock()


def prose(text: str) -> str:
    """Text pulled out of markup, with the spaces the pulling put next to punctuation taken back out."""
    return _OPENERS.sub(r"\1", _CLOSERS.sub(r"\1", clean_space(text)))


def library():
    try:
        return import_module("bs4")
    except ImportError:
        return None


def parse(data: bytes, bs4) -> Any:
    """One page as a tree. XHTML (an EPUB chapter) is read as XML when that is possible."""
    from ..textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(data)
    if text.lstrip().startswith("<?xml") and _has("lxml") and not _ENTITY.search(text):
        try:
            with _MARKUP_LOCK:
                return bs4.BeautifulSoup(text, "xml")
        except Exception:
            pass  # not well-formed after all: read it as HTML
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # an XML declaration read by the HTML parser only warns
        if _has("lxml"):
            with _MARKUP_LOCK:
                return bs4.BeautifulSoup(text, "lxml")
        return bs4.BeautifulSoup(text, "html.parser")


def _has(name: str) -> bool:
    try:
        import_module(name)
        return True
    except ImportError:
        return False


def xml(data: bytes) -> ElementTree.Element | None:
    """A small XML file (a container, a package document). None when it declares entities."""
    from ..textutil import decode_text_bytes

    decoded = decode_text_bytes(data, errors="replace")
    if _ENTITY.search(decoded):
        return None
    try:
        return ElementTree.fromstring(data.removeprefix(b"\xef\xbb\xbf"))
    except ElementTree.ParseError:
        return None


@dataclass
class _Reading:
    """Where the reading of one page stands."""
    builder: DocumentBuilder
    prefix: str
    where: dict[str, Any]
    stack: list[tuple[int, str]] = field(default_factory=list)
    block: list[str] = field(default_factory=list)
    anchor: str | None = None
    sections: int = 0
    tables: int = 0
    figures: int = 0

    def flush(self) -> None:
        if self.block:
            self.sections += 1
            self.builder.add_section(f"{self.prefix}s{self.sections}", [title for _level, title in self.stack],
                                     "\n".join(self.block), anchor=self.anchor, extra=dict(self.where))
            self.block.clear()
        self.anchor = None

    def heading(self, tag: Any) -> None:
        title = prose(tag.get_text(" ", strip=True))
        if not title:
            return
        self.flush()
        level = int(tag.name[1])
        while self.stack and self.stack[-1][0] >= level:
            self.stack.pop()
        self.stack.append((level, clip(title, 300)))
        self.anchor = tag.get("id") or tag.get("name") or None

    def text(self, tag: Any) -> None:
        if tag.name == "pre":
            text = tag.get_text().strip("\n")  # code keeps its own line breaks
        else:
            text = prose(tag.get_text(" ", strip=True))
        if text:
            self.block.append(text)

    def table(self, tag: Any) -> None:
        self.flush()
        rows = []
        for row in tag.find_all("tr"):
            cells = row.find_all(["td", "th"], recursive=False)
            if cells:
                rows.append([prose(cell.get_text(" ", strip=True)) for cell in cells])
        if not rows or not any(any(cell for cell in row) for row in rows):
            return
        self.tables += 1
        own = tag.find("caption")
        caption = prose(own.get_text(" ", strip=True)) if own else tag.get("aria-label") or tag.get("summary")
        if not caption:
            caption = _caption_before(tag)
        self.builder.add_table(f"{self.prefix}t{self.tables}", rows, caption=caption or None,
                               anchor=tag.get("id") or None, fields=dict(self.where),
                               heading_path=[title for _level, title in self.stack])

    def figure(self, tag: Any, load: Callable[[str], bytes | None] | None, ctx: ExtractContext) -> None:
        self.flush()
        picture = tag if tag.name in ("img", "svg") else tag.find(["img", "svg"])
        if picture is None:
            return
        if _is_icon(picture):
            return
        self.figures += 1
        own = tag.find("figcaption") if tag.name == "figure" else None
        caption = prose(own.get_text(" ", strip=True)) if own else ""
        if not caption and tag.name == "figure":
            caption = _caption_after(tag)
        alt = picture.get("alt") or picture.get("title") or None
        if picture.name == "svg":
            named = picture.find("title")
            alt = prose(named.get_text(" ", strip=True)) if named else alt
            caption = caption or (prose(picture.find("desc").get_text(" ", strip=True))
                                  if picture.find("desc") else "")
        fields: dict[str, Any] = {}
        src = picture.get("src") or picture.get("data-src") or picture.get("xlink:href")
        if src:
            fields["src"] = str(src)[:500]
        for name in ("width", "height"):
            value = picture.get(name)
            if value and str(value).isdigit() and int(value) > 0:
                fields[name] = int(value)
        kept = _keep_picture(ctx, f"{self.prefix}f{self.figures}", src, load)
        if kept:
            fields["image"] = kept
        self.builder.add_figure(f"{self.prefix}f{self.figures}", caption=caption or None, alt=alt or None,
                                anchor=tag.get("id") or None, fields={**self.where, **fields},
                                heading_path=[title for _level, title in self.stack])


def read_markup(data: bytes, builder: DocumentBuilder, *, prefix: str = "", bs4: Any = None,
                load: Callable[[str], bytes | None] | None = None, ctx: ExtractContext,
                **where: Any) -> dict[str, Any]:
    """Read one HTML page into the builder. Returns what the page says about itself."""
    soup = parse(data, bs4 or library())
    reading = _Reading(builder, prefix, dict(where))
    root = soup.body or soup
    _walk(root, reading, load, ctx)
    reading.flush()
    meta: dict[str, Any] = {}
    titled = soup.find("title")
    if titled and titled.get_text(strip=True):
        meta["title"] = clip(titled.get_text(" ", strip=True), 300)
    for tag in soup.find_all("meta"):
        name = (tag.get("name") or tag.get("property") or "").lower()
        content = tag.get("content") or ""
        if name in ("author", "description", "keywords", "dcterms.created", "article:published_time",
                    "og:site_name") and prose(content):
            meta[{"dcterms.created": "created", "article:published_time": "created",
                  "og:site_name": "site"}.get(name, name)] = clip(content, 500)
    lang = soup.html.get("lang") if soup.html else None
    if lang:
        meta["language"] = str(lang)[:20]
    return meta


def _walk(node: Any, reading: _Reading, load: Callable[[str], bytes | None] | None, ctx: ExtractContext) -> None:
    for child in node.children:
        name = (getattr(child, "name", None) or "").lower()
        if not name:
            continue  # text or comment directly in a container: only block elements are read
        if name in _SKIP:
            continue
        if name in _HEADINGS:
            reading.heading(child)
        elif name == "table":
            reading.table(child)
        elif name in _PICTURES:
            reading.figure(child, load, ctx)
        elif name in _TEXT or not child.find(lambda tag: (tag.name or "").lower() in _STRUCTURAL):
            reading.text(child)
        else:
            _walk(child, reading, load, ctx)


def _caption_before(tag: Any) -> str | None:
    """A caption-like line right above a table ("Table 2. ...")."""
    previous = tag.find_previous(["p", "caption", "div"])
    if previous is not None and previous.find(_PICTURES) is None:
        text = prose(previous.get_text(" ", strip=True))
        if 0 < len(text) <= 300 and _CAPTION.match(text):
            return text
    return None


def _caption_after(tag: Any) -> str:
    """A caption-like line right below a figure ("Figure 3. ...")."""
    following = tag.find_next_sibling(["p", "figcaption", "div", "span"])
    if following is not None and not following.find(["table", "figure", "img"]):
        text = prose(following.get_text(" ", strip=True))
        if 0 < len(text) <= 300 and _CAPTION.match(text):
            return text
    return ""


def _is_icon(picture: Any) -> bool:
    small = any(str(picture.get(name)).isdigit() and 0 < int(picture.get(name)) < MIN_PICTURE_PX
                for name in ("width", "height"))
    if str(picture.get("aria-hidden") or "").strip().lower() == "true":
        return True
    clue = " ".join(str(picture.get(name) or "") for name in ("class", "src", "role"))
    return small or bool(re.search(r"\b(icon|logo|avatar|sprite|emoji|badge)\b", clue, re.IGNORECASE))


def _keep_picture(ctx: ExtractContext, locator: str, src: Any,
                  load: Callable[[str], bytes | None] | None) -> str | None:
    """Copy a picture into the library when its bytes can be had here (EPUB)."""
    if not src or load is None:
        return None
    try:
        data = load(str(src))
    except Exception:
        return None
    if not data or len(data) > MAX_PICTURE_MB << 20:
        return None
    suffix = posixpath.splitext(str(src).split("?")[0])[1].lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"):
        return None
    return ctx.save_derived(f"figures/{locator}{suffix}", data)


class HtmlConnector:
    id = "html"
    version = "3"
    extensions = ("html", "htm")
    optional = ("bs4", "lxml")  # the docs extra; lxml changes how a page is parsed

    def accepts(self, path) -> bool:
        return library() is not None

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        if ctx.file.size > MAX_RESOURCE_MB << 20:
            raise ValueError(f"HTML file is larger than {MAX_RESOURCE_MB} MB: not parsed")
        builder = DocumentBuilder(ctx.file, fmt="html")
        builder.info = read_markup(ctx.read_bytes(), builder, ctx=ctx)
        return list(builder.drafts(ctx, level=Level.DOCUMENT, method="deterministic", tags=["page"]))


class EpubConnector:
    id = "epub"
    version = "3"
    extensions = ("epub",)
    optional = ("bs4", "lxml")

    def accepts(self, path) -> bool:
        return library() is not None

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        if ctx.file.size > MAX_RESOURCE_MB << 20:
            raise ValueError(f"EPUB file is larger than {MAX_RESOURCE_MB} MB: not parsed")
        builder = DocumentBuilder(ctx.file, fmt="epub")
        try:
            with zipfile.ZipFile(ctx.file.path) as book:
                self._read(book, builder, ctx)
        except (OSError, zipfile.BadZipFile, KeyError, RuntimeError) as exc:
            raise ValueError(f"EPUB could not be opened: {type(exc).__name__}: {str(exc)[:160]}") from exc
        return list(builder.drafts(ctx, level=Level.DOCUMENT, method="deterministic", tags=["book"]))

    def _read(self, book: zipfile.ZipFile, builder: DocumentBuilder, ctx: ExtractContext) -> None:
        try:
            container = xml(book.read("META-INF/container.xml"))
        except KeyError:
            container = None
        package = None
        if container is not None:
            for element in container.iter():
                if element.tag.endswith("rootfile"):
                    package = element.get("full-path")
                    break
        if not package:
            builder.note("no package document found: the reading order is unknown")
            return
        document = xml(book.read(package))
        if document is None:
            builder.note("the package document could not be read")
            return
        folder = posixpath.dirname(package)
        namelist_set = set(book.namelist())

        def read(relative: str) -> bytes | None:
            decoded = unquote(relative).split("#", 1)[0]
            if decoded.startswith("/"):
                name = posixpath.normpath(decoded.lstrip("/"))
            else:
                name = posixpath.normpath(posixpath.join(folder, decoded))
            if name.startswith("..") or name not in namelist_set:
                return None
            if book.getinfo(name).file_size > MAX_RESOURCE_MB << 20:
                return None
            return book.read(name)

        items: dict[str, tuple[str, str]] = {}
        for element in document.iter():
            tag = element.tag.rsplit("}", 1)[-1]
            if tag == "metadata":
                builder.info.update(_metadata(element))
            elif tag == "item" and element.get("id"):
                raw_href = element.get("href") or ""
                items[element.get("id")] = (unquote(raw_href), element.get("media-type") or "")
        order = [(element.get("idref") or "") for element in document.iter() if element.tag.endswith("itemref")]
        builder.info["n_chapters"] = len(order)
        for number, idref in enumerate(order, start=1):
            href, media = items.get(idref, ("", ""))
            if media not in _XHTML or not href:
                continue
            clean_href = href.split("#", 1)[0]
            data = read(clean_href)
            if data is None:
                builder.note(f"chapter {number} is missing")
                continue
            chapter_folder = posixpath.dirname(clean_href.lstrip("/"))
            meta = read_markup(data, builder, prefix=f"c{number}", ctx=ctx, chapter=number, chapter_file=href,
                               load=lambda reference, base=chapter_folder: read(
                                   _relative(reference, base)))
            if meta.get("title") and not builder.info.get("title"):
                builder.info["title"] = meta["title"]


def _relative(reference: str, base: str) -> str:
    reference = reference.split("#")[0]
    return reference if not base or ":" in reference or reference.startswith("/") else posixpath.join(base, reference)


def _metadata(element: ElementTree.Element) -> dict[str, Any]:
    """Title, authors and the rest, as the package document states them."""
    out: dict[str, Any] = {}
    kept = {"title", "creator", "contributor", "language", "publisher", "date", "subject", "description",
            "identifier", "rights", "source"}
    for item in element:
        name = item.tag.rsplit("}", 1)[-1]
        if name not in kept:
            continue
        value = prose(_TAG.sub(" ", item.text or "")) if name == "description" else prose(item.text or "")
        if not value:
            continue
        if name == "creator":
            out.setdefault("authors", []).append(clip(value, 200))
        elif name == "subject":
            out.setdefault("subjects", []).append(clip(value, 200))
        elif name == "date":
            out["published"] = value[:40]
        elif name == "description":
            out["description"] = clip(value, 1000)
        else:
            out[name] = clip(value, 300)
    return out
