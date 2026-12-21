from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from design_kb import dataset_export
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.dataset_export import DatasetRefused, export_dataset
from design_kb.store import Store


def _add_file(store: Store, root: Path, name: str, drafts: list[AssetDraft]) -> None:
    record = FileRecord(
        path=root / name, rel_path=name, name=name, ext="json",
        size=10, mtime_ns=1, content_sha256=name.ljust(64, "0")[:64],
        root_id="runs", root_path=root,
    )
    fid = store.upsert_file(record)
    store.replace_assets(
        fid, drafts, content_sha256=name.ljust(64, "0")[:64], connector_id="test", connector_version="1",
    )


def _seed_dataset_store(tmp_path: Path, *, plant: str | None = None) -> Store:
    """Six real runs in three studies, three trials each, plus noise to be filtered."""
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})

    run_drafts = []
    for i in range(1, 7):
        run_drafts.append(AssetDraft(
            kind="design_run", title=f"run_{i}", locator=f"run_{i}",
            fields={
                "run_id": f"run_{i}",
                "template_family": "wilkinson_power_divider",
                "study": "studyA" if i <= 2 else "studyB" if i <= 4 else "studyC",
                "band_ghz": [2.3, 2.5],
                "substrate": "ro4350b",
                "params": {"w_mm": 0.3 + 0.05 * i},
                "param_units": {"w_mm": "mm"},
                "outcome": {"s11_db_max_in_band": -12.0 - i},
                "cost": 0.1 * i,
                "fidelity_tier": "openems", "channel": "openems",
            },
        ))
    run_drafts.append(AssetDraft(
        kind="design_run", title="run_fake", locator="run_fake",
        fields={
            "run_id": "run_fake", "template_family": "wilkinson_power_divider",
            "study": "studyFake", "band_ghz": [2.3, 2.5], "substrate": "ro4350b",
            "params": {"w_mm": 2.0}, "outcome": {"s11_db_max_in_band": -30.0}, "cost": 0.01,
            "fidelity_tier": "fake", "channel": "fake",
        },
    ))
    _add_file(store, runs, "runs.json", run_drafts)

    trials: list[AssetDraft] = []
    for run in range(1, 7):
        study = "studyA" if run <= 2 else "studyB" if run <= 4 else "studyC"
        for trial in range(3):
            fields = {
                "run_id": f"run_{run}",
                "template_family": "wilkinson_power_divider",
                "study": study,
                "campaign": "",
                "channel": plant or "openems",
                "fidelity_tier": "openems",
                "trial_number": trial,
                "point_kind": "trial",
                "cost": 1.0 + 0.1 * (trial + run),
                "params": {"w_mm": round(0.3 + 0.05 * run + 0.01 * trial, 4)},
                "metrics": {
                    "s11_db_max_in_band": -10.0 - run - 0.5 * trial,
                    "s21_db_mean_in_band": -3.2 - 0.1 * trial,
                },
            }
            if run == 6 and trial == 2:
                del fields["metrics"]  # a point with no recorded labels cannot train anything
            trials.append(AssetDraft(
                kind="eval_point", title=f"run_{run} trial {trial}", locator=f"p_{run}_{trial}",
                fields=fields,
            ))
    # Two points from the stand-in channel, filtered out unless asked for.
    for trial in range(2):
        trials.append(AssetDraft(
            kind="eval_point", title=f"run_fake trial {trial}", locator=f"pf_{trial}",
            fields={
                "run_id": "run_fake", "template_family": "wilkinson_power_divider",
                "study": "studyFake", "campaign": "", "channel": "fake", "fidelity_tier": "fake",
                "trial_number": trial, "point_kind": "trial", "cost": 0.01,
                "params": {"w_mm": 2.0 + trial},
                "metrics": {"s11_db_max_in_band": -30.0, "s21_db_mean_in_band": -3.0},
            },
        ))
    _add_file(store, runs, "trials.json", trials)
    store.commit()
    return store


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_rows_landed_with_group_split_and_card(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path)
    out = tmp_path / "dataset"
    res = export_dataset(store, out, template="wilkinson_power_divider", split_by="run", seed=0)

    assert res["derived"] is True and res["template"] == "wilkinson_power_divider"
    assert res["rows"] == 17  # 18 real trials minus the one with no metrics; the fake pair stays out
    assert res["derived_method"].startswith("dataset_export_from_recorded_eval_points")

    rows = {name: _read_jsonl(out / f"{name}.jsonl") for name in ("train", "val", "test")}
    all_rows = [row for split in rows.values() for row in split]
    assert len(all_rows) == res["rows"]

    # No group appears in two splits (a group may, and should, appear many rows within one).
    seen: dict[str, str] = {}
    for name, split_rows in rows.items():
        for group in {row["group"] for row in split_rows}:
            assert group not in seen, f"group {group} in {seen.get(group)} and {name}"
            seen[group] = name
    assert set(seen) == {f"run_{i}" for i in range(1, 7)}
    assert res["splits"]["train"]["groups"] == 4 and res["splits"]["train"]["rows"] == 12
    assert sum(part["rows"] for part in res["splits"].values()) == res["rows"]

    # Row shape: features, labels and provenance as recorded.
    sample = rows["train"][0]
    assert "w_mm" in sample and "s11_db_max_in_band" in sample and "s21_db_mean_in_band" in sample
    assert sample["asset_id"] and sample["run_id"].startswith("run_") and sample["study"] == "studyA"
    assert sample["channel"] == "openems" and sample["fidelity_tier"] == "openems"
    assert isinstance(sample["cost"], float)

    card = res["card"]
    assert card["counts"]["rows"] == res["rows"] and card["counts"]["groups"] == 6
    assert card["filters"]["real_only"] is True and card["filters"]["excluded"]["fake_channel"] == 2
    assert card["filters"]["excluded"]["incomplete"] == 1
    assert card["source_asset_ids"] == sorted(row["asset_id"] for row in all_rows)
    assert any("copied from the records" in note for note in card["notes"])
    assert card["derived"] is True
    # Units as recorded, from the runs' param_units.
    assert {"name": "w_mm", "unit": "mm"} in card["features"]
    assert {"name": "s11_db_max_in_band", "unit": None} in card["labels"]
    # Distribution summaries match the data.
    expected_w = sorted(row["w_mm"] for row in all_rows)
    dist = card["distributions"]["w_mm"]
    assert dist["min"] == pytest.approx(expected_w[0]) and dist["max"] == pytest.approx(expected_w[-1])
    import statistics

    assert dist["median"] == pytest.approx(statistics.median(expected_w))
    assert (out / "dataset_card.json").is_file()
    assert sorted(res["files"]) == ["dataset_card.json", "test.jsonl", "train.jsonl", "val.jsonl"]
    store.close()


def test_split_is_deterministic_for_a_seed(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path)
    first = export_dataset(store, tmp_path / "ds1", template="wilkinson_power_divider", seed=7)
    second = export_dataset(store, tmp_path / "ds2", template="wilkinson_power_divider", seed=7)
    assert first["card"] == second["card"]
    for name in ("train", "val", "test"):
        a = (tmp_path / "ds1" / f"{name}.jsonl").read_bytes()
        b = (tmp_path / "ds2" / f"{name}.jsonl").read_bytes()
        assert a == b, f"{name} split differs between two runs with the same seed"
    store.close()


def test_split_by_study_keeps_whole_studies_together(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path)
    out = tmp_path / "ds_study"
    res = export_dataset(store, out, template="wilkinson_power_divider", split_by="study", seed=3)
    assert res["card"]["counts"]["groups"] == 3
    seen: dict[str, str] = {}
    for name in ("train", "val", "test"):
        split_rows = _read_jsonl(out / f"{name}.jsonl")
        assert all(row["group"].startswith("study") for row in split_rows)
        for group in {row["group"] for row in split_rows}:
            assert group not in seen, f"study {group} landed in two splits"
            seen[group] = name
    assert set(seen) == {"studyA", "studyB", "studyC"}
    # Three groups over three splits: one group each.
    assert sorted(part["groups"] for part in res["splits"].values()) == [1, 1, 1]
    store.close()


def test_whole_runs_can_be_exported_too(tmp_path: Path) -> None:
    """A family whose runs keep several metrics under "outcome" has more to train on than its trials."""
    store = _seed_dataset_store(tmp_path)
    runs = export_dataset(store, tmp_path / "ds_runs", template="wilkinson_power_divider", points="runs", seed=0)
    assert runs["rows"] == 6  # the six real runs; the stand-in run stays out
    assert runs["card"]["points"] == "runs" and "design_runs" in runs["card"]["derived_method"]
    row = _read_jsonl(tmp_path / "ds_runs" / "train.jsonl")[0]
    assert row["run_id"].startswith("run_") and row["s11_db_max_in_band"] < -12 and "point_kind" not in row
    assert row["cost"] == pytest.approx(0.1 * int(row["run_id"][-1]))

    both = export_dataset(store, tmp_path / "ds_both", template="wilkinson_power_divider", points="both", seed=0)
    assert both["rows"] == 17 + 6 and both["card"]["points"] == "both"
    every = [row for name in ("train", "val", "test") for row in _read_jsonl(tmp_path / "ds_both" / f"{name}.jsonl")]
    assert {row["point_kind"] for row in every} == {"trial", "run"}
    # A run and its own trials are one group: they never land in two splits.
    seen: dict[str, str] = {}
    for name in ("train", "val", "test"):
        for group in {row["group"] for row in _read_jsonl(tmp_path / "ds_both" / f"{name}.jsonl")}:
            assert group not in seen
            seen[group] = name

    with pytest.raises(ValueError, match="points must be one of"):
        export_dataset(store, tmp_path / "ds_bad", template="wilkinson_power_divider", points="everything")
    assert not (tmp_path / "ds_bad").exists()
    store.close()


def test_parquet_roundtrip(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    store = _seed_dataset_store(tmp_path)
    out = tmp_path / "ds_parquet"
    res = export_dataset(store, out, template="wilkinson_power_divider", format="parquet", seed=0)
    import pyarrow.parquet as pq

    total = 0
    for name in ("train", "val", "test"):
        table = pq.read_table(out / f"{name}.parquet")
        total += table.num_rows
        assert "w_mm" in table.column_names and "group" in table.column_names
    assert total == res["rows"]
    store.close()


def test_parquet_without_pyarrow_refuses_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _seed_dataset_store(tmp_path)
    import builtins

    real_import = builtins.__import__

    def blocked(name: str, *args, **kwargs):  # noqa: ANN001, ANN002
        if name.startswith("pyarrow"):
            raise ModuleNotFoundError("No module named 'pyarrow'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(RuntimeError, match="pyarrow") as caught:
        export_dataset(store, tmp_path / "ds_noparquet", template="wilkinson_power_divider",
                       format="parquet")
    assert 'pip install -e ".[data]"' in str(caught.value)
    assert "pip install 'design-kb" not in str(caught.value)
    assert not (tmp_path / "ds_noparquet").exists()
    assert not list(tmp_path.glob("*.partial"))
    store.close()


def test_privacy_gate_refuses_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _seed_dataset_store(tmp_path, plant="C:\\Users\\alice\\work\\divider")
    out = tmp_path / "leaky"
    import design_kb.dataset_export as module
    from design_kb.security import scan

    # Imagine a scrubber that misses user folders: the check must stop the export.
    monkeypatch.setattr(module, "clean_and_scan", lambda value: (value, scan(value)))
    with pytest.raises(DatasetRefused) as caught:
        export_dataset(store, out, template="wilkinson_power_divider", seed=0)
    message = str(caught.value)
    assert "user_folder" in message
    assert "alice" not in message and "divider" not in message  # kinds, never the text
    assert not out.exists() and not list(tmp_path.glob("*.partial"))
    store.close()


def test_privacy_gate_scrubs_and_then_writes(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path, plant="C:\\Users\\alice\\work\\divider")
    out = tmp_path / "scrubbed"
    res = export_dataset(store, out, template="wilkinson_power_divider", seed=0)
    assert res["rows"] == 17
    everything = "\n".join(
        (out / name).read_text(encoding="utf-8") for name in res["files"]
    )
    assert "alice" not in everything and "Users" not in everything
    assert "<user>" in everything  # the channel column was scrubbed, the export went out
    store.close()


def test_refuses_existing_folder_and_bad_arguments(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path)
    out = tmp_path / "already"
    out.mkdir()
    with pytest.raises(FileExistsError):
        export_dataset(store, out, template="wilkinson_power_divider")
    with pytest.raises(ValueError, match="format"):
        export_dataset(store, tmp_path / "a", template="wilkinson_power_divider", format="csv")
    with pytest.raises(ValueError, match="split_by"):
        export_dataset(store, tmp_path / "b", template="wilkinson_power_divider", split_by="trial")
    with pytest.raises(ValueError, match="fractions"):
        export_dataset(store, tmp_path / "c", template="wilkinson_power_divider", fractions=(0.5, 0.5, 0.5))
    with pytest.raises(ValueError, match="fractions"):
        export_dataset(store, tmp_path / "d", template="wilkinson_power_divider", fractions=(0.7, 0.2))
    with pytest.raises(ValueError, match="no usable evaluation points"):
        export_dataset(store, tmp_path / "e", template="no_such_family")
    assert not (tmp_path / "e").exists()
    store.close()


def test_real_only_false_includes_stand_in_points(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path)
    out = tmp_path / "with_fake"
    res = export_dataset(store, out, template="wilkinson_power_divider", real_only=False, seed=0)
    assert res["rows"] == 19  # the two stand-in trials join the 17 real ones
    assert res["card"]["filters"]["real_only"] is False
    groups = {row["group"] for name in ("train", "val", "test") for row in _read_jsonl(out / f"{name}.jsonl")}
    assert "run_fake" in groups
    store.close()


def test_publishing_the_folder_waits_out_a_handle_held_on_a_fresh_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a virus scanner or the indexer refuses, for a moment, the rename of a folder that
    was just written. Seen on every full test run while the machine was busy; never on a quiet one."""
    store = _seed_dataset_store(tmp_path)
    real_replace, refusals, sleeps = os.replace, [2], []

    def flaky_replace(src: Path, dst: Path) -> None:
        if str(src).endswith(".partial") and refusals[0] > 0:
            refusals[0] -= 1
            raise PermissionError(13, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(dataset_export.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(dataset_export.os, "replace", flaky_replace)
    res = export_dataset(store, tmp_path / "ds", template="wilkinson_power_divider")
    assert res["rows"] == 17 and (tmp_path / "ds" / "dataset_card.json").is_file()
    # The two refusals were waited out (a real one may add a wait: this machine is busy right now).
    assert sleeps[:2] == [0.2, 0.4] and len(sleeps) < 5 and not (tmp_path / "ds.partial").exists()

    def always_refused(src: Path, dst: Path) -> None:
        raise PermissionError(13, "Access is denied")

    sleeps.clear()
    monkeypatch.setattr(dataset_export.os, "replace", always_refused)
    with pytest.raises(PermissionError):
        export_dataset(store, tmp_path / "ds2", template="wilkinson_power_divider")
    assert sleeps == [0.2, 0.4, pytest.approx(0.6), 0.8, 1.0]  # five waits, then the refusal stands
    assert not (tmp_path / "ds2").exists() and not list(tmp_path.glob("*.partial"))
    store.close()


def test_nda_roots_are_excluded_from_rows_and_units(tmp_path: Path) -> None:
    store = _seed_dataset_store(tmp_path)
    nda_dir = tmp_path / "nda"
    nda_dir.mkdir()
    store.upsert_root("nda_root", "nda_root", str(nda_dir), True, {})
    record = FileRecord(
        path=nda_dir / "secret.json", rel_path="secret.json", name="secret.json", ext="json",
        size=10, mtime_ns=1, content_sha256="s" * 64, root_id="nda_root", root_path=nda_dir,
    )
    fid = store.upsert_file(record)
    store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="design_run", title="nda_run", locator="nda_run",
                fields={
                    "run_id": "nda_run", "template_family": "wilkinson_power_divider",
                    "params": {"w_mm": 0.9}, "param_units": {"secret_unit": "furlong"},
                    "outcome": {"s11_db_max_in_band": -25.0}, "channel": "openems", "fidelity_tier": "openems",
                },
            ),
            AssetDraft(
                kind="eval_point", title="nda_trial", locator="nda_t0",
                fields={
                    "run_id": "nda_run", "template_family": "wilkinson_power_divider",
                    "params": {"w_mm": 0.9}, "metrics": {"s11_db_max_in_band": -25.0},
                    "channel": "openems", "fidelity_tier": "openems",
                },
            ),
        ],
        content_sha256="s" * 64, connector_id="test", connector_version="1",
    )
    store.commit()

    res = export_dataset(store, tmp_path / "no_nda", template="wilkinson_power_divider", points="both", seed=0)
    assert res["rows"] == 17 + 6
    assert res["card"]["filters"]["excluded"]["nda_root"] == 2
    assert res["derived_method"] == dataset_export._DERIVED_METHODS["both"]
    all_rows = [row for name in ("train", "val", "test") for row in _read_jsonl(tmp_path / "no_nda" / f"{name}.jsonl")]
    assert all(row["run_id"] != "nda_run" for row in all_rows)
    assert "furlong" not in json.dumps(res["card"])
    store.close()


def test_scrubbing_before_grouping_never_drops_rewritten_groups(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir()
    store.upsert_root("runs", "runs", str(runs), False, {})
    drafts = []
    for i in range(1, 5):
        drafts.append(AssetDraft(
            kind="design_run", title=f"r{i}", locator=f"r{i}",
            fields={
                "run_id": f"C:\\Users\\alice\\project\\run_{i}",
                "template_family": "wilkinson_power_divider",
                "study": f"alice study {i}",
                "params": {"w_mm": 0.3 + 0.1 * i},
                "outcome": {"s11_db_max_in_band": -12.0 - i},
                "channel": "openems", "fidelity_tier": "openems",
            },
        ))
    _add_file(store, runs, "runs.json", drafts)
    store.commit()

    out = tmp_path / "scrubbed_groups"
    res = export_dataset(store, out, template="wilkinson_power_divider", points="runs", seed=1)
    assert res["rows"] == 4
    written = [row for name in ("train", "val", "test") for row in _read_jsonl(out / f"{name}.jsonl")]
    assert len(written) == 4
    assert sum(part["rows"] for part in res["splits"].values()) == 4
    assert res["derived_method"] == dataset_export._DERIVED_METHODS["runs"]
    assert "alice" not in json.dumps(res["card"]).lower()
    assert "alice" not in "\n".join((out / f).read_text(encoding="utf-8") for f in res["files"]).lower()
    assert all("<user>" in row["group"] for row in written)
    store.close()
