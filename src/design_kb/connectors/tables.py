"""Tables and arrays: CSV and TSV, NPY and NPZ, Parquet, HDF5 and MAT files.

A table is read for what it holds: its columns, how many rows, and what sits in
each column. Which kind of value a column holds, and its smallest, largest and
mean value, are written nowhere in the file. They are worked out from the cells
that were read, so they are kept under ``derived`` next to the way they were
found. They sum up what the file records; nothing is computed from them.

Arrays are read for their names, shapes and types. NPY and NPZ need numpy;
Parquet, HDF5 and MAT need libraries the core does not install. When one is
missing the file is still registered, and the asset says which extra would read
it. Nothing is ever unpickled: an array of Python objects is reported from its
header and left alone. The values themselves are read only for the small
summaries under ``derived`` — count, smallest, largest, mean, NaN count — and
only for arrays of a real integer or float type that stay within a strict
value budget; anything larger is skipped and the asset says so.
"""

from __future__ import annotations

import ast
import codecs
import csv
import io
import math
import re
import threading
import zipfile
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from importlib import import_module
from itertools import chain, islice
from math import prod
from pathlib import Path
from typing import Any, NamedTuple

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_draft, catalog_fields

MAX_TABLE_MB = 64
MAX_ROWS = 2_000_000
MAX_COLUMNS_KEPT = 400
PREVIEW_ROWS = 20
PREVIEW_COLUMNS = 40
MAX_CELL_CHARS = 200
LOOKAHEAD = 100  # rows that decide the delimiter and whether the first row is a header
MAX_ARRAYS = 500  # arrays listed; a larger archive or tree is cut here
MAX_ATTRIBUTES = 100
MAX_HEADER_BYTES = 4 << 20  # an .npy header is a plain literal, but it is still not read without bound
MAX_ARRAY_FILE_MB = 256  # above this an array file is registered, not opened
MAX_SUM_VALUES = 2_000_000  # values summarized per array; a larger one is skipped with a note
MAX_SUM_TOTAL = 8_000_000  # values summarized per file; the budget runs out and the rest is skipped
_FREQ_HINTS = ("freq", "f_ghz", "f_hz")  # a name containing one of these reads as a frequency axis

_DELIMITERS = (",", "\t", ";", "|")
_BOMS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))
_CSV_LIMIT_LOCK = threading.Lock()
_INT = re.compile(r"[+-]?[0-9]{1,19}")  # an integer is kept exact; a longer row of digits reads as a float
_FLOAT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?", re.IGNORECASE)
_SPECIAL = re.compile(r"[+-]?(?:nan|inf(?:inity)?)", re.IGNORECASE)  # as numpy and pandas write them
_DATETIME = re.compile(
    r"[0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}(?:[ t][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
    r"(?:z|[+-][0-9]{2}:?[0-9]{2})?)?|[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?",
    re.IGNORECASE,
)
_HDF5 = b"\x89HDF\r\n\x1a\n"


def library(name: str):
    """An optional library, or None when it is not installed."""
    try:
        return import_module(name)
    except ImportError:
        return None


def _count(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


# ---------------------------------------------------------------- delimiter-separated tables


class TableConnector:
    id = "table"
    version = "2"
    extensions = ("csv", "tsv")
    # The ingest settings that bound what it reads. The pipeline records their values with the file,
    # so raising or lowering a limit has the tables read again by an ordinary scan.
    settings = ("table_max_mb", "table_max_rows")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        limit = int(ctx.settings.get("table_max_mb", MAX_TABLE_MB)) << 20
        cut = rec.size > limit
        data = ctx.read_bytes(limit if cut else None)
        if not data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) and b"\0" in data[:8192]:
            raise ValueError("CSV file could not be read: it holds NUL bytes, so it is not text")
        text, decoded = _decode(data, cut)
        if cut and "\n" in text:  # the read stopped in the middle of a line
            text = text[: text.rfind("\n")]
        try:
            with _CSV_LIMIT_LOCK:
                old = csv.field_size_limit()
                if len(text) + 1 > old:
                    csv.field_size_limit(len(text) + 1)  # a long cell is still a cell
                try:
                    table = _read(text, rec.ext, int(ctx.settings.get("table_max_rows", MAX_ROWS)))
                finally:
                    csv.field_size_limit(old)
        except csv.Error as exc:
            raise ValueError(f"CSV file could not be read: {exc}") from exc
        if not table:
            return  # nothing in it: the pipeline records the file as empty
        if "\ufffd" not in text:
            decoded["extra"].pop("replacement_chars", None)  # the lost character went with the cut line

        names, columns = table["names"], table["columns"]
        derived: dict[str, Any] = {
            "method": "rows and columns counted from the cells that were read; column kinds inferred "
                      "from the cell text; min, max and mean taken over the finite numeric cells read",
            "delimiter": table["delimiter"],
            "delimiter_found": table["found"],
            "encoding": decoded["encoding"],
            **decoded["extra"],
            "header": table["header"],
            "columns": _summaries(names, columns),
        }
        if table["ragged"]:
            derived["ragged_rows"] = table["ragged"]
        fields: dict[str, Any] = {
            **catalog_fields(rec),
            "n_rows": table["n_rows"],
            "n_columns": len(columns),
            "columns": names[:MAX_COLUMNS_KEPT],
            "preview": table["preview"],
            "derived": derived,
        }
        if len(names) > MAX_COLUMNS_KEPT:
            fields["columns_omitted"] = len(names) - MAX_COLUMNS_KEPT
        notes = []
        if cut:
            notes.append(f"only the first {limit >> 20} MB of a {rec.size / 1e6:.1f} MB file were read")
        if table["more"]:
            notes.append(f"only the first {_count(table['n_rows'], 'row')} were read")
        if notes:
            fields["truncated"] = "; ".join(notes)
        yield AssetDraft(
            kind="table",
            title=f"{rec.name} ({_count(table['n_rows'], 'row')} x {_count(len(columns), 'column')})",
            locator="root",
            text="\n".join([rec.name, *(names[:MAX_COLUMNS_KEPT] if table["header"] else []),
                            *(" | ".join(row) for row in table["preview"])]),
            fields=fields,
            tags=["table", rec.ext],
            level=Level.PARSED,
            evidence={"rows_read": table["n_rows"], "columns": len(columns),
                      "delimiter": table["delimiter"], "encoding": decoded["encoding"]},
        )


def _decode(data: bytes, cut: bool) -> tuple[str, dict[str, Any]]:
    """UTF-8 when the bytes allow it; otherwise latin-1, which takes any byte but is only a guess."""
    info: dict[str, Any] = {"encoding": "utf-8", "extra": {}}
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            data, info["encoding"] = data[len(bom):], encoding
            break
    codec = "utf-8" if info["encoding"] == "utf-8-sig" else info["encoding"]
    if cut and codec in ("utf-16-le", "utf-16-be") and len(data) % 2:
        data = data[:-1]  # the read may have stopped inside a two-byte character
    try:
        return data.decode(codec), info
    except UnicodeDecodeError as exc:
        if exc.reason == "unexpected end of data":
            # The file, or the read, stops inside one character: that one is replaced, the rest decodes.
            info["extra"]["replacement_chars"] = 1
            return data[: exc.start].decode(codec, "replace") + "\ufffd", info
        info["encoding"] = "latin-1"
        info["extra"]["encoding_is_guess"] = True
        return data.decode("latin-1"), info


def _delimiter(lines: list[str], fixed: str | None) -> tuple[str | None, bool]:
    """The separator that most of the first lines share, and whether one was found at all.

    A mark qualifies when most lines hold it. Among those, the one the most lines
    agree on wins; a ragged table still shares its separator, it only disagrees
    on how many columns it has.
    """
    if fixed:
        return fixed, True
    scores = []
    for order, mark in enumerate(_DELIMITERS):
        widths = Counter(len(next(csv.reader([line], delimiter=mark))) for line in lines)
        present = sum(widths.values()) - widths[1]  # lines that hold the mark at all
        common, agree = widths.most_common(1)[0] if widths else (0, 0)
        if common > 1 and present * 5 >= len(lines) * 3:
            scores.append(((agree, common, -order), mark))
    if not scores:
        return None, False  # no separator: every line is one whole cell
    return max(scores)[1], True


def _is_header(first: list[str], below: list[list[str]]) -> bool:
    """Whether the first row names the columns: it holds text where the rows after it hold none."""
    if not below:
        return len(first) > 1 and any(_parse(cell)[0] == "text" for cell in first)
    for index, cell in enumerate(first):
        under = {_parse(row[index])[0] for row in below if index < len(row)}
        if _parse(cell)[0] == "text" and "text" not in under:
            return True
    return False


def _read(text: str, ext: str, max_rows: int) -> dict[str, Any]:
    """Rows, columns, header, a preview and one summary per column, from the text that was read."""
    source = io.StringIO(text, newline="")
    lines = [line for line in islice(source, LOOKAHEAD) if line.strip()]
    delimiter, found = _delimiter(lines, "\t" if ext == "tsv" else None)
    source.seek(0)
    if delimiter is None:
        rows: Iterator[list[str]] = ([line.rstrip("\r\n")] for line in source)
    else:
        rows = csv.reader(source, delimiter=delimiter)
    head = [row for row in islice(rows, LOOKAHEAD) if any(cell.strip() for cell in row)]
    if not head:
        return {}
    first, below = head[0], head[1:]
    header = _is_header(first, below)
    # The header fixes the width; without one, most of the first rows do.
    width = len(first) if header else Counter(len(row) for row in head).most_common(1)[0][0]
    names = ([cell.strip()[:120] for cell in first] if header
             else [f"column_{number}" for number in range(1, width + 1)])
    columns = [_Column() for _ in range(width)]
    n_rows = ragged = 0
    preview: list[list[str]] = []
    more = False
    for row in chain(below, rows) if header else chain(head, rows):
        if not any(cell.strip() for cell in row):
            continue
        if n_rows >= max_rows:
            more = True
            break
        n_rows += 1
        ragged += len(row) != width
        if n_rows <= PREVIEW_ROWS:
            preview.append([cell[:MAX_CELL_CHARS] for cell in row[:PREVIEW_COLUMNS]])
        cells = row[:width] + [""] * (width - len(row))  # a short row leaves blank cells
        for index, cell in enumerate(cells):
            kind, value = _parse(cell)
            column = columns[index]
            if not kind:
                column.blank += 1
                continue
            column.count += 1
            column.kinds.add(kind)
            if kind == "integer" or (kind == "number" and math.isfinite(value)):
                column.finite += 1
                column.total += value
                if value < column.low:
                    column.low = value
                if value > column.high:
                    column.high = value
            elif kind == "number":
                column.nonfinite += 1
    return {
        "n_rows": n_rows, "names": names, "columns": columns, "header": header, "preview": preview,
        "delimiter": delimiter, "found": found, "more": more, "ragged": ragged,
    }


class _Column:
    """What one column holds, gathered cell by cell while the rows are read."""

    __slots__ = ("kinds", "count", "blank", "finite", "nonfinite", "low", "high", "total")

    def __init__(self) -> None:
        self.kinds: set[str] = set()
        self.count = self.blank = self.finite = self.nonfinite = 0
        self.low, self.high, self.total = math.inf, -math.inf, 0


def _typed(cell: str) -> tuple[str, int | float | None]:
    """(kind, value) of a cell's text. Blank cells are sorted out before this is asked."""
    if _INT.fullmatch(cell):
        return "integer", int(cell)
    if _FLOAT.fullmatch(cell) or _SPECIAL.fullmatch(cell):
        return "number", float(cell)
    if cell.lower() in ("true", "false"):
        return "bool", None
    if _DATETIME.fullmatch(cell):
        return "datetime-like", None
    return "text", None


def _parse(cell: str) -> tuple[str, int | float | None]:
    cell = cell.strip()
    return ("", None) if not cell else _typed(cell)


def _kind_of(kinds: set[str]) -> str:
    """One kind for a column from the kinds seen in it. A mixture reads as text."""
    for allowed, kind in (({"integer"}, "integer"), ({"integer", "number"}, "number"), ({"bool"}, "bool"),
                          ({"datetime-like"}, "datetime-like")):
        if kinds and kinds <= allowed:
            return kind
    return "text" if kinds else "empty"


def _summaries(names: list[str], columns: list[_Column]) -> dict[str, dict[str, Any]]:
    """One entry per column. They are inferred, so they only ever sit under ``derived``."""
    out: dict[str, dict[str, Any]] = {}
    seen: Counter[str] = Counter()
    for name, column in zip(names[:MAX_COLUMNS_KEPT], columns[:MAX_COLUMNS_KEPT], strict=True):
        seen[name] += 1
        key = name if seen[name] == 1 else f"{name}#{seen[name]}"  # a repeated name gets its own entry
        entry: dict[str, Any] = {"kind": _kind_of(column.kinds), "n": column.count, "blank": column.blank}
        if column.nonfinite:
            entry["nonfinite"] = column.nonfinite
        if column.finite:
            entry.update(min=column.low, max=column.high)
            mean_val = column.total / column.finite
            if math.isfinite(mean_val):
                entry["mean"] = float(f"{mean_val:.6g}")
        out[key] = entry
    return out


# -------------------------------------------------------------------------------------- arrays


class Reading(NamedTuple):
    """What one array file holds. ``arrays`` is None when the reader it needs is not installed."""

    arrays: list[dict[str, Any]] | None
    extra: dict[str, Any]  # what only this format has, or the note that says why nothing was read
    reader: str


class ArrayConnector:
    id = "array"
    version = "3"
    extensions = ("npy", "npz", "parquet", "h5", "hdf5", "mat")
    # The readers it reads through, by import name. The pipeline appends the ones it finds to the
    # version it records, so installing one later has these files read again by an ordinary scan.
    optional = ("numpy", "h5py", "scipy.io", "pyarrow.parquet", "fastparquet", "polars")

    def accepts(self, path) -> bool:
        # numpy is optional: without it an NPY or NPZ file is left for the catalog entry.
        return Path(path).suffix.lower().lstrip(".") not in ("npy", "npz") or library("numpy") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_ARRAY_FILE_MB << 20:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"larger than {MAX_ARRAY_FILE_MB} MB: registered, not parsed"
            yield draft
            return
        if rec.ext == "parquet":
            yield from _parquet(ctx)
            return
        reading = {"npy": _numpy_file, "npz": _numpy_file, "mat": _mat}.get(rec.ext, _hdf5)(ctx)
        if reading.arrays is None:
            draft = catalog_draft(rec)
            draft.fields["note"] = reading.extra["note"]
            yield draft
            return
        arrays = reading.arrays
        pickled = [entry["name"] for entry in arrays if entry.get("pickled")]
        notes = [reading.extra.pop("note", None)]
        if pickled:
            notes.append(f"holds pickled Python objects ({', '.join(pickled[:20])}): their headers were "
                         "read, their values were not; nothing is ever unpickled")
        derived: dict[str, Any] = {
            "method": "elements counted from the shape each header states",
            "n_arrays": len(arrays),
            "elements": sum(prod(entry["shape"]) for entry in arrays if "shape" in entry),
            **(_array_summaries(rec, arrays, reading.reader) or {}),
        }
        fields: dict[str, Any] = {
            **catalog_fields(rec), "arrays": arrays, **reading.extra, "derived": derived,
        }
        if any(notes):
            fields["note"] = "; ".join(note for note in notes if note)
        yield AssetDraft(
            kind="array", title=_title(rec, arrays), locator="root",
            text="\n".join([rec.name, *(entry["name"] for entry in arrays),
                            *(field for entry in arrays for field in entry.get("fields", [])),
                            *fields.get("attributes", {})]),
            fields=fields, tags=["array", rec.ext, *(["pickled"] if pickled else [])],
            level=Level.PARSED, evidence={"arrays": len(arrays), "reader": reading.reader},
        )


def _title(rec, arrays: list[dict[str, Any]]) -> str:
    """``fields.npy (float64 128x64)``; any other file keeps its plain name."""
    if rec.ext != "npy" or not arrays:
        return rec.name
    shape = "x".join(str(n) for n in arrays[0]["shape"]) or "scalar"
    kind = f"{len(arrays[0]['fields'])} fields" if "fields" in arrays[0] else arrays[0]["dtype"]
    return f"{rec.name} ({kind} {shape})"


# ------------------------------------------------------------------ array summaries


@contextmanager
def _open_array_reader(rec, reader: str):
    """Open the underlying array container once and yield a per-entry loader."""
    np = library("numpy")
    if np is None:
        yield None
        return
    if reader == "numpy":
        if rec.ext == "npy":
            arr = np.load(rec.path, mmap_mode="r", allow_pickle=False)
            yield lambda _entry: arr
            return
        with np.load(rec.path, allow_pickle=False) as archive:
            yield lambda entry: archive[entry["name"]]
        return
    if reader == "h5py":
        h5py = library("h5py")
        if h5py is None:
            yield None
            return
        with h5py.File(rec.path, "r") as handle:
            yield lambda entry: handle[entry["name"]][()]
        return
    if reader == "scipy.io.whosmat":
        scipy = library("scipy.io")
        if scipy is None:
            yield None
            return
        yield lambda entry: scipy.loadmat(rec.path, variable_names=[entry["name"]])[entry["name"]]
        return
    yield None


def _values_of(rec, reader: str):
    """Backward-compatible single-entry loader."""
    np = library("numpy")
    if np is None:
        return None
    if reader == "numpy":
        if rec.ext == "npy":
            return lambda entry: np.load(rec.path, mmap_mode="r", allow_pickle=False)
        def read_npz(entry):
            with np.load(rec.path, allow_pickle=False) as archive:
                return archive[entry["name"]]
        return read_npz
    if reader == "h5py":
        def read(entry):
            h5py = library("h5py")
            with h5py.File(rec.path, "r") as handle:
                return handle[entry["name"]][()]
        return read
    if reader == "scipy.io.whosmat":
        def read(entry):
            scipy = library("scipy.io")
            return scipy.loadmat(rec.path, variable_names=[entry["name"]])[entry["name"]]
        return read
    return None


def _number(value) -> Any:
    """One recorded value as a JSON-safe number; infinity and NaN are written out."""
    value = float(value)
    return value if math.isfinite(value) else str(value)


def _summary(np, name: str, values) -> dict[str, Any] | None:
    """count, min, max, mean and NaN count of one array's values; first and last of a frequency axis.

    An array whose name suggests it holds the sweep's frequency axis (one
    containing ``freq``, ``f_ghz`` or ``f_hz``) keeps its first and last value,
    which is where a sweep starts and ends. Only arrays of a real integer or
    float type are summarized; a bool, complex or structured one returns None.
    """
    kind = getattr(values.dtype, "kind", "")
    if kind not in ("i", "u", "f"):
        return None
    flat = values.ravel()
    out: dict[str, Any] = {"count": int(flat.size)}
    if not flat.size:
        return out
    finite = flat if kind != "f" else flat[np.isfinite(flat)]
    nan = int(flat.size) - int(finite.size)
    if nan > 0:
        out["nan"] = nan
    if finite.size:
        out["min"] = _number(finite.min())
        out["max"] = _number(finite.max())
        mean_val = float(finite.mean())
        if math.isfinite(mean_val):
            out["mean"] = float(f"{mean_val:.6g}")
    if any(hint in name.lower() for hint in _FREQ_HINTS):
        out["first"] = _number(flat[0])
        out["last"] = _number(flat[-1])
    return out


def _as_array(np, values):
    return values if hasattr(values, "ravel") and hasattr(values, "dtype") else np.asarray(values)


def _array_summaries(rec, arrays: list[dict[str, Any]], reader: str) -> dict[str, Any] | None:
    """The bounded summaries of an array file's numeric arrays, and the sentence saying how.

    Nothing larger than the budget is read; what was skipped is said, with why.
    """
    np = library("numpy")
    if np is None or not arrays:
        return None
    summaries: dict[str, Any] = {}
    skipped: dict[str, str] = {}
    to_read: list[dict[str, Any]] = []
    budget = MAX_SUM_TOTAL
    for entry in arrays:
        name = entry["name"]
        if entry.get("pickled"):
            skipped[name] = "an array of Python objects is never unpickled"
            continue
        if "fields" in entry:
            skipped[name] = "a structured array is not summarized"
            continue
        count = prod(entry["shape"]) if entry.get("shape") else 1
        if count > MAX_SUM_VALUES:
            skipped[name] = f"more than {MAX_SUM_VALUES:,} values"
            continue
        if count > budget:
            skipped[name] = "the file's summary budget ran out"
            continue
        budget -= count
        to_read.append(entry)
    if to_read:
        with _open_array_reader(rec, reader) as load:
            if load is None:
                return None
            for entry in to_read:
                name = entry["name"]
                try:
                    summary = _summary(np, name, _as_array(np, load(entry)))
                except Exception as exc:
                    skipped[name] = f"could not be read: {type(exc).__name__}: {str(exc)[:80]}"
                    continue
                if summary:
                    summaries[name] = summary
    out: dict[str, Any] = {
        "summaries_method": "count, min, max and mean of each array of a real integer or float "
                            "type within the value budget, its NaN count when there is one, and "
                            "the first and last value of a name that reads as a frequency axis "
                            "(one containing freq, f_ghz or f_hz); nothing beyond the budget "
                            "is read",
    }
    if summaries:
        out["summaries"] = summaries
    if skipped:
        out["summaries_skipped"] = skipped
    return out


def _unread(reader: str, note: str) -> Reading:
    return Reading(None, {"note": note}, reader)


def _entry(name: str, shape, dtype, kind: str) -> dict[str, Any]:
    """One array as its header states it."""
    entry: dict[str, Any] = {"name": name, "type": kind, "shape": [int(n) for n in shape], "dtype": str(dtype)[:200]}
    if dtype.names:  # a structured array is a table: its fields are the column names
        entry["fields"] = list(dtype.names)[:MAX_COLUMNS_KEPT]
    return entry


def _npy_header(np, stream, name: str) -> dict[str, Any]:
    """One array from its .npy header. Only the header is read, so nothing is ever unpickled."""
    version = np.lib.format.read_magic(stream)
    if version == (3, 0):  # numpy has no public reader for this one yet; its header is a plain literal
        size = int.from_bytes(stream.read(4), "little")
        if size > MAX_HEADER_BYTES:
            raise ValueError(f"the header says it is {size:,} bytes long: too large to be read")
        header = ast.literal_eval(stream.read(size).decode("utf-8"))
        shape, dtype = header["shape"], np.lib.format.descr_to_dtype(header["descr"])
        fortran = header["fortran_order"]
    else:
        readers = {(1, 0): np.lib.format.read_array_header_1_0, (2, 0): np.lib.format.read_array_header_2_0}
        if version not in readers:
            raise ValueError(f"header version {version[0]}.{version[1]} is not known here")
        # numpy keeps its own reader to a 10,000-byte header; a table of a few hundred columns is longer.
        shape, fortran, dtype = readers[version](stream, MAX_HEADER_BYTES)
    entry = _entry(name, shape, dtype, "array")
    if dtype.hasobject:  # in an .npy file an object array is a pickle: the header is all that is ever read
        entry["pickled"] = True
    if fortran:
        entry["order"] = "F"
    return entry


def _numpy_file(ctx: ExtractContext) -> Reading:
    """NPY and NPZ through numpy's own header readers: shape and type without touching the data."""
    rec, np = ctx.file, library("numpy")
    if np is None:
        return _unread("numpy", "needs numpy to be read; registered by name and size only")
    members = None
    arrays: list[dict[str, Any]] = []
    try:
        if rec.ext == "npy":
            with open(rec.path, "rb") as handle:
                arrays.append(_npy_header(np, handle, rec.name))
        else:
            with zipfile.ZipFile(rec.path) as archive:  # an NPZ is a zip of .npy members
                members = [name for name in archive.namelist() if name.endswith(".npy")]
                for name in members[:MAX_ARRAYS]:
                    with archive.open(name) as handle:
                        arrays.append(_npy_header(np, handle, name[:-4]))
    except (OSError, ValueError, EOFError, zipfile.BadZipFile) as exc:
        raise ValueError(f"{rec.ext.upper()} file could not be read: {type(exc).__name__}: {exc}"[:300]) from exc
    if not arrays:
        raise ValueError("NPZ file could not be read: no .npy member inside")
    extra = {"arrays_omitted": len(members) - MAX_ARRAYS} if members and len(members) > MAX_ARRAYS else {}
    return Reading(arrays, extra, "numpy")


def _scalar(value: Any) -> Any:
    """An attribute as a short string, a number or a boolean; None for anything larger."""
    try:
        value = value.item() if hasattr(value, "item") else value  # a numpy scalar or a one-element array
    except ValueError:  # an array of several elements
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, float) and not math.isfinite(value):
        value = str(value)
    if isinstance(value, str):
        return value[:200]
    return value if isinstance(value, (bool, int, float)) else None


def _attributes(attrs) -> tuple[dict[str, Any], list[str]]:
    """Attributes that are a string or a scalar, and the names of those that are more."""
    kept: dict[str, Any] = {}
    others: list[str] = []
    for key in list(attrs.keys())[:MAX_ATTRIBUTES]:
        value = _scalar(attrs[key])
        if value is None:
            others.append(str(key)[:120])
        else:
            kept[str(key)[:120]] = value
    return kept, others


def _objects(
    h5py, group, prefix: str, budget: list[int], skip: frozenset[str], seen: set[Any] | None = None
) -> Iterator[tuple[str, Any]]:
    """(path, object) below an HDF5 group, safely skipping dangling links and cycles."""
    if seen is None:
        seen = set()
    try:
        g_info = h5py.h5o.get_info(group.id)
        if g_info.addr in seen:
            return
        seen.add(g_info.addr)
    except Exception:
        pass
    for name in group:
        path = f"{prefix}/{name}" if prefix else name
        if path in skip:
            continue
        try:
            obj = group[name]
        except (KeyError, OSError, ValueError):
            continue  # dangling soft/external link
        if budget[0] <= 0:
            return
        budget[0] -= 1
        yield path, obj
        if isinstance(obj, h5py.Group):
            yield from _objects(h5py, obj, path, budget, skip, seen)


def _tree(ctx: ExtractContext, h5py, *, matlab: bool = False) -> Reading:
    """Datasets and groups below the root, and the attributes set on the root."""
    arrays: list[dict[str, Any]] = []
    budget = [MAX_ARRAYS]
    try:
        with h5py.File(ctx.file.path, "r") as root:
            attributes, others = _attributes(root.attrs)
            # MATLAB keeps what its cells and structs refer to in "#refs#": a pool, not a variable.
            skip = frozenset({"#refs#"}) if matlab else frozenset()
            for path, obj in _objects(h5py, root, "", budget, skip):
                if isinstance(obj, h5py.Dataset):
                    arrays.append(_entry(path, obj.shape, obj.dtype, "dataset"))
                else:
                    arrays.append({"name": path, "type": "group"})
                if matlab and "MATLAB_class" in obj.attrs:
                    arrays[-1]["matlab_class"] = _scalar(obj.attrs["MATLAB_class"])
    except OSError as exc:
        raise ValueError(f"{'MAT' if matlab else 'HDF5'} file could not be read: {str(exc)[:160]}") from exc
    extra: dict[str, Any] = {}
    if attributes:
        extra["attributes"] = attributes
    if others:
        extra["attributes_not_kept"] = others[:MAX_ARRAYS]
    note = f"only the first {MAX_ARRAYS} objects are listed" if budget[0] <= 0 else ""
    if matlab:
        note = "; ".join(part for part in (note, "shapes are as the datasets store them: MATLAB writes arrays "
                                             "the other way round") if part)
    if note:
        extra["note"] = note
    return Reading(arrays, extra, "h5py")


def _hdf5(ctx: ExtractContext) -> Reading:
    h5py = library("h5py")
    if h5py is None:
        return _unread("h5py", "needs the h5py extra to be read; registered by name and size only")
    return _tree(ctx, h5py)


def _mat(ctx: ExtractContext) -> Reading:
    """A MATLAB 7.3 file is HDF5. Older ones are listed variable by variable through scipy."""
    rec = ctx.file
    if ctx.read_bytes(8) == _HDF5:
        h5py = library("h5py")
        if h5py is None:
            return _unread("h5py", "a MATLAB 7.3 file: needs the h5py extra to be read; "
                                  "registered by name and size only")
        return _tree(ctx, h5py, matlab=True)
    scipy = library("scipy.io")
    if scipy is None:
        return _unread("scipy", "needs the scipy extra (MATLAB 7.3 files: the h5py extra) to be read; "
                                "registered by name and size only")
    try:
        variables = scipy.whosmat(rec.path)
    except Exception as exc:  # scipy names no single error for a file it cannot read
        raise ValueError(f"MAT file could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc
    arrays = [{"name": name, "type": "variable", "shape": [int(n) for n in shape], "dtype": matlab_class}
              for name, shape, matlab_class in variables[:MAX_ARRAYS]]
    extra = {"arrays_omitted": len(variables) - MAX_ARRAYS} if len(variables) > MAX_ARRAYS else {}
    return Reading(arrays, extra, "scipy.io.whosmat")


def _footer_arrow(parquet, path):
    """Column names and types, rows and row groups, as pyarrow reads the footer."""
    file = parquet.ParquetFile(path)
    try:
        types = {field.name: str(field.type) for field in file.schema_arrow}
        footer = file.metadata
        info = {"n_rows": footer.num_rows, "row_groups": footer.num_row_groups,
                "format_version": footer.format_version, "created_by": str(footer.created_by)[:120]}
    finally:
        file.close()  # the source file is not held open one moment longer than the footer takes
    return types, info


def _footer_fastparquet(fastparquet, path):
    file = fastparquet.ParquetFile(path)
    types = getattr(file, "dtypes", None) or {}
    return ({str(name): str(types.get(name, "")) for name in file.columns},
            {"n_rows": int(file.info["rows"]), "row_groups": int(file.info["row_groups"])})


def _footer_polars(polars, path):
    types = {str(name): str(dtype) for name, dtype in polars.read_parquet_schema(path).items()}
    # A count over a lazy scan is answered from the footer, without reading any column.
    length = getattr(polars, "len", None) or polars.count
    return types, {"n_rows": int(polars.scan_parquet(path).select(length()).collect().item())}


_FOOTERS = (("pyarrow.parquet", _footer_arrow), ("fastparquet", _footer_fastparquet), ("polars", _footer_polars))


def _parquet_summaries(path: Path, n_rows: int) -> dict[str, Any]:
    """The numeric columns' summaries, one column read at a time, within the value budget.

    Only pyarrow's reader can take a single column; where fastparquet or polars
    read the footer there are no summaries, and the asset does not pretend.
    """
    pa, parquet = library("pyarrow"), library("pyarrow.parquet")
    np = library("numpy")
    if pa is None or parquet is None or np is None:
        return {}
    summaries: dict[str, Any] = {}
    skipped: dict[str, str] = {}
    budget = MAX_SUM_TOTAL
    file = parquet.ParquetFile(path)
    try:
        for field in file.schema_arrow:
            if not (pa.types.is_integer(field.type) or pa.types.is_floating(field.type)):
                continue
            if n_rows > MAX_SUM_VALUES:
                skipped[field.name] = f"more than {MAX_SUM_VALUES:,} values"
                continue
            if n_rows > budget:
                skipped[field.name] = "the file's summary budget ran out"
                continue
            budget -= n_rows
            try:
                values = file.read(columns=[field.name]).column(0).to_numpy(zero_copy_only=False)
                summary = _summary(np, field.name, _as_array(np, values))
            except Exception as exc:
                skipped[field.name] = f"could not be read: {type(exc).__name__}: {str(exc)[:80]}"
                continue
            if summary:
                summaries[field.name] = summary
    finally:
        file.close()  # the source file is not held open one moment longer than the summaries take
    out: dict[str, Any] = {
        "summaries_method": "count, min, max and mean of each integer or float column within the "
                            "value budget, its NaN count when there is one, and the first and "
                            "last value of a name that reads as a frequency axis (one containing "
                            "freq, f_ghz or f_hz); nothing beyond the budget is read",
    }
    if summaries:
        out["summaries"] = summaries
    if skipped:
        out["summaries_skipped"] = skipped
    return out


def _parquet(ctx: ExtractContext) -> Iterator[AssetDraft]:
    """Column names and types, rows and row groups, from the footer, through whichever reader is installed."""
    rec = ctx.file
    failures = []
    for name, footer in _FOOTERS:
        reader = library(name)
        if reader is None:
            continue
        try:
            types, info = footer(reader, rec.path)
        except Exception as exc:  # a reader that is installed but cannot open it: the next one may
            failures.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
            continue
        fields: dict[str, Any] = {**catalog_fields(rec), "columns": list(types),
                                  "column_types": types, **info}
        if name == "pyarrow.parquet":
            summaries = _parquet_summaries(rec.path, info["n_rows"])
            if summaries:
                fields["derived"] = summaries
        yield AssetDraft(
            kind="table", title=f"{rec.name} ({_count(info['n_rows'], 'row')} x "
                                f"{_count(len(types), 'column')})", locator="root",
            text="\n".join([rec.name, *types]),
            fields=fields,
            tags=["table", rec.ext], level=Level.PARSED,
            evidence={"columns": len(types), "reader": name},
        )
        return
    if failures:
        raise ValueError(f"Parquet file could not be read: {'; '.join(failures)[:300]}")
    draft = catalog_draft(rec)
    draft.fields["note"] = ("needs the pyarrow extra (or fastparquet, or polars) to be read; "
                            "registered by name and size only")
    yield draft
