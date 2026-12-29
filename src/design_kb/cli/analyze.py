"""CLI subcommands for ``design_kb.analyzers`` plugins (``dkb analyze ...``)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Annotated, Any

import typer

from .common import JsonFlag, Session

analyze_app = typer.Typer(
    no_args_is_help=True,
    help="Run read-only RF engineering memory analyzers (entry-point slot: design_kb.analyzers).",
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def _emit_strict(data: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str, allow_nan=False))
    else:
        typer.echo(data)


def _parse_kv_params(items: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in items:
        key, sep, raw = item.partition("=")
        name = key.strip()
        if not sep or not name or not raw.strip():
            raise typer.BadParameter(
                f"expected PARAM=VAL, got {item!r}",
                param_hint="--param",
            )
        try:
            val = float(raw.strip())
        except ValueError as exc:
            raise typer.BadParameter(
                f"parameter {name!r} must be numeric, got {raw!r}",
                param_hint="--param",
            ) from exc
        if not math.isfinite(val):
            raise typer.BadParameter(
                f"parameter {name!r} must be finite, got {raw!r}",
                param_hint="--param",
            )
        out[name] = val
    return out


def register(app: typer.Typer) -> None:
    """Attach the ``analyze`` command group to ``app``."""
    app.add_typer(analyze_app, name="analyze")


@analyze_app.command("list")
def list_analyzers(
    json_output: JsonFlag = False,
) -> None:
    """List registered built-in and entry-point analyzer plugins."""
    from ..analyzers import analyzer_registry

    items = analyzer_registry.catalog()
    if json_output:
        _emit_strict({"analyzers": items, "count": len(items)}, True)
        return
    for item in items:
        opts = f" (optional: {', '.join(item['optional'])})" if item["optional"] else ""
        typer.echo(f"{item['id']} v{item['version']}{opts} — {item['summary']}")


@analyze_app.command("run")
def run_analyzer(
    ctx: typer.Context,
    analyzer_id: Annotated[str, typer.Argument(help="Analyzer id (see 'dkb analyze list').")],
    template: Annotated[str | None, typer.Option("--template", help="Template/model family.")] = None,
    band: Annotated[str | None, typer.Option("--band", help="Band label (e.g. 2.4GHz).")] = None,
    substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name.")] = None,
    mode: Annotated[str | None, typer.Option("--mode", help="Analyzer mode (e.g. radar|check, card|distill, buckingham_pi|first_order).")] = None,
    part: Annotated[list[str] | None, typer.Option("--part", help="Part/laminate name for datasheet_compare (repeatable).")] = None,
    metric: Annotated[list[str] | None, typer.Option("--metric", help="Metric name for datasheet_compare (repeatable).")] = None,
    param: Annotated[list[str] | None, typer.Option("--param", help="Numeric candidate param PARAM=VAL (repeatable).")] = None,
    f0: Annotated[float | None, typer.Option("--f0", help="Target centre frequency in GHz (dimensionless).")] = None,
    er: Annotated[float | None, typer.Option("--er", help="Target relative permittivity (dimensionless).")] = None,
    h_mm: Annotated[float | None, typer.Option("--h-mm", help="Target substrate thickness in mm.")] = None,
    w_mm: Annotated[float | None, typer.Option("--w-mm", help="Target conductor width in mm.")] = None,
    input_path: Annotated[Path | None, typer.Option("--input", help="Input SVG or raster plot path (plot_digitizer).")] = None,
    f_min: Annotated[float | None, typer.Option("--f-min", help="Plot X-axis min frequency in GHz.")] = None,
    f_max: Annotated[float | None, typer.Option("--f-max", help="Plot X-axis max frequency in GHz.")] = None,
    y_min: Annotated[float | None, typer.Option("--y-min", help="Plot Y-axis min value in dB.")] = None,
    y_max: Annotated[float | None, typer.Option("--y-max", help="Plot Y-axis max value in dB.")] = None,
    param_name: Annotated[str, typer.Option("--param-name", help="S-parameter label for plot_digitizer.")] = "S11",
    n_points: Annotated[int, typer.Option("--n-points", help="Resampled curve point count.")] = 101,
    trace_color: Annotated[str, typer.Option("--trace-color", help="Raster trace color (auto|blue|red|green|orange|purple|cyan|dark).")] = "auto",
    out_path: Annotated[Path | None, typer.Option("--out", help="Optional .s1p output path for plot_digitizer.")] = None,
    search_after: Annotated[bool, typer.Option("--search-after", help="Search stored waveforms after digitizing.")] = False,
    limit: Annotated[int | None, typer.Option("--limit", help="Maximum records/clusters/points.")] = None,
    max_chars: Annotated[int, typer.Option("--max-chars", help="Token/character budget for worked_case.")] = 12000,
    max_examples: Annotated[int, typer.Option("--max-examples", help="Max best examples for worked_case.")] = 5,
    max_anti_patterns: Annotated[int, typer.Option("--max-anti-patterns", help="Max anti-patterns for worked_case.")] = 4,
    allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in/fake solver records.")] = False,
    include_unverified: Annotated[bool, typer.Option("--include-unverified", help="Include contract_verified=0 records.")] = False,
    real_solver_only: Annotated[bool, typer.Option("--real-solver-only", help="Restrict to real_solver=1 records.")] = False,
    params_json: Annotated[str | None, typer.Option("--params-json", help="Extra JSON object of analyzer kwargs.")] = None,
    json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print JSON output.")] = True,
) -> None:
    """Run a registered analyzer plugin against the library (fail-closed NDA)."""
    from ..analyzers import analyzer_registry

    if analyzer_registry.get(analyzer_id) is None:
        known = ", ".join(analyzer_registry.ids)
        typer.secho(f"unknown analyzer {analyzer_id!r}; available: {known}", err=True)
        raise typer.Exit(code=2)

    kwargs: dict[str, Any] = {}
    if params_json:
        try:
            extra = json.loads(params_json, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            typer.secho(f"invalid --params-json: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        if not isinstance(extra, dict):
            typer.secho("--params-json must decode to a JSON object", err=True)
            raise typer.Exit(code=2)
        kwargs.update(extra)

    if template is not None:
        kwargs["template"] = template
    if band is not None:
        kwargs["band"] = band
    if substrate is not None:
        kwargs["substrate"] = substrate
    if mode is not None:
        kwargs["mode"] = mode
    if part:
        kwargs["parts"] = list(part)
    if metric:
        kwargs["metrics"] = list(metric)
    if param:
        kwargs["params"] = _parse_kv_params(list(param))
    if f0 is not None:
        kwargs["target_f0_ghz"] = f0
    if er is not None:
        kwargs["target_er"] = er
    if h_mm is not None:
        kwargs["target_h_mm"] = h_mm
    if w_mm is not None:
        kwargs["target_w_mm"] = w_mm
    if input_path is not None:
        kwargs["input_path"] = str(input_path)
    if f_min is not None:
        kwargs["f_min_ghz"] = f_min
    if f_max is not None:
        kwargs["f_max_ghz"] = f_max
    if y_min is not None:
        kwargs["y_min_db"] = y_min
    if y_max is not None:
        kwargs["y_max_db"] = y_max
    from click.core import ParameterSource

    def _explicit(name: str) -> bool:
        try:
            return ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
        except (AttributeError, KeyError):
            return False

    if analyzer_id == "plot_digitizer":
        if _explicit("param_name") or "param" not in kwargs:
            kwargs["param"] = param_name
        if _explicit("n_points") or "n_points" not in kwargs:
            kwargs["n_points"] = n_points
        if _explicit("trace_color") or "trace_color" not in kwargs:
            kwargs["trace_color"] = trace_color
        if out_path is not None:
            kwargs["out_path"] = str(out_path)
        if search_after:
            kwargs["search_after"] = True
    if limit is not None:
        kwargs["limit"] = limit
    if analyzer_id == "worked_case":
        if _explicit("max_chars") or "max_chars" not in kwargs:
            kwargs["max_chars"] = max_chars
        if _explicit("max_examples") or "max_examples" not in kwargs:
            kwargs["max_examples"] = max_examples
        if _explicit("max_anti_patterns") or "max_anti_patterns" not in kwargs:
            kwargs["max_anti_patterns"] = max_anti_patterns
    if _explicit("allow_fake") or "allow_fake" not in kwargs:
        kwargs["allow_fake"] = allow_fake
    if _explicit("include_unverified") or "include_unverified" not in kwargs:
        kwargs["include_unverified"] = include_unverified
    if _explicit("real_solver_only") or "real_solver_only" not in kwargs:
        kwargs["real_solver_only"] = real_solver_only

    session: Session = ctx.obj
    try:
        result = analyzer_registry.run(analyzer_id, session.store(), **kwargs)
    except (ValueError, KeyError, RuntimeError, OSError, TypeError) as exc:
        typer.secho(f"analyzer {analyzer_id!r} failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        session.close()
    try:
        _emit_strict(result, json_output)
    except ValueError as exc:
        typer.secho(f"analyzer {analyzer_id!r} produced non-JSON-safe output: {exc}", err=True)
        raise typer.Exit(code=1) from exc
