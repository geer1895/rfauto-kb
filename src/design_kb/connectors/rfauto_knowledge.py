"""rfauto's structured knowledge: sensitivity rankings, verified designs, rules,
templates and recipes.

These files are already structured, so the job is to cut them at their natural
boundaries (one template, one design, one rule) and copy the values as written.

Two things are kept deliberately:

- A verdict is stored only where a verdict is written down. The verified-design
  ledger says ``PASS`` for its entries; a template or a recipe says nothing and
  gets ``not_recorded``.
- The solver channel travels with every number. The ledger itself warns that a
  pass on the stand-in channel validates the pipeline, not the physics, so each
  entry carries its channel and the resulting fidelity tier.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_fields
from .rfauto_common import fidelity_tier, redact, yaml_depth_error

_MAX_BYTES = 2 << 20  # parsing YAML in pure Python costs about a second per megabyte


class RfautoKnowledgeConnector:
    id = "rfauto_knowledge"
    version = "3"
    extensions = ("yaml", "yml", "json")

    def accepts(self, path: Path) -> bool:
        """Only the files whose shape this connector understands."""
        try:
            if Path(path).stat().st_size > _MAX_BYTES:
                return False
        except OSError:
            return False
        data, error = _load(Path(path))
        return error is None and _shape(data, Path(path).name) is not None

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        data, error = _load(ctx.file.path)
        if error:
            raise ValueError(f"cannot read {ctx.file.name}: {error}")
        shape = _shape(data, ctx.file.name)
        if shape is None:
            return []
        common = {"source_file": ctx.file.rel_path.rsplit("#", 1)[-1]}
        if shape == "sensitivity":
            return _sensitivity(ctx, data, common)
        if shape == "verified_designs":
            return _verified_designs(ctx, data, common)
        if shape == "rules":
            return _rules(ctx, data, common)
        if shape == "template":
            return [_template(ctx, data, common)]
        return [_recipe(ctx, data, common)]


# ----------------------------------------------------------------------- shapes
def _load(path: Path) -> tuple[Any, str | None]:
    """Parse a small YAML or JSON file without unsafe global mutable caches."""
    try:
        from ..textutil import read_text_auto

        text = read_text_auto(path)
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        if path.suffix.lower() == ".json":
            return json.loads(text), None
        deep = yaml_depth_error(text)
        return (None, deep) if deep else (yaml.safe_load(text), None)
    except (ValueError, RecursionError, yaml.YAMLError) as exc:  # YAMLError is not a ValueError
        return None, f"{type(exc).__name__}: {exc}"


_RULE_KEYS = frozenset({"applicable_models", "category", "formula", "hint", "severity"})
_RECIPE_MARKERS = frozenset({"objectives", "optimization", "setup", "study", "export", "ops", "recipe_version"})


def _shape(data: Any, name: str) -> str | None:
    if not isinstance(data, dict):
        return None
    templates = data.get("templates")
    if isinstance(templates, dict) and any(
        isinstance(entry, dict)
        and isinstance(entry.get("ranking"), list)
        and (
            "target_quantity" in entry
            or "method" in entry
            or "n_samples" in entry
            or "source_run" in entry
            or str(data.get("schema", "")).startswith("sensitivity")
        )
        for entry in templates.values()
    ):
        return "sensitivity"
    if isinstance(data.get("entries"), list) and "channel_vocab" in data:
        return "verified_designs"
    rules = data.get("rules")
    if isinstance(rules, list) and any(
        isinstance(rule, dict) and "id" in rule and bool(_RULE_KEYS & rule.keys())
        for rule in rules
    ):
        return "rules"
    if name.lower() == "meta.yaml" and "template" in data and ("nominal_params" in data or "params" in data):
        return "template"
    if "model" in data and isinstance(data.get("model"), str):
        hits = sum(1 for key in _RECIPE_MARKERS if key in data)
        if hits >= 2 or (hits >= 1 and "params" in data):
            return "recipe"
    return None


def _strings(value: Any, out: list[str], limit: int, depth: int = 0) -> None:
    # Depth is bounded as well: an aliased document can be shallow in text and
    # deep in sharing, and a walker that only counts output would descend it all.
    if len(out) > 400 or depth > 60:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            out.append(str(key))
            _strings(item, out, limit, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _strings(item, out, limit, depth + 1)
    elif isinstance(value, str):
        if 1 < len(value) <= limit:
            out.append(value)
    elif value is None or isinstance(value, (bool, int, float)):
        out.append(str(value))


def _text(*parts: Any, limit: int = 600) -> str:
    """Searchable text: the given parts first, then every string leaf in order."""
    out: list[str] = [part for part in parts if isinstance(part, str) and part]
    for part in parts:
        if isinstance(part, (dict, list)):
            _strings(part, out, limit)
    return "\n".join(dict.fromkeys(out))[:20000]


# --------------------------------------------------------------------- readers
def _sensitivity(ctx: ExtractContext, data: dict, common: dict) -> list[AssetDraft]:
    drafts = []
    templates = data.get("templates") or {}
    for ordinal, (template, entry) in enumerate(sorted(templates.items()), start=1):
        if not isinstance(entry, dict):
            continue
        ranking = redact(entry.get("ranking")) or []
        target = entry.get("target_quantity")
        drafts.append(
            AssetDraft(
                kind="sensitivity_ranking",
                title=f"sensitivity · {template}",
                locator=f"templates.{template}",
                text=_text(str(template), target, [item.get("param") for item in ranking if isinstance(item, dict)]),
                fields={
                    **catalog_fields(ctx.file),
                    **common,
                    "template": template,
                    "method": entry.get("method"),
                    "n_samples": entry.get("n_samples"),
                    "seed": entry.get("seed"),
                    "source_run": entry.get("source_run"),
                    "registered_at": str(entry.get("registered_at")) if entry.get("registered_at") is not None else None,
                    "target_quantity": target,
                    "ranking": ranking,
                    "ledger_schema": data.get("schema"),
                    "ledger_batch": data.get("batch_id"),
                },
                tags=["rfauto", "knowledge", "sensitivity", str(template)],
                level=Level.PARSED,
                evidence={**common, "key": f"templates.{template}", "ordinal": ordinal},
            )
        )
    return drafts


def _verified_designs(ctx: ExtractContext, data: dict, common: dict) -> list[AssetDraft]:
    drafts = []
    for ordinal, entry in enumerate(data.get("entries") or [], start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("entry"), dict):
            continue
        design_id = str(entry.get("design_id") or f"entry_{ordinal}")
        verdict_source = redact(entry.get("verdict_source")) or {}
        channel = verdict_source.get("channel") if isinstance(verdict_source, dict) else None
        tier = fidelity_tier(channel)
        template = entry.get("template") or entry.get("template_spec")
        drafts.append(
            AssetDraft(
                kind="verified_design",
                title=f"verified design · {template} · {verdict_source.get('verdict', '')} · {tier}",
                locator=f"entries.{design_id}",
                text=_text(
                    str(template), entry.get("template_spec"), data.get("description"),
                    entry.get("entry"), entry.get("params"), verdict_source,
                ),
                fields={
                    **catalog_fields(ctx.file),
                    **common,
                    "design_id": design_id,
                    "template_family": entry.get("template"),
                    "template_spec": entry.get("template_spec"),
                    "entry": redact(entry.get("entry")),
                    "params": redact(entry.get("params")),
                    "params_digest": entry.get("params_digest"),
                    "registered_at": entry.get("registered_at"),
                    "channel": channel,
                    "fidelity_tier": tier,
                    "real_solver": tier not in ("fake", "unknown", "mixed"),
                    "verdict": verdict_source.get("verdict"),
                    "verdict_source": {**verdict_source, "ledger": common["source_file"]},
                    "ledger_description": data.get("description"),
                    "ledger_schema_version": data.get("schema_version"),
                },
                tags=["rfauto", "knowledge", "verified_design", tier, str(template)],
                level=Level.PARSED,
                evidence={**common, "key": f"entries[{ordinal - 1}]", "ordinal": ordinal},
            )
        )
    return drafts


def _rules(ctx: ExtractContext, data: dict, common: dict) -> list[AssetDraft]:
    drafts = []
    for ordinal, rule in enumerate(data.get("rules") or [], start=1):
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("id") or f"rule_{ordinal}")
        fields = redact(rule) or {}
        drafts.append(
            AssetDraft(
                kind="rule",
                title=f"rule {rule_id} · {rule.get('description', '')}",
                locator=f"rules.{rule_id}",
                text=_text(rule_id, rule.get("category"), rule.get("description"), rule.get("formula"),
                           rule.get("example"), rule.get("hint"), rule.get("applicable_models")),
                fields={**catalog_fields(ctx.file), **common, **fields},
                tags=["rfauto", "knowledge", "rule", str(rule.get("category"))],
                level=Level.PARSED,
                evidence={**common, "key": f"rules[{ordinal - 1}]", "ordinal": ordinal},
            )
        )
    return drafts


def _template(ctx: ExtractContext, data: dict, common: dict) -> AssetDraft:
    template = str(data.get("template"))
    substrate = data.get("substrate") if isinstance(data.get("substrate"), dict) else {}
    teaching = data.get("teaching") if isinstance(data.get("teaching"), dict) else {}
    physics = teaching.get("physics") if isinstance(teaching.get("physics"), dict) else {}
    return AssetDraft(
        kind="template",
        title=f"template {template} · {data.get('f0_ghz')} GHz · {len(data.get('params') or [])} parameters",
        locator="root",
        text=_text(
            template, data.get("topology"), data.get("extraction"), physics.get("summary"),
            physics.get("derivations"), teaching.get("sensitivity_ranking"), data.get("params"),
        ),
        fields={
            **catalog_fields(ctx.file),
            **common,
            **{key: redact(data[key]) for key in (
                "template", "f0_ghz", "n_ports", "topology", "extraction", "max_time_ns",
                "mesh_resolution_mm", "n_segments", "params", "nominal_params",
            ) if key in data},
            "substrate": redact(substrate),
            "teaching": redact(teaching),
            "verdict": "not_recorded",
        },
        tags=["rfauto", "template", template],
        level=Level.PARSED,
        evidence=common,
    )


def _recipe(ctx: ExtractContext, data: dict, common: dict) -> AssetDraft:
    model = str(data.get("model"))
    kept = (
        "model", "recipe_version", "schema_version", "notes", "study", "params", "setup",
        "objectives", "ops", "optimization", "limits", "export",
    )
    return AssetDraft(
        kind="recipe",
        title=f"recipe {ctx.file.name} · {model}",
        locator="root",
        text=_text(ctx.file.name, model, *(data.get(key) for key in kept if key != "model")),
        fields={
            **catalog_fields(ctx.file),
            **common,
            **{key: redact(data[key]) for key in kept if key in data},
            "template_family": model,
            "verdict": "not_recorded",
        },
        tags=["rfauto", "recipe", model],
        level=Level.PARSED,
        evidence=common,
    )
