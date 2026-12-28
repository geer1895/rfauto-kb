from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from design_kb.connectors import tables
from design_kb.contracts import ExtractContext, FileRecord, Level

HDF5 = b"\x89HDF\r\n\x1a\n"
COLUMNS = ["id", "gain_db", "measured_on", "ok", "note", "unused"]
ROWS = [
    ["1", "2.5", "2024-01-05", "true", "café", ""],
    ["2", "", "2024-01-06 10:00", "False", "", ""],
    ["3", "-1.25", "2024-01-07", "TRUE", "rework", ""],
]


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path, **settings) -> list:
    return list(connector.extract(context(path, home, **settings)))


def table(delimiter: str, encoding: str) -> bytes:
    lines = [delimiter.join(COLUMNS), *(delimiter.join(row) for row in ROWS)]
    return ("\r\n".join(lines) + "\r\n").encode(encoding)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "latin-1"])
@pytest.mark.parametrize("delimiter", [",", "\t", ";", "|"])
def test_a_csv_is_read_for_its_columns_and_its_derived_summaries(tmp_path: Path, delimiter: str,
                                                                 encoding: str) -> None:
    source = tmp_path / "gain.csv"
    source.write_bytes(table(delimiter, encoding))
    (asset,) = read(tables.TableConnector(), source, tmp_path)

    assert asset.kind == "table" and asset.title == "gain.csv (3 rows x 6 columns)"
    assert asset.level == Level.PARSED and asset.tags == ["table", "csv"]
    assert asset.fields["columns"] == COLUMNS and asset.fields["n_rows"] == 3 and asset.fields["n_columns"] == 6
    assert asset.fields["preview"][0] == ROWS[0] and "café" in asset.text
    assert asset.evidence == {"rows_read": 3, "columns": 6, "delimiter": delimiter, "encoding": encoding}

    # The kinds and the ranges are not written in the file: they are worked out, and say so.
    derived = asset.fields["derived"]
    assert (derived["delimiter"], derived["delimiter_found"], derived["header"]) == (delimiter, True, True)
    assert derived["encoding"] == encoding
    assert derived.get("encoding_is_guess", False) == (encoding == "latin-1")
    assert "inferred" in derived["method"] and "min, max and mean" in derived["method"]
    assert derived["columns"] == {
        "id": {"kind": "integer", "n": 3, "blank": 0, "min": 1, "max": 3, "mean": 2.0},
        "gain_db": {"kind": "number", "n": 2, "blank": 1, "min": -1.25, "max": 2.5, "mean": 0.625},
        "measured_on": {"kind": "datetime-like", "n": 3, "blank": 0},
        "ok": {"kind": "bool", "n": 3, "blank": 0},
        "note": {"kind": "text", "n": 2, "blank": 1},
        "unused": {"kind": "empty", "n": 0, "blank": 3},
    }
    assert "gain_db" in asset.text and "rework" in asset.text
    assert json.dumps(asset.fields, ensure_ascii=False, allow_nan=False)  # it can be stored as it is


def test_a_tsv_is_split_on_tabs_and_what_is_not_a_table_is_still_read(tmp_path: Path) -> None:
    notes = tmp_path / "notes.tsv"
    notes.write_text("name, with comma\tvalue\nSmith, John\t25\n", encoding="utf-8")
    (tsv,) = read(tables.TableConnector(), notes, tmp_path)
    assert tsv.fields["columns"] == ["name, with comma", "value"] and tsv.fields["derived"]["delimiter"] == "\t"

    prose = tmp_path / "prose.csv"
    prose.write_text("This is a line of prose.\nAnother line, with a comma.\n", encoding="utf-8")
    (text,) = read(tables.TableConnector(), prose, tmp_path)
    assert text.fields["n_columns"] == 1 and text.fields["derived"]["delimiter_found"] is False
    assert text.fields["derived"]["columns"] == {"column_1": {"kind": "text", "n": 2, "blank": 0}}
    assert text.fields["preview"] == [["This is a line of prose."], ["Another line, with a comma."]]

    bare = tmp_path / "bare.csv"
    bare.write_text("1.5,2\n2.5,4\n", encoding="utf-8")
    (numbers,) = read(tables.TableConnector(), bare, tmp_path)
    assert numbers.fields["columns"] == ["column_1", "column_2"] and numbers.fields["derived"]["header"] is False

    empty = tmp_path / "empty.csv"
    empty.write_text("\n \n", encoding="utf-8")
    assert read(tables.TableConnector(), empty, tmp_path) == []  # nothing to index: the pipeline calls it empty

    binary = tmp_path / "binary.csv"
    binary.write_bytes(b"a,b\n1,\x002\n")
    with pytest.raises(ValueError, match="CSV file could not be read"):
        read(tables.TableConnector(), binary, tmp_path)


def test_wide_and_long_tables_are_counted_as_far_as_they_are_read_and_say_so(tmp_path: Path) -> None:
    wide = tmp_path / "wide.csv"
    wide.write_text(",".join(f"c{n}" for n in range(600)) + "\n" + ",".join(["1"] * 600) + "\n", encoding="utf-8")
    (table_asset,) = read(tables.TableConnector(), wide, tmp_path)
    assert table_asset.fields["n_columns"] == 600 and len(table_asset.fields["columns"]) == tables.MAX_COLUMNS_KEPT
    assert table_asset.fields["columns_omitted"] == 600 - tables.MAX_COLUMNS_KEPT
    assert len(table_asset.fields["preview"][0]) == tables.PREVIEW_COLUMNS
    assert len(table_asset.fields["derived"]["columns"]) == tables.MAX_COLUMNS_KEPT

    long = tmp_path / "long.csv"
    long.write_text("n\n" + "".join(f"{n}\n" for n in range(30)), encoding="utf-8")
    (capped,) = read(tables.TableConnector(), long, tmp_path, table_max_rows=10)
    assert capped.fields["n_rows"] == 10 and "only the first 10 rows" in capped.fields["truncated"]
    assert capped.fields["derived"]["columns"]["n"]["max"] == 9  # the statistics cover what was read


def test_npy_and_npz_report_names_shapes_and_types_from_their_headers(tmp_path: Path) -> None:
    np = pytest.importorskip("numpy")
    field = tmp_path / "field.npy"
    np.save(field, np.arange(6, dtype=np.float32).reshape(2, 3))
    (single,) = read(tables.ArrayConnector(), field, tmp_path)
    assert single.kind == "array" and single.title == "field.npy (float32 2x3)"
    assert single.fields["arrays"] == [{"name": "field.npy", "type": "array", "shape": [2, 3], "dtype": "float32"}]
    rest = {key: value for key, value in single.fields["derived"].items() if not key.startswith("summaries")}
    assert rest == {"method": "elements counted from the shape each header states", "n_arrays": 1, "elements": 6}
    assert single.fields["derived"]["summaries"] == {
        "field.npy": {"count": 6, "min": 0.0, "max": 5.0, "mean": 2.5},
    }
    assert json.dumps(single.fields, allow_nan=False)

    archive = tmp_path / "run.npz"
    np.savez(archive, loss=np.zeros((4,), dtype=np.int16),
             mask=np.array([[1, 2], [3, 4]], dtype=np.uint8, order="F"))
    (packed,) = read(tables.ArrayConnector(), archive, tmp_path)
    assert packed.title == "run.npz" and [a["name"] for a in packed.fields["arrays"]] == ["loss", "mask"]
    assert packed.fields["arrays"][1]["order"] == "F" and packed.fields["derived"]["elements"] == 8
    assert packed.fields["derived"]["summaries"] == {
        "loss": {"count": 4, "min": 0, "max": 0, "mean": 0.0},
        "mask": {"count": 4, "min": 1, "max": 4, "mean": 2.5},
    }

    for name, data in (("broken.npy", b"not a numpy file"), ("broken.npz", b"PK\x03\x04not a zip")):
        broken = tmp_path / name
        broken.write_bytes(data)
        with pytest.raises(ValueError, match=f"{name[-3:].upper()} file could not be read"):
            read(tables.ArrayConnector(), broken, tmp_path)


REVIVED: list[int] = []


class Payload:
    """An object that can only be read back by unpickling, which must never happen here."""

    def __reduce__(self):
        return _revive, ()


def _revive() -> Payload:
    REVIVED.append(1)
    return Payload()


def test_a_pickled_array_is_reported_from_its_header_and_never_unpickled(tmp_path: Path) -> None:
    np = pytest.importorskip("numpy")
    source = tmp_path / "state.npy"
    np.save(source, np.array([Payload(), Payload()], dtype=object), allow_pickle=True)
    archive = tmp_path / "states.npz"
    np.savez(archive, model=np.array([Payload()], dtype=object), loss=np.ones((2,)))
    for path, names in ((source, ["state.npy"]), (archive, ["model"])):
        (asset,) = read(tables.ArrayConnector(), path, tmp_path)
        pickled = [entry for entry in asset.fields["arrays"] if entry.get("pickled")]
        assert [entry["name"] for entry in pickled] == names
        assert {entry["dtype"] for entry in pickled} == {"object"}
        assert "pickled" in asset.tags and "nothing is ever unpickled" in asset.fields["note"]
        assert asset.fields["arrays"][-1]["name"] in asset.text
    assert REVIVED == []


@pytest.mark.parametrize("ext, head, extra", [
    ("parquet", b"PAR1" + b" " * 8 + b"PAR1", "pyarrow"),
    ("h5", HDF5, "h5py"),
    ("hdf5", b"not really", "h5py"),
    ("mat", b"MATLAB 5.0 MAT-file", "scipy"),
    ("mat", HDF5, "h5py"),
    ("npy", b"\x93NUMPY", "numpy"),
    ("npz", b"PK\x03\x04", "numpy"),
])
def test_without_its_reader_an_array_file_waits_at_the_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               ext: str, head: bytes, extra: str) -> None:
    monkeypatch.setattr(tables, "library", lambda name: None)
    source = tmp_path / f"data.{ext}"
    source.write_bytes(head + b"\0" * 16)
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    assert asset.kind == "file" and asset.level == Level.CATALOG
    assert extra in asset.fields["note"] and "registered by name and size only" in asset.fields["note"]
    # Only the numpy files step aside; the others are registered by this connector and say why.
    assert tables.ArrayConnector().accepts(source) is (ext not in ("npy", "npz"))


class _Type:
    """Stands for a numpy dtype: a name, a width and no fields."""

    def __init__(self, name: str, itemsize: int) -> None:
        self.name, self.itemsize, self.names = name, itemsize, None

    def __str__(self) -> str:
        return self.name


class _Node:
    """Stands for an HDF5 object: members by name, attributes, and for a dataset a shape and a type."""

    def __init__(self, members: dict[str, _Node] | None = None, attrs: dict | None = None,
                 shape: tuple[int, ...] | None = None, dtype: _Type | None = None) -> None:
        self.members, self.attrs, self.shape, self.dtype = members or {}, attrs or {}, shape, dtype

    def __iter__(self):
        return iter(self.members)

    def __getitem__(self, name: str) -> _Node:
        return self.members[name]


class _Group(_Node):
    ...


class _Dataset(_Node):
    ...


class _Scalar:
    """Stands for a numpy scalar, which hands out its value through ``item()``."""

    def __init__(self, value) -> None:
        self.value = value

    def item(self):
        return self.value


class _Vector(list):
    """Stands for a numpy array of several elements, which ``item()`` refuses."""

    def item(self):
        raise ValueError("can only convert an array of size one to a Python scalar")


class _StandIn:
    """The little of h5py that the connector touches, with the tree it should find set on it.

    The real library is not installed in every environment. Where it is, the
    last test of this file reads files written with it.
    """

    Group, Dataset = _Group, _Dataset
    tree: _Node | None = None

    @classmethod
    def File(cls, path, mode: str = "r"):
        return nullcontext(cls.tree)


def test_an_hdf5_file_is_read_for_its_tree_and_its_attributes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    float32, uint16 = _Type("float32", 4), _Type("uint16", 2)
    monkeypatch.setattr(tables, "library", lambda name: _StandIn if name == "h5py" else None)
    source = tmp_path / "run.h5"
    source.write_bytes(HDF5 + b"\0" * 16)

    _StandIn.tree = _Group({
        "fields": _Dataset(shape=(10, 20), dtype=float32),
        "mesh": _Group({"nodes": _Dataset(shape=(5,), dtype=float32)}),
        "ports": _Group(),
        "#refs#": _Group({"a": _Dataset(shape=(1,), dtype=float32)}),
    }, attrs={"solver": "openems", "runs": _Scalar(42), "pi": _Scalar(3.5), "matrix": _Vector([1, 2, 3]),
              "note": b"bytes"})
    (tree,) = read(tables.ArrayConnector(), source, tmp_path)
    assert tree.kind == "array" and tree.tags == ["array", "h5"] and tree.evidence["reader"] == "h5py"
    assert tree.fields["arrays"] == [
        {"name": "fields", "type": "dataset", "shape": [10, 20], "dtype": "float32"},
        {"name": "mesh", "type": "group"},
        {"name": "mesh/nodes", "type": "dataset", "shape": [5], "dtype": "float32"},
        {"name": "ports", "type": "group"},
        {"name": "#refs#", "type": "group"},
        {"name": "#refs#/a", "type": "dataset", "shape": [1], "dtype": "float32"},
    ]
    # Only an attribute that is a string or a scalar is kept; any other is counted by name.
    assert tree.fields["attributes"] == {"solver": "openems", "runs": 42, "pi": 3.5, "note": "bytes"}
    assert tree.fields["attributes_not_kept"] == ["matrix"]
    assert tree.fields["derived"]["elements"] == 206 and "solver" in tree.text

    # A MATLAB 7.3 file is HDF5 too: its reference pool is left out and each variable keeps its class.
    _StandIn.tree = _Group({
        "S11": _Dataset(shape=(2, 101), dtype=float32, attrs={"MATLAB_class": b"double"}),
        "labels": _Group({"x": _Dataset(shape=(3,), dtype=uint16, attrs={"MATLAB_class": b"char"})},
                         attrs={"MATLAB_class": b"struct"}),
        "#refs#": _Group({"a": _Dataset(shape=(1,), dtype=float32)}),
    })
    mat = tmp_path / "data.mat"
    mat.write_bytes(HDF5)
    (variables,) = read(tables.ArrayConnector(), mat, tmp_path)
    assert [a["name"] for a in variables.fields["arrays"]] == ["S11", "labels", "labels/x"]
    assert [a["matlab_class"] for a in variables.fields["arrays"]] == ["double", "struct", "char"]
    assert "MATLAB writes arrays the other way round" in variables.fields["note"]

    _StandIn.tree = _Group({f"d{n:03}": _Dataset(shape=(1,), dtype=float32) for n in range(600)})
    many = tmp_path / "many.h5"
    many.write_bytes(HDF5)
    (cut,) = read(tables.ArrayConnector(), many, tmp_path)
    assert len(cut.fields["arrays"]) == tables.MAX_ARRAYS
    assert "only the first 500 objects are listed" in cut.fields["note"]


def test_parquet_hdf5_and_mat_files_are_read_by_their_reader_where_it_is_installed(tmp_path: Path) -> None:
    """Where a reader is missing this checks the informative asset instead; where it is installed, the read."""
    installed = [name for name, _footer in tables._FOOTERS if tables.library(name)]
    source = tmp_path / "gain.parquet"
    if not installed:
        source.write_bytes(b"PAR1" + b"\0" * 16)  # nothing a reader would accept: none must try
    elif "pyarrow.parquet" not in installed:
        pytest.skip("the fixture here is written with pyarrow")
    else:
        parquet = pytest.importorskip("pyarrow.parquet")
        pyarrow = pytest.importorskip("pyarrow")
        parquet.write_table(pyarrow.table({"freq_hz": [1e9, 2e9], "gain_db": [1.5, None]}), source, row_group_size=1)
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    if not installed:
        assert asset.level == Level.CATALOG and "pyarrow" in asset.fields["note"]
    else:
        assert asset.kind == "table" and asset.fields["columns"] == ["freq_hz", "gain_db"]
        assert asset.fields["column_types"] == {"freq_hz": "double", "gain_db": "double"}
        assert asset.fields["n_rows"] == 2 and asset.fields["row_groups"] == 2

    h5py = tables.library("h5py")
    source = tmp_path / "fields.h5"
    if h5py is None:
        source.write_bytes(HDF5)
    else:
        h5py = pytest.importorskip("h5py")
        with h5py.File(source, "w") as handle:
            handle.attrs["solver"] = "demo"
            handle.create_dataset("e_field", shape=(3, 4), dtype="f4")
            handle.create_group("mesh").create_dataset("nodes", shape=(2, 2), dtype="f4")
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    if h5py is None:
        assert asset.level == Level.CATALOG and "h5py" in asset.fields["note"]
    else:
        assert [a["name"] for a in asset.fields["arrays"]] == ["e_field", "mesh", "mesh/nodes"]
        assert asset.fields["attributes"] == {"solver": "demo"}

    scipy = tables.library("scipy.io")
    source = tmp_path / "data.mat"
    if scipy is None:
        source.write_bytes(b"MATLAB 5.0 MAT-file" + b"\0" * 16)
    else:
        scipy.savemat(source, {"s11": [[0.1, 0.2]], "name": "demo"})
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    if scipy is None:
        assert asset.level == Level.CATALOG and "scipy" in asset.fields["note"]
    else:
        assert asset.fields["arrays"] == [
            {"name": "s11", "type": "variable", "shape": [1, 2], "dtype": "double"},
            # scipy lists a string variable as one row of characters, not as 1 x len
            {"name": "name", "type": "variable", "shape": [1], "dtype": "char"},
        ]


def test_arrays_within_the_budget_are_summarized_and_the_rest_is_said(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    np = pytest.importorskip("numpy")
    source = tmp_path / "run.npz"
    np.savez(source, freq_ghz=np.array([2.0, 2.5, 3.0]), gain_db=np.array([1.0, np.nan, -3.0]),
             flags=np.array([True, False]))
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    derived = asset.fields["derived"]
    json.dumps(asset.fields, allow_nan=False)
    assert derived["summaries"] == {
        "freq_ghz": {"count": 3, "min": 2.0, "max": 3.0, "mean": 2.5, "first": 2.0, "last": 3.0},
        "gain_db": {"count": 3, "min": -3.0, "max": 1.0, "mean": -1.0, "nan": 1},
        # "flags" holds bools, not numbers: no summary, and none promised
    }
    assert "freq" in derived["summaries_method"] and "value budget" in derived["summaries_method"]
    assert "summaries_skipped" not in derived

    # A structured array is a table, not a numeric array: it is skipped, and the asset says so.
    named = tmp_path / "named.npy"
    np.save(named, np.array([("a", 1.5)], dtype=[("label", "U8"), ("value", "f4")]))
    (one,) = read(tables.ArrayConnector(), named, tmp_path)
    assert one.fields["derived"]["summaries_skipped"] == {"named.npy": "a structured array is not summarized"}

    # The per-array and per-file budgets leave larger arrays unread, and the asset says which.
    monkeypatch.setattr(tables, "MAX_SUM_VALUES", 4)
    monkeypatch.setattr(tables, "MAX_SUM_TOTAL", 5)
    archive = tmp_path / "big.npz"
    np.savez(archive, small=np.zeros(3), wide=np.zeros(6), other=np.zeros(4))
    (capped,) = read(tables.ArrayConnector(), archive, tmp_path)
    assert capped.fields["derived"]["summaries"] == {"small": {"count": 3, "min": 0.0, "max": 0.0, "mean": 0.0}}
    assert capped.fields["derived"]["summaries_skipped"] == {
        "wide": "more than 4 values", "other": "the file's summary budget ran out",
    }


def test_hdf5_and_mat_arrays_are_summarized_where_their_reader_is_installed(tmp_path: Path) -> None:
    np = pytest.importorskip("numpy")
    h5py = tables.library("h5py")
    source = tmp_path / "fields.h5"
    if h5py is None:
        source.write_bytes(HDF5)
    else:
        with h5py.File(source, "w") as handle:
            handle.create_dataset("freq_hz", data=np.array([1e9, 2e9, 3e9]))
            group = handle.create_group("mesh")
            group.create_dataset("nodes", data=np.arange(4, dtype=np.float64).reshape(2, 2))
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    if h5py is None:
        assert asset.level == Level.CATALOG
    else:
        json.dumps(asset.fields, allow_nan=False)
        assert asset.fields["derived"]["summaries"] == {
            "freq_hz": {"count": 3, "min": 1e9, "max": 3e9, "mean": 2e9, "first": 1e9, "last": 3e9},
            "mesh/nodes": {"count": 4, "min": 0.0, "max": 3.0, "mean": 1.5},
        }

    scipy = tables.library("scipy.io")
    source = tmp_path / "data.mat"
    if scipy is None:
        source.write_bytes(b"MATLAB 5.0 MAT-file" + b"\0" * 16)
    else:
        scipy.savemat(source, {"s11": [[0.1, 0.2]], "name": "demo"})
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    if scipy is None:
        assert asset.level == Level.CATALOG
    else:
        json.dumps(asset.fields, allow_nan=False)
        assert asset.fields["derived"]["summaries"] == {
            "s11": {"count": 2, "min": 0.1, "max": 0.2, "mean": 0.15},
        }
        # The string variable is not a numeric array, so it has no summary and no excuse.


def test_a_parquet_table_is_summarized_by_column_when_pyarrow_reads_it(tmp_path: Path) -> None:
    if not tables.library("pyarrow.parquet") or not tables.library("numpy"):
        pytest.skip("the summaries here are read with pyarrow")
    pyarrow = pytest.importorskip("pyarrow")
    parquet = pytest.importorskip("pyarrow.parquet")
    source = tmp_path / "sweep.parquet"
    parquet.write_table(pyarrow.table({"freq_ghz": [2.0, 2.5, 3.0], "gain_db": [1.0, None, -3.0],
                                       "note": ["a", "b", "c"]}), source)
    (asset,) = read(tables.ArrayConnector(), source, tmp_path)
    derived = asset.fields["derived"]
    json.dumps(asset.fields, allow_nan=False)
    assert derived["summaries"] == {
        "freq_ghz": {"count": 3, "min": 2.0, "max": 3.0, "mean": 2.5, "first": 2.0, "last": 3.0},
        "gain_db": {"count": 3, "min": -3.0, "max": 1.0, "mean": -1.0, "nan": 1},
    }
    assert "summaries_method" in derived and "note" not in derived["summaries"]


def test_the_table_limits_are_ingest_settings_and_changing_one_reads_the_tables_again(
    tmp_path: Path, home: Path
) -> None:
    """The two limits live in dkb.toml. They are part of what is recorded with a table, so that
    raising or lowering one has the tables read again by an ordinary scan, without --force."""
    from conftest import file_row, make_ingestor
    from design_kb.config import IngestSettings, RootConfig

    data = tmp_path / "data"
    data.mkdir()
    (data / "curves.csv").write_text(
        "f_ghz,s11_db\n" + "".join(f"{2.0 + i * 0.01},{-10 - i * 0.1}\n" for i in range(40)), encoding="utf-8"
    )
    root = RootConfig(name="demo", path=data)
    defaults = IngestSettings()
    store, ingestor = make_ingestor(home)
    first = ingestor.scan(root)
    assert first.ok == 1
    recorded = file_row(store, "demo", "curves.csv")
    assert recorded["connector_id"] == "table"
    assert recorded["connector_version"] == f"{tables.TableConnector.version}|table_max_mb={defaults.table_max_mb},table_max_rows={defaults.table_max_rows}"
    fields = json.loads(store.conn.execute("SELECT fields_json FROM assets WHERE kind = 'table'").fetchone()[0])
    assert fields["n_rows"] == 40 and "truncated" not in fields
    store.close()

    store, ingestor = make_ingestor(home, settings=IngestSettings(table_max_rows=10))
    second = ingestor.scan(root)
    assert (second.ok, second.skipped) == (1, 0)  # read again because the setting changed
    assert file_row(store, "demo", "curves.csv")["connector_version"] == f"{tables.TableConnector.version}|table_max_mb={defaults.table_max_mb},table_max_rows=10"
    fields = json.loads(store.conn.execute("SELECT fields_json FROM assets WHERE kind = 'table'").fetchone()[0])
    assert fields["n_rows"] == 10 and "only the first 10 rows" in fields["truncated"]

    third = ingestor.scan(root)  # same settings again: nothing is read
    assert (third.ok, third.skipped) == (0, 1)
    store.close()
