"""Design priors, comparison, diagnostics, citation verification, and acceleration CLI commands."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Annotated, Any

import typer

from .common import (
    JsonFlag,
    Session,
    _configured_encoder,
    _configured_reranker,
    _emit,
    _read_json_file,
)


def _objectives(items: list[str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in items:
        name, sep, direction = item.rpartition(":")
        if not sep:
            name, direction = item, "min"
        direction = direction.strip().lower() or "min"
        if not name.strip() or direction not in ("min", "max"):
            raise typer.BadParameter(
                'an objective is written "<metric>:min" or "<metric>:max"',
                param_hint="--objective",
            )
        out.append({"metric": name.strip(), "direction": direction})
    if len(out) < 2:
        raise typer.BadParameter("a trade-off needs at least two objectives", param_hint="--objective")
    return out


def _parse_params(items: list[str]) -> dict[str, float]:
    params: dict[str, float] = {}
    for item in items:
        key, sep, raw_val = item.partition("=")
        name = key.strip()
        if not sep or not name or not raw_val.strip():
            raise ValueError(f'parameter must be formatted as PARAM=VAL, got {item!r}')
        try:
            params[name] = float(raw_val.strip())
        except ValueError as exc:
            raise ValueError(f"parameter {name!r} must be numeric, got {raw_val!r}") from exc
    return params


def register(app: typer.Typer) -> None:
    """Attach design analysis, prior, diagnostic, and acceleration commands."""

    @app.command()
    def prior(
        ctx: typer.Context,
        template_family: Annotated[str, typer.Argument(help="Model name runs record, e.g. wilkinson_power_divider.")],
        band: Annotated[
            tuple[float, float] | None,
            typer.Option("--band", help="Target band in GHz, e.g. --band 2.3 2.5."),
        ] = None,
        f0: Annotated[float | None, typer.Option("--f0", help="Centre frequency in GHz.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name as recorded.")] = None,
        top: Annotated[int, typer.Option("--top", help="Points to return.")] = 5,
        fidelity: Annotated[str | None, typer.Option("--fidelity", help="hfss | openems | fake | mixed | unknown")] = None,
        allow_fake: Annotated[
            bool, typer.Option("--allow-fake", help="Include stand-in channel points (smoke tests only).")
        ] = False,
        fmt: Annotated[
            str, typer.Option("--format", help="Output format: pack | schematic-seed")
        ] = "pack",
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the pack as JSON.")] = True,
    ) -> None:
        """Historical design points of one template family, ranked, with provenance.

        Values are copied from the records; nothing is rescaled. Points from the
        stand-in channel are left out unless --allow-fake is given. Use
        --format schematic-seed for a provenance-cited survey-to-schematic seed.
        """
        from ..priors import build_survey_and_schematic_seed
        from ..service import prior_pack

        session: Session = ctx.obj
        try:
            if fmt.strip().lower() == "schematic-seed":
                pack = build_survey_and_schematic_seed(
                    session.store(),
                    template_family,
                    band_ghz=list(band) if band else None,
                    f0_ghz=f0,
                    substrate=substrate,
                    top_k=top,
                    fidelity=fidelity,
                    allow_fake=allow_fake,
                )
            elif fmt.strip().lower() == "pack":
                pack = prior_pack(
                    session.store(),
                    template_family,
                    band_ghz=list(band) if band else None,
                    f0_ghz=f0,
                    substrate=substrate,
                    top_k=top,
                    fidelity=fidelity,
                    allow_fake=allow_fake,
                )
            else:
                typer.secho(f"unsupported --format {fmt!r}; expected 'pack' or 'schematic-seed'", err=True)
                raise typer.Exit(code=2)
        finally:
            session.close()
        _emit(pack, json_output)

    @app.command("prior-spec")
    def prior_spec(
        ctx: typer.Context,
        template_family: Annotated[str, typer.Argument(help="Template family, e.g. branchline_coupler.")],
        f0: Annotated[float | None, typer.Option("--f0", help="Target centre frequency in GHz.")] = None,
        band: Annotated[tuple[float, float] | None, typer.Option("--band", help="LOW HIGH band in GHz.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name as recorded.")] = None,
        target_bound: Annotated[
            list[str] | None,
            typer.Option("--target-bound", help="Recipe bound PARAM=LOW:HIGH for vintage drift check. Repeatable."),
        ] = None,
        method: Annotated[str, typer.Option("--method", help="Bounds derivation: iqr or minmax.")] = "iqr",
        seeds: Annotated[int, typer.Option("--seeds", help="Diverse warm-start seeds to select.")] = 3,
        include_outcomes: Annotated[
            bool, typer.Option("--include-outcomes/--no-outcomes", help="Include single-run design_run outcomes.")
        ] = True,
        fidelity: Annotated[str | None, typer.Option("--fidelity", help="hfss | openems | fake | mixed | unknown")] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the prior spec as JSON.")] = True,
    ) -> None:
        """Export PiBO/Optuna prior search space, drift guard, and diverse warm-start seeds."""
        from ..priors import parse_bound_flag
        from ..service import export_prior_spec

        session: Session = ctx.obj
        try:
            parsed_targets = dict(parse_bound_flag(item) for item in (target_bound or []))
            spec = export_prior_spec(
                session.store(),
                template_family,
                target_bounds=parsed_targets or None,
                band_ghz=list(band) if band else None,
                f0_ghz=f0,
                substrate=substrate,
                fidelity=fidelity,
                allow_fake=allow_fake,
                include_outcomes=include_outcomes,
                method=method,
                n_diverse_seeds=seeds,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        _emit(spec, json_output)

    @app.command()
    def compare(
        ctx: typer.Context,
        asset_ids: Annotated[list[str], typer.Argument(help="Two to ten asset_id values to compare (comma-separated allowed).")],
        include_nda: Annotated[
            bool,
            typer.Option("--include-nda", help="Local CLI only: allow comparing assets from roots marked --nda."),
        ] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the comparison as JSON.")] = True,
    ) -> None:
        """Compare parameters, recorded metrics, and empirical trends across recorded assets."""
        from ..service import compare_design_assets

        expanded_ids = [part.strip() for raw in asset_ids for part in raw.split(",") if part.strip()]
        session: Session = ctx.obj
        try:
            rep = compare_design_assets(session.store(require_existing=True), expanded_ids, include_nda=include_nda)
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        _emit(rep, json_output)

    @app.command("find-design")
    def find_design(
        ctx: typer.Context,
        f0: Annotated[float | None, typer.Option("--f0", help="Target centre frequency in GHz.")] = None,
        band: Annotated[tuple[float, float] | None, typer.Option("--band", help="LOW HIGH band in GHz.")] = None,
        s11_max: Annotated[float | None, typer.Option("--s11-max", help="Require S11 <= this dB (e.g. -15).")] = None,
        s21_min: Annotated[float | None, typer.Option("--s21-min", help="Require S21 >= this dB (e.g. -4).")] = None,
        ports: Annotated[int | None, typer.Option("--ports", help="Required number of ports.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name substring.")] = None,
        template: Annotated[str | None, typer.Option("--template", help="Template family.")] = None,
        fidelity: Annotated[str | None, typer.Option("--fidelity", help="hfss | openems | fake | mixed | unknown")] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        limit: Annotated[int, typer.Option("--limit", help="Maximum matches to return.")] = 20,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print results as JSON.")] = True,
    ) -> None:
        """Find historical designs, trials, and S-parameter records matching target RF specs."""
        from ..service import find_designs_by_spec

        session: Session = ctx.obj
        try:
            rep = find_designs_by_spec(
                session.store(),
                f0_ghz=f0,
                band_ghz=list(band) if band else None,
                s11_max_db=s11_max,
                s21_min_db=s21_min,
                n_ports=ports,
                substrate=substrate,
                template_family=template,
                fidelity=fidelity,
                allow_fake=allow_fake,
                limit=limit,
            )
        finally:
            session.close()
        _emit(rep, json_output)

    @app.command()
    def diagnose(
        ctx: typer.Context,
        query: Annotated[str, typer.Argument(help="Design question or symptom, e.g. '2.4GHz 功分器 S11 谐振偏高'.")] = "",
        template: Annotated[str | None, typer.Option("--template", help="Template family, e.g. wilkinson_power_divider.")] = None,
        symptom: Annotated[str, typer.Option("--symptom", help="Observed issue or symptom text.")] = "",
        f0: Annotated[float | None, typer.Option("--f0", help="Target centre frequency in GHz.")] = None,
        band: Annotated[tuple[float, float] | None, typer.Option("--band", help="LOW HIGH band in GHz.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name.")] = None,
        top: Annotated[int, typer.Option("--top", help="Historical design points to include.")] = 5,
        fidelity: Annotated[str | None, typer.Option("--fidelity", help="hfss | openems | fake | mixed | unknown")] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        verify_flag: Annotated[bool, typer.Option("--verify", help="Verify generated citations and exit 1 if any fail.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Combine troubleshooting rules, sensitivity rankings, and IQR prior bounds with provenance."""
        from ..service import diagnose_design_issue, verify_answer_citations
        from ..synonyms import load_library_synonyms

        session: Session = ctx.obj
        try:
            cfg = session.config()
            extra_syn = load_library_synonyms(cfg) if cfg.search.query_expansion else ()
            store = session.store()
            rep = diagnose_design_issue(
                store,
                query=query,
                template_family=template,
                symptom=symptom,
                f0_ghz=f0,
                band_ghz=list(band) if band else None,
                substrate=substrate,
                top_k=top,
                fidelity=fidelity,
                allow_fake=allow_fake,
                encoder=_configured_encoder(cfg),
                reranker=_configured_reranker(cfg),
                expand=cfg.search.query_expansion,
                extra_synonyms=extra_syn,
            )
            if verify_flag:
                rep["verification"] = verify_answer_citations(store, rep["citations"])
        finally:
            session.close()
        if json_output:
            _emit(rep, True)
        else:
            facets = rep["facets"]
            typer.echo(
                f"template: {facets['template_family'] or '-'}  f0: {facets['f0_ghz'] or '-'} GHz  "
                f"symptom: {facets['symptom'] or '-'}"
            )
            if rep["rules"]:
                typer.echo("\nRules:")
                for r in rep["rules"]:
                    typer.echo(f"  - [{r['id']}] {r['description']} -> {r.get('formula') or ''}")
            if rep["sensitivities"]:
                typer.echo("\nSensitivity:")
                for s in rep["sensitivities"]:
                    top_r = ", ".join(f"{x['param']}={x['score']}" for x in (s.get("ranking") or [])[:5])
                    typer.echo(f"  - {s['template']}: {top_r}")
            if rep["recommended_bounds"]:
                typer.echo(f"\nRecommended bounds ({rep['bounds_meta'].get('method')}):")
                for k, span in rep["recommended_bounds"].items():
                    typer.echo(f"  - {k}: [{span['low']}, {span['high']}]")
            if rep["notes"]:
                typer.echo("\nNotes: " + "; ".join(rep["notes"]))
            if verify_flag:
                ver = rep["verification"]
                typer.echo(f"\nCitations verified: {ver['verified']}/{ver['total']} (failed {ver['failed']})")
        if verify_flag and rep["verification"]["failed"] > 0:
            raise typer.Exit(code=1)

    @app.command()
    def verify(
        ctx: typer.Context,
        file: Annotated[Path, typer.Option("--file", help="JSON file holding a list of citation objects.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Verify answer citations (asset_id, verbatim quote, optional expected_path) against the library."""
        from ..service import verify_answer_citations

        session: Session = ctx.obj
        try:
            try:
                raw = _read_json_file(file)
            except (OSError, ValueError) as exc:
                typer.secho(f"cannot read citation list {file}: {exc}", err=True)
                raise typer.Exit(code=2) from exc
            if not isinstance(raw, list):
                typer.secho("citation file must contain a JSON list of objects", err=True)
                raise typer.Exit(code=2)
            report = verify_answer_citations(session.store(), raw)
        finally:
            session.close()
        if json_output:
            _emit(report, True)
        else:
            for item in report["items"]:
                tag = "OK  " if item["ok"] else "FAIL"
                where_ = f" ({item['matched_in']})" if item["matched_in"] else f" — {item['reason']}"
                typer.echo(f"{item['index']:3d}. [{tag}] {item['asset_id']}{where_}")
            typer.echo(f"\nverified {report['verified']} of {report['total']} (failed {report['failed']})")
        if report["failed"] > 0:
            raise typer.Exit(code=1)

    @app.command()
    def pareto(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        objective: Annotated[
            list[str] | None,
            typer.Option(
                "--objective",
                "-o",
                help='A recorded metric and which way is better: "s11_db_max_in_band:min". At least two.',
            ),
        ] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        limit: Annotated[int | None, typer.Option("--limit", help="At most this many points.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print the whole analysis as JSON.")] = False,
    ) -> None:
        """The Pareto front of a template family's recorded points over several metrics.

        Derived from what the runs recorded: every point keeps its asset id, and
        nothing is rescaled. The front is the set of points no other recorded
        point beats on one metric without being worse on another.
        """
        from ..pareto import compute_pareto_front

        session: Session = ctx.obj
        objectives = _objectives(objective or [])
        try:
            found = compute_pareto_front(session.store(), template, objectives, real_only=not allow_fake, limit=limit)
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(found, True)
            return
        wanted = " / ".join(f"{item['metric']} {item['direction']}" for item in objectives)
        typer.echo(
            f"{template}: {found['n_points']:,} point(s), {found['n_excluded']:,} left out for a missing metric; "
            f"Pareto front {len(found['front'])} of them  ({wanted})"
        )
        for point in found["front"]:
            values = "  ".join(f"{name}={value:g}" for name, value in point["objective_values"].items())
            typer.echo(
                f"  cost {point.get('cost')}  {point.get('fidelity_tier') or point.get('channel') or ''}  "
                f"{json.dumps(point.get('params'), ensure_ascii=False)}  {values}  id={point['asset_id']}"
            )
        for note in found["notes"]:
            typer.echo(f"  note: {note}")
        typer.echo("derived from the records; not a design verdict")

    @app.command("transfer-prior")
    def transfer_prior(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family of the target.")],
        band: Annotated[
            tuple[float, float], typer.Option("--band", help="Target band in GHz, e.g. --band 5.7 5.9.")
        ],
        substrate: Annotated[
            str | None, typer.Option("--substrate", help='Substrate as recorded, or "er=3.66,h=0.508".')
        ] = None,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print JSON.")] = True,
    ) -> None:
        """First-order guided-wavelength scaling of a family's recorded lengths."""
        from ..priors import suggest_scaled_bounds

        session: Session = ctx.obj
        wanted: Any = substrate
        if substrate and "=" in substrate:
            wanted = {}
            for pair in substrate.split(","):
                key, sep, value = pair.partition("=")
                if not sep or key.strip() not in ("er", "h", "h_mm"):
                    raise typer.BadParameter(
                        'write the substrate as a name or "er=3.66,h=0.508"',
                        param_hint="--substrate",
                    )
                num = float(value.strip())
                if not math.isfinite(num) or num <= 0:
                    raise typer.BadParameter(
                        f"substrate value for {key.strip()!r} must be finite and > 0, got {value!r}",
                        param_hint="--substrate",
                    )
                wanted["h_mm" if key.strip() in ("h", "h_mm") else "er"] = num
        try:
            store = session.store()
            cfg = session.config()
            scaled = suggest_scaled_bounds(
                store,
                template,
                target_band_ghz=list(band),
                target_substrate=wanted,
                substrates=cfg.substrates,
            )
        except (ValueError, RuntimeError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        result: dict[str, Any] = {
            "template": template,
            "band_ghz": list(band) if band else None,
            "scaled_bounds": scaled,
        }
        if not json_output:
            for name, entry in scaled.get("scaled_params", {}).items():
                if entry.get("scaled"):
                    typer.echo(
                        f"  {name}: {entry['suggested_range']['low']} to {entry['suggested_range']['high']} mm "
                        f"(x{entry['scale_factor']['median']}, from {entry['n_sources']} point(s))"
                    )
                else:
                    typer.echo(f"  {name}: not scaled ({entry.get('reason')})")
            for warning in scaled.get("warnings", []):
                typer.echo(f"  {warning}")
            return
        _emit(result, True)

    @app.command("compare-curves")
    def compare_curves(
        ctx: typer.Context,
        file_a: Annotated[Path, typer.Argument(help="First Touchstone (.sNp/.ts) or S-parameter CSV file.")],
        file_b: Annotated[Path, typer.Argument(help="Second Touchstone (.sNp/.ts) or S-parameter CSV file.")],
        band: Annotated[
            tuple[float, float] | None,
            typer.Option("--band", help="Optional overlapping band in GHz, e.g. --band 2.3 2.5."),
        ] = None,
        port_map: Annotated[
            str | None,
            typer.Option(
                "--port-map",
                help="Optional port mapping: divider '5:1,2,3,4', coupler '1:2,3:4', or legacy '1,2,3,4'.",
            ),
        ] = None,
        suggest_rules: Annotated[
            bool, typer.Option("--suggest-rules", help="Match detected deltas to troubleshooting rules in the library.")
        ] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the comparison as JSON.")] = True,
    ) -> None:
        """Compare two S-parameter curves on their overlapping frequency grid."""
        from ..service import compare_curves as run_compare_curves
        from ..waveform_features import parse_port_map

        session: Session = ctx.obj
        try:
            parsed_map = parse_port_map(port_map) if port_map else None
            store = session.store() if suggest_rules else None
            report = run_compare_curves(
                file_a,
                file_b,
                band_ghz=list(band) if band else None,
                port_map=parsed_map,
                store=store,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"overlap={report.get('overlap_band_ghz')} GHz  grid={report.get('grid_points')}  "
            f"s11_rmse={report.get('s11_db_rmse')} dB  s11_mae={report.get('s11_db_mae')} dB  "
            f"corr={report.get('s11_db_corr')}"
        )
        symptoms = (report.get("delta") or {}).get("symptoms") or []
        if symptoms:
            typer.echo("symptoms: " + ", ".join(str(s) for s in symptoms))
        rules = report.get("suggested_rules") or []
        if rules:
            typer.echo(f"suggested rules: {len(rules)}")


    @app.command()
    def antenna(
        ctx: typer.Context,
        asset_id: Annotated[str | None, typer.Argument(help="Optional antenna_pattern asset_id.")] = None,
        limit: Annotated[int, typer.Option("--limit", help="Maximum patterns to list.")] = 50,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print pattern data as JSON.")] = True,
    ) -> None:
        """List indexed antenna radiation patterns or show one pattern in full."""
        from ..service import antenna_patterns

        session: Session = ctx.obj
        try:
            report = antenna_patterns(session.store(), asset_id=asset_id, limit=limit)
        finally:
            session.close()
        if asset_id and not report.get("found"):
            if json_output:
                _emit(report, True)
            else:
                typer.secho(report.get("error") or f"no antenna_pattern asset: {asset_id}", err=True)
            raise typer.Exit(code=1)
        if json_output:
            _emit(report, True)
            return
        if asset_id:
            fields = report.get("fields") or {}
            typer.echo(f"[antenna_pattern] {report.get('title')}  id={report.get('asset_id')}")
            for key in (
                "format",
                "frequency_hz",
                "peak_gain_dbi",
                "hpbw_e_deg",
                "hpbw_h_deg",
                "front_to_back_db",
                "sll_db",
                "xpd_db",
            ):
                if key in fields:
                    typer.echo(f"  {key}: {fields[key]}")
            return
        typer.echo(f"{report.get('total', 0)} antenna_pattern asset(s); showing {len(report.get('patterns') or [])}")
        for item in report.get("patterns") or []:
            gain = item.get("peak_gain_dbi")
            gain_str = f"  gain={gain} dBi" if gain is not None else ""
            typer.echo(f"  {item['asset_id']}  {item['title']}{gain_str}")


    @app.command("convergence")
    def convergence_cmd(
        ctx: typer.Context,
        solver: Annotated[
            str,
            typer.Option("--solver", help="Solver log parser mode: auto | hfss | openems."),
        ] = "auto",
        limit: Annotated[int, typer.Option("--limit", help="Maximum candidate assets to inspect.")] = 200,
        json_output: JsonFlag = False,
    ) -> None:
        """Summarize HFSS adaptive-pass and openEMS energy-decay convergence telemetry."""
        from ..service import get_solver_convergence

        session: Session = ctx.obj
        target_home = session.home or session.config().home
        session.close()
        try:
            report = get_solver_convergence(target_home, limit=limit, solver=solver)
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        except (FileNotFoundError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"convergence: scanned={report.get('total_candidates_scanned', 0)}  "
            f"parsed={report.get('total_parsed', 0)}  "
            f"converged={report.get('converged_count', 0)}  "
            f"non_converged={report.get('non_converged_count', 0)}  "
            f"energy_trapped={report.get('energy_trapped_count', 0)}  "
            f"diverged={report.get('diverged_count', 0)}"
        )


    @app.command("solver-hints")
    def solver_hints_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family or case name.")],
        out: Annotated[Path | None, typer.Option("--out", help="Optional JSON output path.")] = None,
        limit: Annotated[int, typer.Option("--limit", help="Maximum source assets to list.")] = 10,
        json_output: JsonFlag = False,
    ) -> None:
        """Export neutral solver_hints.json (v1.0) from recorded assets (never fabricates physics)."""
        from ..family_exchange import build_solver_hints

        session: Session = ctx.obj
        try:
            hints = build_solver_hints(session.store(), template, limit=limit)
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(json.dumps(hints, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        except (ValueError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output or out is None:
            _emit(hints, True)
        else:
            typer.echo(f"solver-hints written to {out}")

    @app.command("export-targets")
    def export_targets_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family or case name.")],
        out: Annotated[Path | None, typer.Option("--out", help="Optional JSON output path.")] = None,
        limit: Annotated[int, typer.Option("--limit", help="Maximum prior points to include.")] = 50,
        json_output: JsonFlag = False,
    ) -> None:
        """Export neutral spec_targets.json (v1.0) from recorded assets."""
        from ..family_exchange import build_spec_targets

        session: Session = ctx.obj
        try:
            targets = build_spec_targets(session.store(), template, limit=limit)
            if out is not None:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(json.dumps(targets, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        except (ValueError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output or out is None:
            _emit(targets, True)
        else:
            typer.echo(f"spec-targets written to {out}")

    @app.command("import-rfpack")
    def import_rfpack_cmd(
        ctx: typer.Context,
        bundle: Annotated[Path, typer.Argument(help="Path to a .rfpack.zip bundle.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Validate and import a neutral .rfpack.zip (v1.0) bundle into the library."""
        from ..family_exchange import import_rfpack

        session: Session = ctx.obj
        try:
            res = import_rfpack(session.store(), bundle)
        except FileNotFoundError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(res, True)
            return
        typer.echo(
            f"imported {res['source']}: integrity={res['integrity_status']}  assets={len(res['asset_ids'])}"
        )

    @app.command("export-rfpack")
    def export_rfpack_cmd(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="Library asset ID to export.")],
        out: Annotated[Path, typer.Option("--out", help="Destination .rfpack.zip path.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Export a library asset as a neutral .rfpack.zip (v1.0) bundle."""
        from ..family_exchange import export_rfpack

        session: Session = ctx.obj
        try:
            res = export_rfpack(session.store(), asset_id, out)
        except FileNotFoundError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        except (ValueError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(res, True)
            return
        typer.echo(f"exported {asset_id} -> {res['out_path']} ({len(res['files'])} sidecars)")


    @app.command("hygiene-audit")
    def hygiene_audit_cmd(
        ctx: typer.Context,
        check_physics: Annotated[
            bool,
            typer.Option("--check-physics", help="Optionally audit Touchstone files via rfauto-contract if installed."),
        ] = False,
        quarantine: Annotated[
            bool,
            typer.Option("--quarantine", help="Tag poison samples in the library (never deletes source files)."),
        ] = False,
        contract_exe: Annotated[
            str | None,
            typer.Option(
                "--contract-exe",
                help="Optional path to rfauto-contract CLI executable (fallback when outside this venv).",
            ),
        ] = None,
        limit: Annotated[
            int, typer.Option("--limit", help="Max rows per section (<=0 scans all assets).")
        ] = 200,
        offset: Annotated[
            int, typer.Option("--offset", help="Asset pagination offset.")
        ] = 0,
        json_output: JsonFlag = False,
    ) -> None:
        """Audit missing/corrupt files, convergence failures, coverage gaps, and optional physics checks."""
        from ..family_exchange import run_hygiene_audit

        session: Session = ctx.obj
        try:
            res = run_hygiene_audit(
                session.store(),
                check_physics=check_physics,
                quarantine=quarantine,
                contract_exe=contract_exe,
                limit=limit,
                offset=offset,
            )
        except FileNotFoundError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(res, True)
            return
        if res.get("truncated"):
            typer.echo(
                f"[TRUNCATED: scanned {res['assets_scanned']}/{res['total_assets']} assets "
                f"(offset={res.get('offset', 0)}); re-run with --limit 0 or higher --limit / --offset]"
            )
        typer.echo(
            f"hygiene-audit: missing_or_corrupt={len(res['missing_or_corrupt'])}  "
            f"convergence_failures={len(res['convergence_failures'])}  "
            f"poison={len(res['poison_samples'])}  "
            f"quarantined={len(res['quarantined_asset_ids'])}  "
            f"physics={res['physics_audit_status']}"
        )
