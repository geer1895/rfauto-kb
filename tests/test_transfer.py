from __future__ import annotations

import math
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.store import Store
from design_kb.transfer import (
    compute_rgpe_weights,
    match_source_tasks,
    suggest_scaled_bounds,
)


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


def _seed_transfer_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})

    templates = [
        AssetDraft(
            kind="template", title="template wilkinson 2.4", locator="template:wilkinson",
            text="wilkinson_power_divider template",
            fields={
                "template": "wilkinson_power_divider", "f0_ghz": 2.4, "n_ports": 3,
                "topology": "wilkinson", "params": ["arm_len_mm", "series_w_mm", "shunt_w_mm"],
                "substrate": {"er": 4.4, "h_mm": 0.508},
            },
        ),
        AssetDraft(
            kind="template", title="template branchline 5.8", locator="template:branchline",
            text="branchline_coupler template",
            fields={
                "template": "branchline_coupler", "f0_ghz": 5.8, "n_ports": 4,
                "topology": "branchline", "params": ["line_len_mm", "line_w_mm"],
                "substrate": {"er": 3.0, "h_mm": 0.254},
            },
        ),
    ]
    _add_file(store, runs, "templates.json", templates)

    run_rows = [
        # run_id, family, band, substrate, params, outcome s11, cost, tier
        ("run_w1", "wilkinson_power_divider", [2.3, 2.5], "ro4350b",
         {"arm_len_mm": 18.0, "series_w_mm": 0.36}, -15.0, 0.2, "openems"),
        ("run_w2", "wilkinson_power_divider", [5.7, 5.9], "ro4350b",
         {"arm_len_mm": 7.5, "series_w_mm": 0.55}, -14.0, 0.3, "openems"),
        ("run_w3", "wilkinson_power_divider", None, "ro4350b",
         {"arm_len_mm": 25.0, "series_w_mm": 0.3}, -10.0, 0.5, "openems"),
        ("run_b1", "branchline_coupler", [5.7, 5.9], "ro3003",
         {"line_len_mm": 12.0, "line_w_mm": 0.8}, -18.0, 0.1, "hfss"),
        ("run_wfake", "wilkinson_power_divider", [2.3, 2.5], "ro4350b",
         {"arm_len_mm": 100.0, "series_w_mm": 1.0}, -40.0, 0.01, "fake"),
    ]
    drafts = []
    for run_id, family, band, substrate, params, s11, cost, tier in run_rows:
        fields: dict = {
            "run_id": run_id,
            "template_family": family,
            "substrate": substrate,
            "params": params,
            "param_units": {name: "mm" for name in params},
            "outcome": {"s11_db_max_in_band": s11},
            "cost": cost,
            "fidelity_tier": tier,
            "channel": tier,
            "real_solver": tier != "fake",
            "verdict": "pass" if s11 <= -15 else "fail",
        }
        if band is not None:
            fields["band_ghz"] = band
            fields["freq_range_ghz"] = [band[0] - 0.8, band[1] + 0.8]
        drafts.append(AssetDraft(kind="design_run", title=f"run {run_id}", locator=run_id, fields=fields))
    _add_file(store, runs, "runs.json", drafts)

    trials: list[AssetDraft] = []
    for i, cost in enumerate([10.0, 20.0, 30.0, 40.0]):
        trials.append(AssetDraft(
            kind="eval_point", title=f"run_w1 trial {i}", locator=f"w1_{i}",
            fields={
                "run_id": "run_w1", "template_family": "wilkinson_power_divider",
                "study": "study_w1", "campaign": "", "channel": "openems",
                "fidelity_tier": "openems", "trial_number": i, "point_kind": "trial",
                "cost": cost, "params": {"arm_len_mm": 18.0 + i, "series_w_mm": 0.36},
                "metrics": {"s11_db_max_in_band": -10.0 - i},
            },
        ))
    for i, cost in enumerate([35.0, 25.0, 15.0, 5.0]):
        trials.append(AssetDraft(
            kind="eval_point", title=f"run_w2 trial {i}", locator=f"w2_{i}",
            fields={
                "run_id": "run_w2", "template_family": "wilkinson_power_divider",
                "study": "study_w2", "campaign": "", "channel": "openems",
                "fidelity_tier": "openems", "trial_number": i, "point_kind": "trial",
                "cost": cost, "params": {"arm_len_mm": 7.0 + i, "series_w_mm": 0.55},
                "metrics": {"s11_db_max_in_band": -12.0 - i},
            },
        ))
    _add_file(store, runs, "trials.json", trials)
    store.commit()
    return store


def test_match_source_tasks_ranking(tmp_path: Path) -> None:
    store = _seed_transfer_store(tmp_path)
    res = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=[5.7, 5.9], top_k=10)
    order = [item["run_id"] for item in res]
    # Same family first, then band distance (w2 sits at 5.8, w1 at 2.4, w3 states no band),
    # other families last; the stand-in channel stays out.
    assert order == ["run_w2", "run_w1", "run_w3", "run_b1"]
    assert not any(item["fidelity_tier"] == "fake" for item in res)
    by_run = {item["run_id"]: item for item in res}
    assert by_run["run_w2"]["distances"]["template"] == 0.0
    assert by_run["run_w2"]["distances"]["band_center_ghz"] == 0.0
    assert by_run["run_w1"]["distances"]["band_center_ghz"] == pytest.approx(3.4)
    assert by_run["run_w3"]["distances"]["band_center_ghz"] is None
    assert by_run["run_b1"]["distances"]["template"] == 1.0
    # Each candidate states the template asset its substrate constants rest on.
    assert by_run["run_w2"]["template_asset_id"] and by_run["run_w2"]["substrate_er"] == 4.4
    assert by_run["run_w2"]["substrate_h_mm"] == 0.508
    assert by_run["run_b1"]["substrate_er"] == 3.0
    # The per-run evaluation points ride along for the weighting step.
    assert by_run["run_w1"]["n_points"] == 4 and len(by_run["run_w1"]["points"]) == 4
    assert all(pt["asset_id"] for pt in by_run["run_w1"]["points"])
    assert by_run["run_b1"]["n_points"] == 0
    store.close()


def test_match_source_tasks_substrate_distances(tmp_path: Path) -> None:
    store = _seed_transfer_store(tmp_path)
    res = match_source_tasks(
        store, template="wilkinson_power_divider", band_ghz=[5.7, 5.9], substrate="ro4350b", top_k=10,
    )
    by_run = {item["run_id"]: item for item in res}
    assert by_run["run_w2"]["distances"]["substrate"] == 0.0
    assert by_run["run_w2"]["distances"]["substrate_name_match"] is True
    # branchline runs on ro3003: er 3.0 against the target family's recorded 4.4
    assert by_run["run_b1"]["distances"]["substrate_name_match"] is False
    assert by_run["run_b1"]["distances"]["er_relative"] == pytest.approx(abs(3.0 - 4.4) / 4.4, rel=1e-6)

    # An explicitly given substrate record skips the name lookup.
    direct = match_source_tasks(
        store, template="branchline_coupler", substrate={"er": 3.0, "h_mm": 0.254}, top_k=10,
    )
    by_family = {item["template_family"]: item["distances"] for item in direct}
    assert by_family["branchline_coupler"]["er_relative"] == 0.0
    assert by_family["branchline_coupler"]["h_relative"] == 0.0
    assert by_family["wilkinson_power_divider"]["er_relative"] == pytest.approx(1.4 / 3.0, rel=1e-6)
    store.close()


def test_match_source_tasks_fake_channel(tmp_path: Path) -> None:
    store = _seed_transfer_store(tmp_path)
    res = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=2.4, top_k=50)
    assert "run_wfake" not in [item["run_id"] for item in res]
    with_fake = match_source_tasks(
        store, template="wilkinson_power_divider", band_ghz=2.4, top_k=50, allow_fake=True,
    )
    assert "run_wfake" in [item["run_id"] for item in with_fake]
    store.close()


def test_rgpe_weights_identical_beats_reversed_and_sums_to_one() -> None:
    # The target's cost falls as the arm grows. Sources have enough spread that the
    # 3-nearest neighbourhoods differ per target trial.
    target = [
        {"params": {"arm_len_mm": x}, "cost": v}
        for x, v in zip([12.0, 55.0, 105.0], [30.0, 20.0, 10.0], strict=True)
    ]
    agreeing = {
        "asset_id": "src_agree",
        "points": [
            {"params": {"arm_len_mm": x}, "cost": v}
            for x, v in zip([10.0, 20.0, 80.0, 90.0, 100.0], [30.0, 29.0, 21.0, 20.0, 19.0], strict=True)
        ],  # the source's landscape improves the same way the target's trials did
    }
    reversed_src = {
        "asset_id": "src_reversed",
        "points": [
            {"params": {"arm_len_mm": x}, "cost": v}
            for x, v in zip([10.0, 20.0, 80.0, 90.0, 100.0], [0.0, 1.0, 9.0, 10.0, 11.0], strict=True)
        ],  # exactly opposite
    }
    res = compute_rgpe_weights(target, [agreeing, reversed_src], gamma=20.0)
    assert res["derived"] is True and "rgpe" in res["derived_method"]
    assert res["metric_key"] == "cost" and res["minimize"] is True
    assert res["losses"]["src_agree"] == 0.0 and res["losses"]["src_reversed"] == 1.0
    assert abs(sum(res["weights"].values()) - 1.0) < 1e-3
    assert res["weights"]["src_agree"] > res["weights"]["src_reversed"]
    assert res["weights"]["src_agree"] == pytest.approx(1.0, abs=1e-3)
    assert "Kendall-tau" in res["loss_definition"]
    assert res["source_predictions"]["src_agree"]["how"].startswith("mean of the 3 nearest")


def test_rgpe_weights_with_metrics_and_gamma(tmp_path: Path) -> None:
    target = [
        {"params": {"arm_len_mm": x}, "metrics": {"s11_db_max_in_band": v}}
        for x, v in zip([12.0, 55.0, 105.0], [-20.0, -25.0, -30.0], strict=True)
    ]
    good = {
        "asset_id": "good",
        "points": [
            {"params": {"arm_len_mm": x}, "metrics": {"s11_db_max_in_band": v}}
            for x, v in zip([10.0, 20.0, 80.0, 90.0, 100.0], [-21.0, -22.0, -30.0, -31.0, -32.0],
                            strict=True)
        ],
    }
    flat = {
        "asset_id": "flat",
        "points": [
            {"params": {"arm_len_mm": x}, "metrics": {"s11_db_max_in_band": -12.0}}
            for x in (10.0, 20.0, 80.0, 90.0, 100.0)
        ],  # predicts the same value everywhere: every pair is a coin flip, loss 0.5
    }
    res = compute_rgpe_weights(target, [good, flat], gamma=10.0)
    assert res["metric_key"] == "s11_db_max_in_band"
    assert res["losses"]["good"] == 0.0 and res["losses"]["flat"] == 0.5
    assert res["weights"]["good"] > res["weights"]["flat"]
    assert abs(sum(res["weights"].values()) - 1.0) < 1e-3

    # gamma = 0 forgets the losses: both sources get the same weight.
    equal = compute_rgpe_weights(target, [good, flat], gamma=0.0)
    assert equal["weights"]["good"] == equal["weights"]["flat"] == 0.5

    with pytest.raises(ValueError, match="gamma"):
        compute_rgpe_weights(target, [good], gamma=-1.0)
    # No common value anywhere: the refusal to invent one is stated, weights stay empty.
    empty = compute_rgpe_weights(
        [{"params": {"a": 1}, "metrics": {"only_target": 1.0}}], [good], gamma=1.0,
    )
    assert empty["weights"] == {} and any("metric_key" in note for note in empty["notes"])


def test_rgpe_weights_degenerate_cases() -> None:
    target = [{"params": {"arm_len_mm": 18.0}, "cost": 5.0}]  # one trial: no pair to compare
    good = {"asset_id": "g", "points": [{"params": {"arm_len_mm": 18.0}, "cost": 1.0}]}
    other = {"asset_id": "h", "points": [{"params": {"arm_len_mm": 18.5}, "cost": 2.0}]}
    res = compute_rgpe_weights(target, [good, other], gamma=5.0)
    assert res["weights"] == {"g": 0.5, "h": 0.5}
    assert any("Fewer than two" in note for note in res["notes"])

    no_points = {"asset_id": "empty", "points": []}
    res2 = compute_rgpe_weights(
        [{"params": {"arm_len_mm": 18.0}, "cost": 1.0}, {"params": {"arm_len_mm": 19.0}, "cost": 2.0}],
        [good, no_points],
        gamma=5.0,
    )
    assert res2["weights"] == {"g": 1.0}
    assert res2["excluded_sources"] == [{"source": "empty", "reason": "no point records 'cost'"}]


def test_rgpe_weights_uses_matched_source_tasks(tmp_path: Path) -> None:
    store = _seed_transfer_store(tmp_path)
    sources = match_source_tasks(store, template="wilkinson_power_divider", band_ghz=[2.3, 2.5], top_k=2)
    target = [
        {"params": {"arm_len_mm": 18.5 + i}, "cost": 25.0 - 10.0 * i} for i in range(3)
    ]  # cost falls as the arm grows, like run_w1's own trials do
    res = compute_rgpe_weights(target, sources, gamma=15.0)
    assert set(res["weights"]) == {item["asset_id"] for item in sources}
    assert abs(sum(res["weights"].values()) - 1.0) < 1e-3
    # run_w1's trials (cost rising with arm) clash with the target's direction; run_w2's agree.
    by_run = {item["run_id"]: item for item in sources}
    assert res["losses"][by_run["run_w2"]["asset_id"]] < res["losses"][by_run["run_w1"]["asset_id"]]
    assert res["weights"][by_run["run_w2"]["asset_id"]] > res["weights"][by_run["run_w1"]["asset_id"]]
    store.close()


def _seed_scaling_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})
    _add_file(store, runs, "template.json", [AssetDraft(
        kind="template", title="template wilkinson 2.4", locator="root", text="wilkinson template",
        fields={
            "template": "wilkinson_power_divider", "f0_ghz": 2.4,
            "substrate": {"er": 4.4, "h_mm": 0.508},
            "params": ["arm_len_mm", "series_w_mm"],
        },
    )])
    rows = [
        ("run_a", {"arm_len_mm": 18.0, "series_w_mm": 0.36, "sub_h_mm": 0.508, "coupling_deg": 90.0}, "openems"),
        ("run_b", {"arm_len_mm": 19.0, "series_w_mm": 0.38, "sub_h_mm": 0.508, "coupling_deg": 90.0}, "openems"),
        ("run_fake", {"arm_len_mm": 200.0, "series_w_mm": 0.9}, "fake"),
    ]
    drafts = []
    for run_id, params, tier in rows:
        drafts.append(AssetDraft(
            kind="design_run", title=f"run {run_id}", locator=run_id,
            fields={
                "run_id": run_id, "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5], "freq_range_ghz": [1.5, 3.5], "substrate": "ro4350b",
                "params": params, "param_units": {"arm_len_mm": "mm", "series_w_mm": "mm"},
                "outcome": {"s11_db_max_in_band": -15.0}, "cost": 0.2,
                "fidelity_tier": tier, "channel": tier,
            },
        ))
    _add_file(store, runs, "runs.json", drafts)
    store.commit()
    return store


def test_scaling_band_change_on_same_substrate(tmp_path: Path) -> None:
    store = _seed_scaling_store(tmp_path)
    res = suggest_scaled_bounds(store, "wilkinson_power_divider", target_band_ghz=[5.7, 5.9])
    assert res["derived"] is True and res["cross_task_transfer"] is True
    assert res["derived_method"] == "first_order_guided_wavelength_scaling"
    assert res["f_target_ghz"] == pytest.approx(5.8)
    assert res["substrate"]["change_requested"] is False

    factor = 2.4 / 5.8  # same substrate: the permittivity term cancels exactly
    arm = res["scaled_params"]["arm_len_mm"]
    assert arm["scaled"] is True and arm["n_sources"] == 2
    assert arm["scale_factor"]["median"] == pytest.approx(factor, rel=1e-6)
    assert arm["source_range"] == {"low": 18.0, "high": 19.0}
    assert arm["suggested_range"]["low"] == pytest.approx(round(18.0 * factor, 6), abs=1e-6)
    assert arm["suggested_range"]["high"] == pytest.approx(round(19.0 * factor, 6), abs=1e-6)
    series = res["scaled_params"]["series_w_mm"]
    assert series["scaled"] is False
    assert series["scaling_policy"] == "unchanged_first_order"
    assert "series_w_mm" in res["unscaled_params"]
    assert "unchanged_first_order" in res["unscaled_params"]["series_w_mm"]
    # Thickness and non-length parameters are named as unscaled, with the reason.
    assert "sub_h_mm" in res["unscaled_params"] and "thick" in res["unscaled_params"]["sub_h_mm"]
    assert "coupling_deg" in res["unscaled_params"] and "not a recorded length" in res["unscaled_params"]["coupling_deg"]
    assert "arm_len_mm" not in res["unscaled_params"]
    # The stand-in channel never contributes by default.
    assert res["n_sources"] == 2 and res["source_asset_ids"]
    # The mandatory warning and the constants of the formula are always present.
    assert any("solver" in warning for warning in res["warnings"])
    assert res["constants"]["formula"].startswith("d_target = d_source")
    store.close()


def test_scaling_higher_permittivity_shrinks_by_sqrt_ratio(tmp_path: Path) -> None:
    store = _seed_scaling_store(tmp_path)
    res = suggest_scaled_bounds(
        store, "wilkinson_power_divider", target_band_ghz=[5.7, 5.9],
        target_substrate={"er": 9.9, "h_mm": 0.254},
    )
    expected = (2.4 / 5.8) * math.sqrt(4.4 / 9.9)
    arm = res["scaled_params"]["arm_len_mm"]
    assert arm["scaled"] is True
    assert arm["scale_factor"]["median"] == pytest.approx(expected, rel=1e-6)
    assert arm["suggested_range"]["high"] == pytest.approx(round(19.0 * expected, 6), abs=1e-6)
    assert res["substrate"]["target"]["er_known"] is True and res["substrate"]["target"]["h_known"] is True
    assert res["substrate"]["source_family"]["er"] == 4.4
    store.close()


def test_scaling_substrate_by_name_uses_template_record(tmp_path: Path) -> None:
    store = _seed_scaling_store(tmp_path)
    # ro4350b is named on the runs; er and h come from the family's template asset.
    # Target band equals the sources' recorded centre band: the whole factor is 1.
    res = suggest_scaled_bounds(
        store, "wilkinson_power_divider", target_band_ghz=2.4, target_substrate="ro4350b",
    )
    arm = res["scaled_params"]["arm_len_mm"]
    assert arm["scale_factor"]["median"] == pytest.approx(1.0, rel=1e-9)
    assert res["substrate"]["target"]["er"] == 4.4 and res["substrate"]["target"]["h_mm"] == 0.508
    assert res["substrate"]["target"]["via_asset_ids"]
    store.close()


def test_scaling_unknown_substrate_leaves_dimensions_unscaled(tmp_path: Path) -> None:
    store = _seed_scaling_store(tmp_path)
    res = suggest_scaled_bounds(
        store, "wilkinson_power_divider", target_band_ghz=[5.7, 5.9],
        target_substrate="unobtanium_9",
    )
    assert res["substrate"]["target"]["er_known"] is False
    arm = res["scaled_params"]["arm_len_mm"]
    assert arm["scaled"] is False and arm["suggested_range"] is None
    assert "er" in arm["reason"]
    assert any("not a full-wave result" in warning for warning in res["warnings"])
    # The metadata survives even when nothing could be scaled.
    assert res["derived"] is True and res["cross_task_transfer"] is True
    assert res["derived_method"] == "first_order_guided_wavelength_scaling"

    missing_h = suggest_scaled_bounds(
        store, "wilkinson_power_divider", target_band_ghz=[5.7, 5.9],
        target_substrate={"er": 9.9},
    )
    assert missing_h["substrate"]["target"]["h_known"] is False
    assert missing_h["scaled_params"]["arm_len_mm"]["scaled"] is False
    assert "h_mm" in missing_h["scaled_params"]["arm_len_mm"]["reason"]
    store.close()


def test_scaling_real_only_and_missing_band(tmp_path: Path) -> None:
    store = _seed_scaling_store(tmp_path)
    with_fake = suggest_scaled_bounds(
        store, "wilkinson_power_divider", target_band_ghz=[5.7, 5.9], real_only=False,
    )
    arm = with_fake["scaled_params"]["arm_len_mm"]
    # The fake run's 200 mm arm drags the suggested range up; that is what allowing it means.
    assert arm["n_sources"] == 3
    assert arm["suggested_range"]["high"] == pytest.approx(round(200.0 * 2.4 / 5.8, 6), abs=1e-6)

    empty = Store.open(tmp_path / "other.sqlite3")
    empty_runs = tmp_path / "empty"
    empty_runs.mkdir(exist_ok=True)
    empty.upsert_root("runs", "runs", str(empty_runs), False, {})
    _add_file(empty, empty_runs, "t.json", [AssetDraft(
        kind="template", title="t", locator="root", text="t",
        fields={"template": "no_run_family", "substrate": {"er": 2.2, "h_mm": 0.5}},
    )])
    with pytest.raises(ValueError, match="no recorded design points"):
        suggest_scaled_bounds(empty, "no_run_family", target_band_ghz=[5.7, 5.9])
    with pytest.raises(ValueError, match="target_band_ghz"):
        suggest_scaled_bounds(store, "wilkinson_power_divider", target_band_ghz=None)
    empty.close()
    store.close()


def test_scaling_sources_without_band_are_counted(tmp_path: Path) -> None:
    store = _seed_transfer_store(tmp_path)
    res = suggest_scaled_bounds(store, "wilkinson_power_divider", target_band_ghz=5.8)
    # run_w3 records no band: it is counted, not silently dropped.
    assert res["n_sources_without_band"] == 1
    assert res["n_sources"] == 3 and res["n_sources_used"] == 2
    arm = res["scaled_params"]["arm_len_mm"]
    assert arm["n_sources"] == 2
    store.close()


def test_the_substrate_table_round_trips_through_the_configuration(tmp_path: Path) -> None:
    from design_kb.config import LibraryConfig

    config = LibraryConfig(home=tmp_path)
    assert config.substrates == {}  # nothing attested, nothing written
    config.save()
    assert "[substrates" not in config.path.read_text(encoding="utf-8")
    config.substrates["ro4350b"] = {"er": 3.66}
    config.substrates["fr4_h1.6"] = {"er": 4.4, "h_mm": 1.6}
    config.save()
    loaded = LibraryConfig.load(tmp_path)
    assert loaded.substrates == {"ro4350b": {"er": 3.66}, "fr4_h1.6": {"er": 4.4, "h_mm": 1.6}}
    (tmp_path / "dkb.toml").write_text(
        '[substrates."x"]\ner = "not a number"\n\n[substrates."y"]\nh_mm = 0.5\n\n[substrates.z]\ner = 2.2\n',
        encoding="utf-8")
    assert LibraryConfig.load(tmp_path).substrates == {"y": {"h_mm": 0.5}, "z": {"er": 2.2}}


def test_module_docstring_states_scaling_scope() -> None:
    import design_kb.transfer as module

    doc = module.__doc__ or ""
    assert "lambda_g" in doc and "first order" in doc
    assert "substrate thickness" in doc and "metal thickness" in doc


def _seed_named_substrates(tmp_path: Path) -> Store:
    """Runs that record their laminate only by name, on a template that states no constants: the
    shape a real library has."""
    store = Store.open(tmp_path / "named.sqlite3")
    runs = tmp_path / "named"
    runs.mkdir()
    store.upsert_root("runs", "runs", str(runs), False, {})
    _add_file(store, runs, "template.json", [AssetDraft(
        kind="template", title="template coupler", locator="root", text="coupler template",
        fields={"template": "branchline_coupler", "params": ["arm_len_mm"]},
    )])
    rows = [("n1", "ro4350b_h0.508", 18.0), ("n2", "ro4350b_h0.508", 19.0), ("n3", "fr4_h1.6", 16.0)]
    _add_file(store, runs, "runs.json", [AssetDraft(
        kind="design_run", title=f"run {run_id}", locator=run_id,
        fields={"run_id": run_id, "template_family": "branchline_coupler", "band_ghz": [2.3, 2.5],
                "substrate": name, "params": {"arm_len_mm": length}, "outcome": {"s11_db_max_in_band": -15.0},
                "fidelity_tier": "openems", "channel": "openems"},
    ) for run_id, name, length in rows])
    store.commit()
    return store


def test_substrate_numbers_come_from_the_users_table_then_the_record() -> None:
    from design_kb.transfer import substrate_numbers

    table = {"ro4350b": {"er": 3.66}}
    # One entry serves every thickness: matched by the name without its thickness suffix.
    info = substrate_numbers("ro4350b_h0.508", None, table)
    assert info == {
        "name": "ro4350b_h0.508", "er": 3.66, "h_mm": 0.508,
        "how": ["from the library configuration [substrates], matched by its name without the thickness suffix",
                "h_mm parsed from the recorded name"],
    }
    # The table comes before the template, and a template that names another laminate is not used.
    other = substrate_numbers("ro4350b_h0.76", {"name": "fr4", "er": 4.4, "h_mm": 1.6}, table)
    assert other["er"] == 3.66 and other["h_mm"] == 0.76
    assert not any("template" in line for line in other["how"])
    assert substrate_numbers("fr4_h1.6", {"name": "fr4", "er": 4.4, "h_mm": 1.6}, None)["er"] == 4.4
    # A template that states constants for the whole family stands in where a design names nothing ...
    bare = substrate_numbers(None, {"name": None, "er": 4.4, "h_mm": 0.508}, None)
    assert bare["er"] == 4.4 and bare["h_mm"] == 0.508 and bare["name"] is None
    # ... and nobody invents a number that was never stated.
    unknown = substrate_numbers("unobtanium", None, None)
    assert unknown == {"name": "unobtanium", "er": None, "h_mm": None, "how": []}
    assert substrate_numbers({"name": "ro4350b", "er": 3.66})["how"] == ["er recorded with the design"]


def test_scaling_uses_the_numbers_a_person_attested_per_recorded_substrate(tmp_path: Path) -> None:
    from design_kb.transfer import match_source_tasks

    store = _seed_named_substrates(tmp_path)
    target = {"er": 2.2, "h_mm": 0.508}

    # Nobody attested the permittivities: the thicknesses are read off the names, nothing is scaled, and it says why.
    blind = suggest_scaled_bounds(store, "branchline_coupler", target_band_ghz=[5.7, 5.9], target_substrate=target)
    recorded = blind["substrate"]["source_family"]["recorded"]
    assert set(recorded) == {"ro4350b_h0.508", "fr4_h1.6"}
    assert recorded["ro4350b_h0.508"]["h_mm"] == 0.508 and recorded["ro4350b_h0.508"]["er"] is None
    arm = blind["scaled_params"]["arm_len_mm"]
    assert arm["scaled"] is False
    assert "source er of substrate 'ro4350b_h0.508' is unknown, so its 2 source(s) are left unscaled" in arm["reason"]
    assert "source er of substrate 'fr4_h1.6' is unknown, so its 1 source(s)" in arm["reason"]
    assert any("Nothing was scaled" in warning for warning in blind["warnings"])

    # With the laminate attested, the two sources on it are scaled; the one on the other laminate still is not.
    attested = {"ro4350b": {"er": 3.66}}
    res = suggest_scaled_bounds(store, "branchline_coupler", target_band_ghz=[5.7, 5.9], target_substrate=target,
                                substrates=attested)
    arm = res["scaled_params"]["arm_len_mm"]
    factor = (2.4 * math.sqrt(3.66)) / (5.8 * math.sqrt(2.2))
    assert arm["scaled"] is True and arm["n_sources"] == 2
    assert arm["scale_factor"]["median"] == pytest.approx(round(factor, 6))
    assert arm["suggested_range"] == {"low": round(18.0 * factor, 6), "high": round(19.0 * factor, 6)}
    assert res["n_sources_used"] == 2 and res["derived"] is True and res["cross_task_transfer"] is True
    shown = res["substrate"]["source_family"]["recorded"]["ro4350b_h0.508"]
    assert shown["er"] == 3.66 and shown["n_sources"] == 2 and "h_mm parsed from the recorded name" in shown["how"]
    assert any("Some sources were left unscaled" in warning for warning in res["warnings"])
    assert any("fr4_h1.6" in warning for warning in res["warnings"])

    # Source matching states the same numbers, and where they came from.
    by_run = {source["run_id"]: source for source in match_source_tasks(
        store, template="branchline_coupler", band_ghz=[5.7, 5.9], substrate=target, top_k=5, substrates=attested)}
    assert by_run["n1"]["substrate_er"] == 3.66 and by_run["n1"]["substrate_h_mm"] == 0.508
    assert any("[substrates]" in line for line in by_run["n1"]["substrate_how"])
    assert by_run["n3"]["substrate_er"] is None and by_run["n3"]["substrate_h_mm"] == 1.6

    # A target named like a record is looked up in the table too.
    by_name = suggest_scaled_bounds(store, "branchline_coupler", target_band_ghz=[5.7, 5.9],
                                    target_substrate="ro4350b_h0.76", substrates=attested)
    assert by_name["substrate"]["target"]["er"] == 3.66 and by_name["substrate"]["target"]["h_mm"] == 0.76
    assert by_name["scaled_params"]["arm_len_mm"]["scale_factor"]["median"] == pytest.approx(
        round(2.4 / 5.8, 6))  # the same laminate: only the band moves
    store.close()
