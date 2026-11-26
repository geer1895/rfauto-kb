from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import file_row, make_ingestor
from design_kb.config import RootConfig
from design_kb.connectors.rfauto_point import RfautoPointConnector
from design_kb.search import SearchQuery, run_search

SECRET_HOST = "LABPC-7QQ2X1"


def sparams_csv(n_ports: int = 2, points: int = 4) -> str:
    names = ["freq_hz"]
    for i in range(1, n_ports + 1):
        for j in range(1, n_ports + 1):
            names += [f"re_S{i}{j}", f"im_S{i}{j}"]
    lines = [",".join(names)]
    for index in range(points):
        row = [f"{2.0e9 + index * 3.75e6:.1f}"]
        for i in range(1, n_ports + 1):
            for j in range(1, n_ports + 1):
                row += ["0.0", "0.0"] if i != j else ["-0.11", "-0.96"]
        lines.append(",".join(row))
    return "\n".join(lines) + "\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dump(path: Path, data: object) -> None:
    _write(path, json.dumps(data, indent=1, ensure_ascii=False))


@pytest.fixture
def points(tmp_path: Path, home: Path, data: Path):
    # A calibrated point: curve, mask, and a record with two parameter blocks.
    base = data / "hairpin_calib/pt0_wideband"
    _write(base / "sparams.csv", sparams_csv(2))
    _dump(base / "sparams.mask.json", {
        "schema_version": 1, "n_ports": 2, "excite_port": 1,
        "measured_mask": [[True, True], [True, True]], "filler_columns": [],
        "reciprocity_filled": True, "symmetry_filled": False,
    })
    _dump(base / "calib.json", {
        "pt": "pt0_wideband", "hostname": SECRET_HOST,
        "design_params": {"gap_mm": 0.7, "order": 3},
        "calib_params": {"gap_mm": 0.5, "order": 3},
        "changed": {"gap_mm": [0.7, 0.5]},
        "f0_ghz": 2.0, "fbw": 0.1, "mesh_mm": 0.2, "solve_s": 310.5, "verdict": "PASS",
    })
    _write(base / "port_beta.csv", "freq_hz,beta_rad_per_m\n2e9,71.03\n")
    _write(base / "simulation.py", "# driver\n")
    _write(base / "fdtd/et.h5", "raw field dump")
    # A point whose record names it differently from its folder.
    odd = data / "hairpin_refix/odd_run_trunc"
    _write(odd / "sparams.csv", sparams_csv(5, points=3))
    _dump(odd / "calib.json", {
        "pt": "odd_run", "design_params": {"gap_mm": 0.2}, "verdict": "FAIL",
        "band_metrics": {"il_db": -4.4}, "log": r"D:\work\refix\run.log 10.0.0.7",
    })
    # A bare curve with nothing next to it, and a folder that only has a verdict.
    _write(data / "c10_gt/evals/eval_0001/sparams.csv", sparams_csv(3))
    _write(data / "campaign_b/branchline/sparams.csv", sparams_csv(4))
    _dump(data / "campaign_b/branchline/verdict.json", {"verdict": "FAIL", "reasons": ["rl"]})
    # An ordinary table that merely has a frequency column.
    _write(data / "tables/summary.csv", "f_ghz,s11_db\n2.4,-18.5\n")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="lake", path=data))
    return store


def _assets(store, kind: str) -> list[dict]:
    return [
        {"title": row[0], "fields": json.loads(row[1])}
        for row in store.conn.execute(
            "SELECT title, fields_json FROM assets WHERE kind = ?", (kind,)
        )
    ]


def test_accepts_only_s_parameter_tables(tmp_path: Path) -> None:
    connector = RfautoPointConnector()
    curve = tmp_path / "sparams.csv"
    _write(curve, sparams_csv(2))
    plain = tmp_path / "summary.csv"
    _write(plain, "f_ghz,s11_db\n2.4,-18.5\n")
    assert connector.accepts(curve) is True
    assert connector.accepts(plain) is False
    assert connector.accepts(tmp_path / "missing.csv") is False


def test_curve_and_records_are_joined_by_folder(points) -> None:
    curves = {a["fields"]["point"]: a["fields"] for a in _assets(points, "s_param")}
    pt0 = curves["pt0_wideband"]
    assert pt0["n_ports"] == 2 and pt0["n_points"] == 4
    assert pt0["f_min_hz"] == 2.0e9 and pt0["f_max_hz"] == pytest.approx(2.01125e9)
    assert pt0["columns"] == 9 and pt0["format"] == "RI"
    assert pt0["mask"]["reciprocity_filled"] is True  # the solver's own statement
    assert pt0["fidelity_tier"] == "unknown" and pt0["real_solver"] is False


def test_solver_hints_are_listed_not_interpreted(points) -> None:
    pt0 = {a["fields"]["point"]: a["fields"] for a in _assets(points, "s_param")}["pt0_wideband"]
    assert pt0["solver_hints"] == ["fdtd folder", "port_beta.csv", "simulation.py"]
    assert pt0["campaign"] == "hairpin_calib" and pt0["folder"] == "hairpin_calib/pt0_wideband"
    assert len(_assets(points, "s_param")) == 4  # one per curve, including the bare one


def test_design_point_keeps_both_parameter_blocks_and_the_written_verdict(points) -> None:
    by_point = {a["fields"]["point"]: a["fields"] for a in _assets(points, "design_point")}
    assert sorted(by_point) == ["branchline", "odd_run_trunc", "pt0_wideband"]

    pt0 = by_point["pt0_wideband"]
    # calib_params is the geometry really built; it outranks design_params.
    assert pt0["params"] == {"gap_mm": 0.5, "order": 3}
    assert pt0["param_source"] == "calib_params"
    assert pt0["design_params"] == {"gap_mm": 0.7, "order": 3}
    assert pt0["changed"] == {"gap_mm": [0.7, 0.5]}
    assert pt0["verdict"] == "PASS" and pt0["pt_matches_folder"] is True
    assert pt0["recorded"]["solve_s"] == 310.5 and pt0["recorded"]["f0_ghz"] == 2.0
    assert pt0["curve"]["n_points"] == 4
    assert "hostname" not in pt0["recorded"]  # the machine stays out

    odd = by_point["odd_run_trunc"]
    assert odd["params"] == {"gap_mm": 0.2} and odd["param_source"] == "design_params"
    assert odd["verdict"] == "FAIL" and odd["pt_matches_folder"] is False
    assert odd["recorded"]["log"] == "<path> <address>"


def test_a_verdict_file_alone_makes_a_point(points) -> None:
    branch = {a["fields"]["point"]: a["fields"] for a in _assets(points, "design_point")}.get(
        "branchline"
    )
    assert branch is not None and branch["verdict"] == "FAIL"
    assert branch["params"] == {} and branch["verdict_record"]["reasons"] == ["rl"]
    assert branch["curve"]["n_ports"] == 4


def test_the_rest_of_the_folder_is_claimed_and_field_dumps_are_left_out(points) -> None:
    owner = file_row(points, "lake", "hairpin_calib/pt0_wideband/sparams.csv")
    assert owner["status"] == "ok" and owner["connector_id"] == "rfauto_point" and owner["level"] == 1
    for rel in ("calib.json", "sparams.mask.json", "port_beta.csv", "simulation.py"):
        row = file_row(points, "lake", f"hairpin_calib/pt0_wideband/{rel}")
        assert row["status"] == "claimed" and row["claimed_by"] == owner["file_id"]
    assert points.get_file("lake", "hairpin_calib/pt0_wideband/fdtd/et.h5") is None
    table = file_row(points, "lake", "tables/summary.csv")
    # an ordinary table is not an S-parameter curve: it falls through to the table connector
    assert table["connector_id"] == "table" and table["status"] == "ok" and table["level"] == 1


def test_search_points(points) -> None:
    hits, total = run_search(
        points, SearchQuery(kinds=["design_point"], where=[("verdict", "eq", "FAIL")])
    )
    assert total == 2 and {hit["fields"]["point"] for hit in hits} == {
        "odd_run_trunc", "branchline",
    }
    hits, total = run_search(points, SearchQuery(kinds=["s_param"], where=[("n_ports", "ge", "4")]))
    assert total == 2
    hits, total = run_search(
        points, SearchQuery(kinds=["design_point"], where=[("params.gap_mm", "eq", "0.5")])
    )
    assert total == 1 and hits[0]["fields"]["point"] == "pt0_wideband"
