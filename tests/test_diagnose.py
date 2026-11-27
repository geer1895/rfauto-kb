from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.diagnose import diagnose_design
from design_kb.priors import derive_prior_bounds
from design_kb.service import verify_answer_citations
from design_kb.store import Store


def _seed_library(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    root_dir = tmp_path / "repo"
    root_dir.mkdir(exist_ok=True)
    store.upsert_root("repo", "repo", str(root_dir), False, {})

    def _add(rel: str, drafts: list[AssetDraft]) -> None:
        rec = FileRecord(
            path=root_dir / rel,
            rel_path=rel,
            name=Path(rel).name,
            ext=Path(rel).suffix.lstrip("."),
            size=100,
            mtime_ns=1,
            content_sha256=rel.ljust(64, "0")[:64],
            root_id="repo",
            root_path=root_dir,
        )
        fid = store.upsert_file(rec)
        store.replace_assets(
            fid, drafts, content_sha256=rel.ljust(64, "0")[:64], connector_id="test", connector_version="1"
        )

    _add(
        "knowledge/rules.yaml",
        [
            AssetDraft(
                kind="rule",
                title="rule R002 · S11 谐振频率偏高",
                locator="rules.R002",
                text="R002\ndiagnosis\nS11 谐振频率偏高\n检查馈电位置是否过短、变量值是否被意外缩小\nall",
                fields={
                    "id": "R002",
                    "category": "diagnosis",
                    "description": "S11 谐振频率偏高",
                    "formula": "检查馈电位置是否过短、变量值是否被意外缩小",
                    "applicable_models": ["all"],
                },
            ),
            AssetDraft(
                kind="rule",
                title="rule R003 · S21 插损异常大",
                locator="rules.R003",
                text="R003\ndiagnosis\nS21 插损异常大\n检查介质损耗 tan_delta 与导体电导率设置\npifa",
                fields={
                    "id": "R003",
                    "category": "diagnosis",
                    "description": "S21 插损异常大",
                    "formula": "检查介质损耗 tan_delta 与导体电导率设置",
                    "applicable_models": ["pifa"],
                },
            ),
        ],
    )
    _add(
        "knowledge/sensitivity_rankings.yaml",
        [
            AssetDraft(
                kind="sensitivity_ranking",
                title="sensitivity · pifa",
                locator="templates.pifa",
                text="pifa\nresonant_f0_ghz\nfeed_pos_mm\npatch_len_mm",
                fields={
                    "template": "pifa",
                    "method": "central_finite_difference_elasticity",
                    "target_quantity": "resonant_f0_ghz",
                    "ranking": [
                        {"param": "feed_pos_mm", "score": 1.85},
                        {"param": "patch_len_mm", "score": 0.92},
                    ],
                },
            )
        ],
    )
    _add(
        "docs/pifa_guide.md",
        [
            AssetDraft(
                kind="section",
                title="PIFA Tuning",
                locator="s1",
                text="Adjusting feed_pos_mm strongly shifts the 2.4 GHz resonance.",
            )
        ],
    )
    _add(
        "runs/pifa_run/meta.json",
        [
            AssetDraft(
                kind="design_run",
                title="run pifa openems",
                locator="run",
                text="pifa openems 2.4 GHz ro4350b",
                fields={
                    "run_id": "run_pifa_1",
                    "template_family": "pifa",
                    "fidelity_tier": "openems",
                    "channel": "openems",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "ro4350b",
                    "cost": 0.2,
                    "bounds": {"feed_pos_mm": {"low": 1.0, "high": 12.0}, "patch_len_mm": {"low": 10.0, "high": 25.0}},
                },
            ),
            *[
                AssetDraft(
                    kind="eval_point",
                    title=f"trial {idx}",
                    locator=f"trial {idx}",
                    text=f"pifa trial {idx} cost={cost}",
                    fields={
                        "run_id": "run_pifa_1",
                        "template_family": "pifa",
                        "fidelity_tier": "openems",
                        "channel": "openems",
                        "band_ghz": [2.3, 2.5],
                        "substrate": "ro4350b",
                        "trial_number": idx,
                        "cost": cost,
                        "params": {"feed_pos_mm": feed_v, "patch_len_mm": patch_v},
                        "metrics": {"s11_db_max_in_band": -20.0 + cost},
                    },
                )
                for idx, (cost, feed_v, patch_v) in enumerate(
                    [
                        (0.1, 4.8, 17.9),
                        (0.2, 5.0, 18.0),
                        (0.3, 5.1, 18.1),
                        (0.4, 5.2, 18.2),
                        (0.5, 5.3, 18.3),
                        (0.6, 5.4, 18.4),
                        (0.8, 11.5, 24.5),  # outlier pulled down by IQR
                    ],
                    start=1,
                )
            ],
        ],
    )
    store.commit()
    return store


def test_iqr_bounds_resist_outliers_compared_with_minmax() -> None:
    points = [
        {"asset_id": f"a{i}", "run_id": "r1", "cost": float(i), "params": {"x": v}, "metrics": {}}
        for i, v in enumerate([4.8, 5.0, 5.1, 5.2, 5.3, 5.4, 11.5], start=1)
    ]
    pack = {"recorded_bounds": {"x": {"low": 1.0, "high": 12.0}}, "points": points}
    minmax = derive_prior_bounds(pack, method="minmax", exclude_target_le=None)
    iqr = derive_prior_bounds(pack, method="iqr", exclude_target_le=None)
    assert iqr["method"] == "iqr" and minmax["method"] == "minmax"
    assert iqr["bounds"]["x"]["high"] < 7.0
    assert minmax["bounds"]["x"]["high"] > 11.0


def test_diagnose_design_unifies_rules_sensitivity_iqr_bounds_and_verify(tmp_path: Path) -> None:
    store = _seed_library(tmp_path)
    rep = diagnose_design(store, query="2.4GHz pifa S11 谐振偏高")
    assert rep["facets"]["template_family"] == "pifa"
    assert any(r["id"] == "R002" for r in rep["rules"])
    assert rep["sensitivities"][0]["template"] == "pifa"
    assert rep["sensitivities"][0]["ranking"][0]["param"] == "feed_pos_mm"
    assert rep["bounds_meta"]["method"] == "iqr"
    assert rep["recommended_bounds"]["feed_pos_mm"]["high"] < 7.0
    ver = verify_answer_citations(store, rep["citations"])
    assert ver["total"] >= 3 and ver["failed"] == 0

    # Template without sensitivity ranking must note its absence instead of guessing
    no_sens = diagnose_design(store, template_family="unknown_coupler", symptom="S11 谐振偏高")
    assert no_sens["sensitivities"] == []
    assert any("no sensitivity_ranking recorded" in n for n in no_sens["notes"])
    store.close()

    runner = CliRunner()
    res = runner.invoke(
        app, ["--home", str(tmp_path), "diagnose", "2.4GHz pifa S11 谐振偏高", "--verify", "--json"]
    )
    assert res.exit_code == 0, res.stdout + res.stderr
    payload = json.loads(res.stdout)
    assert payload["verification"]["failed"] == 0 and payload["verification"]["verified"] >= 3
