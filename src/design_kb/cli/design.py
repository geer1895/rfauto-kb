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
        from ..prior_export import build_survey_and_schematic_seed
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
        from ..prior_export import parse_bound_flag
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
            tuple[float, float] | None, typer.Option("--band", help="Target band in GHz, e.g. --band 5.7 5.9.")
        ] = None,
        substrate: Annotated[
            str | None, typer.Option("--substrate", help='Substrate as recorded, or "er=3.66,h=0.508".')
        ] = None,
        trials: Annotated[
            str | None,
            typer.Option(
                "--trials",
                help="JSON file of the target's own trials [{params, metrics}]: adds the ranking-consistency weights.",
            ),
        ] = None,
        top_k: Annotated[int, typer.Option("--top", help="How many source tasks.")] = 5,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print JSON.")] = True,
    ) -> None:
        """For a target with no exact match in the library: the nearest recorded tasks and a first-order scaling.

        The scaling moves the recorded lengths with the guided wavelength
        (1 / (f sqrt(er))). It is a derived starting range, labelled as one on
        every number, and has to be checked with a solver.
        """
        from ..transfer import compute_rgpe_weights, match_source_tasks, suggest_scaled_bounds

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
                try:
                    num = float(value.strip())
                except ValueError as exc:
                    raise typer.BadParameter(
                        f"substrate value for {key.strip()!r} must be a finite number, got {value!r}",
                        param_hint="--substrate",
                    ) from exc
                if not math.isfinite(num) or num <= 0:
                    raise typer.BadParameter(
                        f"substrate value for {key.strip()!r} must be finite and > 0, got {value!r}",
                        param_hint="--substrate",
                    )
                wanted["h_mm" if key.strip() in ("h", "h_mm") else "er"] = num
        try:
            store = session.store()
            cfg = session.config()
            sources = match_source_tasks(
                store,
                template=template,
                band_ghz=list(band) if band else None,
                substrate=wanted,
                top_k=top_k,
                substrates=cfg.substrates,
            )
            scaled = suggest_scaled_bounds(
                store,
                template,
                target_band_ghz=list(band) if band else None,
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
            "sources": sources,
            "scaled_bounds": scaled,
        }
        if trials:
            try:
                own = _read_json_file(Path(trials))
            except (OSError, ValueError) as exc:
                typer.secho(f"cannot read the trials: {exc}", err=True)
                raise typer.Exit(code=2) from exc
            result["weights"] = compute_rgpe_weights(own, sources)
        if not json_output:
            for source in sources:
                typer.echo(
                    f"  source {source['run_id']}  {source['template_family']}  band {source.get('band_ghz')}  "
                    f"distances {json.dumps(source['distances'])}"
                )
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
            typer.echo("derived by first-order wavelength scaling: a starting range, to be checked with a solver")
            return
        _emit(result, True)

    @app.command()
    def case(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        band: Annotated[str | None, typer.Option("--band", help="Band string LO-HI in GHz, e.g. 2.3-2.5.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name.")] = None,
        real_only: Annotated[bool, typer.Option("--real-only", help="Only real EM solver records.")] = False,
        max_chars: Annotated[int, typer.Option("--max-chars", help="Character budget for the card.")] = 12000,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the Worked-Case Card as JSON.")] = True,
    ) -> None:
        """Build a token-budgeted, cited Worked-Case Card for a template family."""
        from ..service import worked_case

        session: Session = ctx.obj
        try:
            card = worked_case(
                session.store(),
                template,
                band=band,
                substrate=substrate,
                real_solver_only=real_only,
                max_chars=max_chars,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        _emit(card, json_output)

    @app.command()
    def accelerate(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        band: Annotated[str | None, typer.Option("--band", help="Band string LO-HI in GHz, e.g. 2.3-2.5.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name.")] = None,
        real_only: Annotated[bool, typer.Option("--real-only", help="Only real EM solver records.")] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the plan as JSON.")] = True,
    ) -> None:
        """Build an empirical optimization acceleration plan for a template family."""
        from ..service import acceleration_plan

        session: Session = ctx.obj
        try:
            plan = acceleration_plan(
                session.store(),
                template,
                band=band,
                substrate=substrate,
                real_solver_only=real_only,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        _emit(plan, json_output)

    @app.command("nearest-eval")
    def nearest_eval(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        param: Annotated[list[str], typer.Argument(help="Parameter values as PARAM=VAL.")],
        band: Annotated[str | None, typer.Option("--band", help="Band string LO-HI in GHz, e.g. 2.3-2.5.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name.")] = None,
        k: Annotated[int, typer.Option("-k", "--k", help="Number of nearest evaluations to return.")] = 5,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print results as JSON.")] = True,
    ) -> None:
        """Normalized Euclidean k-NN lookup over historical evaluations."""
        from ..service import nearest_eval as run_nearest_eval

        session: Session = ctx.obj
        try:
            params = _parse_params(param)
            result = run_nearest_eval(
                session.store(),
                template,
                params,
                band=band,
                substrate=substrate,
                k=k,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        _emit(result, json_output)

    @app.command()
    def jacobian(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        band: Annotated[str | None, typer.Option("--band", help="Band string LO-HI in GHz, e.g. 2.3-2.5.")] = None,
        substrate: Annotated[str | None, typer.Option("--substrate", help="Substrate name.")] = None,
        real_only: Annotated[bool, typer.Option("--real-only", help="Only real EM solver records.")] = False,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        adjoint_gradients: Annotated[
            Path | None,
            typer.Option("--adjoint-gradients", help="Optional rfauto-helm gradients.json for calibration."),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the Jacobian report as JSON.")] = True,
    ) -> None:
        """Compute empirical within-run Jacobian and gradient estimates for a template family."""
        from ..service import empirical_jacobian

        session: Session = ctx.obj
        try:
            report = empirical_jacobian(
                session.store(),
                template,
                band=band,
                substrate=substrate,
                real_solver_only=real_only,
                allow_fake=allow_fake,
            )
            if adjoint_gradients is not None:
                from ..jacobian import calibrate_jacobian_with_adjoint

                adj_payload = _read_json_file(adjoint_gradients)
                report["adjoint_calibration"] = calibrate_jacobian_with_adjoint(report, adj_payload)
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"{report.get('template')}: {report.get('n_eval_points', 0)} point(s) in "
            f"{report.get('n_groups', 0)} group(s), {len(report.get('entries') or [])} entry/entries"
        )
        for entry in (report.get("entries") or [])[:20]:
            typer.echo(
                f"  {entry.get('metric')} / {entry.get('param')}: "
                f"slope={entry.get('median_slope')}  elasticity={entry.get('median_elasticity')}  "
                f"sign_consistency={entry.get('sign_consistency')}  n={entry.get('n_observations')}"
            )

    @app.command()
    def consolidate(
        ctx: typer.Context,
        template: Annotated[str | None, typer.Argument(help="Template family; omit to summarize top templates.")] = None,
        limit_templates: Annotated[
            int, typer.Option("--limit-templates", help="Maximum templates to summarize when omitted.")
        ] = 20,
        allow_fake: Annotated[
            bool, typer.Option("--allow-fake", help="Include stand-in/fake fidelity records.")
        ] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the summary as JSON.")] = True,
    ) -> None:
        """Run deterministic offline consolidation over facets, notes, and outcome receipts."""
        from ..service import consolidate_library, consolidate_template

        session: Session = ctx.obj
        try:
            store = session.store()
            report = (
                consolidate_template(store, template, allow_fake=allow_fake)
                if template
                else consolidate_library(store, limit_templates=limit_templates, allow_fake=allow_fake)
            )
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        if template:
            typer.echo(
                f"{report.get('template')}: {report.get('n_facets', 0)} facet(s) "
                f"({report.get('n_runs', 0)} run(s), {report.get('n_eval_points', 0)} point(s), "
                f"{report.get('n_s_params', 0)} s_param(s))"
            )
        else:
            typer.echo(f"consolidated {report.get('n_templates', 0)} template(s)")
            for item in report.get("templates") or []:
                typer.echo(
                    f"  {item.get('template')}: {item.get('n_facets', 0)} facet(s), "
                    f"{item.get('n_runs', 0)} run(s), {item.get('n_eval_points', 0)} point(s)"
                )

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
            typer.Option("--port-map", help="Optional 4-port coupler mapping in,thru,cpl,iso (e.g. 1,2,3,4)."),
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
    def dimensionless(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        f0: Annotated[float, typer.Option("--f0", help="Target centre frequency in GHz.")],
        er: Annotated[float, typer.Option("--er", help="Target substrate relative permittivity.")],
        h_mm: Annotated[float | None, typer.Option("--h-mm", help="Target substrate thickness in mm.")] = None,
        top_k: Annotated[int, typer.Option("--top-k", help="Maximum analogs to return.")] = 10,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        dispersive: Annotated[
            bool,
            typer.Option("--dispersive", help="Use Hammerstad-Jensen + Kirschning-Jansen Buckingham-Pi scaling."),
        ] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print results as JSON.")] = True,
    ) -> None:
        """Project guided-wavelength or dispersive Buckingham-Pi dimensionless ratios to a target spec."""
        from ..service import dimensionless_analogs

        session: Session = ctx.obj
        try:
            report = dimensionless_analogs(
                session.store(),
                template=template,
                target_f0_ghz=f0,
                target_er=er,
                target_h_mm=h_mm,
                top_k=top_k,
                allow_fake=allow_fake,
                dispersive=dispersive,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"{template}: {report.get('returned_count', 0)}/{report.get('candidate_count', 0)} analog(s)  "
            f"target lambda_g={report['query']['target_lambda_g_mm']} mm"
        )
        for pk, span in sorted((report.get("projected_starting_ranges") or {}).items()):
            typer.echo(
                f"  {pk}: {span['min_mm']} .. {span['median_mm']} .. {span['max_mm']} mm "
                f"({span['basis']}, n={span['count']})"
            )
        typer.echo(report.get("warning") or "derived first-order estimate; verify in an EM solver")

    @app.command("fidelity-bias")
    def fidelity_bias(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print profile as JSON.")] = True,
    ) -> None:
        """Profile cross-fidelity systematic bias shifts from recorded design facets."""
        from ..service import fidelity_bias_profile

        session: Session = ctx.obj
        try:
            report = fidelity_bias_profile(session.store(), template, allow_fake=allow_fake)
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"{template}: {report.get('facets_considered', 0)} facet(s), "
            f"{len(report.get('tier_summaries') or {})} tier(s), "
            f"{len(report.get('pairs') or [])} pair(s)"
        )
        for pair in report.get("pairs") or []:
            typer.echo(f"  {pair['from_tier']} -> {pair['to_tier']} (n={pair['n_from']}/{pair['n_to']}, {pair['confidence']})")
            for metric, shift in (pair.get("metric_shifts") or {}).items():
                typer.echo(f"    {metric}: {shift['from_median']} -> {shift['to_median']} (delta={shift['shift']:+g})")

    hypergraph_app = typer.Typer(
        no_args_is_help=True,
        help="RF co-occurrence hypergraph and counterfactual impact analysis.",
    )

    @hypergraph_app.command("impact")
    def hypergraph_impact_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        from_substrate: Annotated[str | None, typer.Option("--from-substrate", help="Baseline substrate.")] = None,
        to_substrate: Annotated[str | None, typer.Option("--to-substrate", help="Target substrate.")] = None,
        from_band: Annotated[str | None, typer.Option("--from-band", help="Baseline band bucket.")] = None,
        to_band: Annotated[str | None, typer.Option("--to-band", help="Target band bucket.")] = None,
        from_solver: Annotated[str | None, typer.Option("--from-solver", help="Baseline solver name.")] = None,
        to_solver: Annotated[str | None, typer.Option("--to-solver", help="Target solver name.")] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print impact report as JSON.")] = True,
    ) -> None:
        """Compare counterfactual hyperedge cohorts across substrate, band, or solver."""
        from ..service import hypergraph_impact

        session: Session = ctx.obj
        try:
            report = hypergraph_impact(
                session.store(),
                template,
                from_substrate=from_substrate,
                to_substrate=to_substrate,
                from_band=from_band,
                to_band=to_band,
                from_solver=from_solver,
                to_solver=to_solver,
                allow_fake=allow_fake,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"{template}: cohort_a={report['cohort_a']['count']} point(s), "
            f"cohort_b={report['cohort_b']['count']} point(s)"
        )
        for metric, delta in (report.get("metric_deltas") or {}).items():
            typer.echo(f"  {metric}: {delta['from']} -> {delta['to']} (delta={delta['delta']:+g})")
        if report.get("newly_triggered_rules"):
            typer.echo("  newly triggered rules: " + ", ".join(report["newly_triggered_rules"]))
        if report.get("resolved_rules"):
            typer.echo("  resolved rules: " + ", ".join(report["resolved_rules"]))

    app.add_typer(hypergraph_app, name="hypergraph")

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

    @app.command("radar")
    def radar_cmd(
        ctx: typer.Context,
        template: Annotated[str | None, typer.Option("--template", help="Restrict to a template family.")] = None,
        max_clusters: Annotated[int, typer.Option("--max-clusters", help="Maximum failure clusters.")] = 10,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Cluster recurring historical failure patterns and parameter caution zones."""
        from ..service import failure_radar_report

        session: Session = ctx.obj
        try:
            report = failure_radar_report(
                session.store(),
                template=template,
                max_clusters=max_clusters,
                allow_fake=allow_fake,
            )
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        archetypes = report.get("archetypes") or []
        typer.echo(f"{len(archetypes)} failure archetype(s) (scanned {report.get('n_failures_scanned', 0)})")
        for item in archetypes:
            typer.echo(f"  [{item.get('archetype_id')}] count={item.get('count')}  {item.get('label', '')}")

    @app.command("em-manifold")
    def em_manifold_cmd(
        ctx: typer.Context,
        f0: Annotated[float | None, typer.Option("--f0", help="Target centre frequency in GHz.")] = None,
        fbw: Annotated[float | None, typer.Option("--fbw", help="Target -10 dB fractional bandwidth (%).")] = None,
        q: Annotated[float | None, typer.Option("--q", help="Target loaded Q factor.")] = None,
        er: Annotated[float | None, typer.Option("--er", help="Substrate relative permittivity.")] = None,
        h_mm: Annotated[float | None, typer.Option("--h-mm", help="Substrate thickness in mm.")] = None,
        s11: Annotated[float | None, typer.Option("--s11", help="Target minimum S11 in dB.")] = None,
        gd_ripple: Annotated[float | None, typer.Option("--gd-ripple", help="Group-delay ripple in ns.")] = None,
        ports: Annotated[int | None, typer.Option("--ports", help="Number of ports.")] = None,
        exclude_template: Annotated[
            str | None, typer.Option("--exclude-template", help="Exclude this template for cross-topology analogs.")
        ] = None,
        top_k: Annotated[int, typer.Option("--top-k", help="Maximum analogs to return.")] = 10,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Search cross-topology RF analogs in the dimensionless 9-D EM manifold."""
        from ..service import em_manifold_search

        target: dict[str, float] = {}
        if f0 is not None:
            target["f0_ghz"] = f0
        if fbw is not None:
            target["fbw_10db_pct"] = fbw
        if q is not None:
            target["q_loaded"] = q
        if er is not None:
            target["er"] = er
        if h_mm is not None:
            target["h_mm"] = h_mm
        if s11 is not None:
            target["s11_min_db"] = s11
        if gd_ripple is not None:
            target["gd_ripple_ns"] = gd_ripple
        if ports is not None:
            target["n_ports"] = float(ports)

        session: Session = ctx.obj
        try:
            report = em_manifold_search(
                session.store(),
                target_features=target,
                exclude_template=exclude_template,
                top_k=top_k,
                allow_fake=allow_fake,
            )
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        analogs = report.get("analogs") or []
        typer.echo(f"{len(analogs)} analog(s) (scanned {report.get('n_candidates_scanned', 0)})")
        for item in analogs:
            typer.echo(
                f"  [{item.get('template')}] dist={item.get('distance')}  "
                f"shared={item.get('shared_dims')}  id={item.get('asset_id')}"
            )

    @app.command("knowledge-gap")
    def knowledge_gap_cmd(
        ctx: typer.Context,
        template: Annotated[str | None, typer.Option("--template", help="Restrict to a template family.")] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        top: Annotated[int, typer.Option("--top", help="Maximum recommendations to return.")] = 8,
        json_output: JsonFlag = False,
    ) -> None:
        """Analyze sparse coverage regions and recommend high-value follow-up experiments."""
        from ..service import knowledge_gap_report

        session: Session = ctx.obj
        try:
            report = knowledge_gap_report(
                session.store(),
                template=template,
                allow_fake=allow_fake,
                top_recommendations=top,
            )
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        gaps = report.get("gaps") or []
        anchors = report.get("recommended_anchors") or []
        typer.echo(f"{len(gaps)} gap(s), {len(anchors)} recommended anchor(s)")
        for item in anchors:
            typer.echo(f"  - [{item.get('priority', '?')}] {item.get('reason', item.get('description', item))}")

    @app.command("lineage")
    def lineage_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        run_id: Annotated[str | None, typer.Option("--run-id", help="Restrict timeline to a single run_id.")] = None,
        limit: Annotated[int, typer.Option("--limit", help="Maximum timeline events.")] = 60,
        what_if: Annotated[
            list[str] | None,
            typer.Option("--what-if", help="Parameter delta as KEY=DELTA for first-order preview. Repeatable."),
        ] = None,
        base: Annotated[
            list[str] | None,
            typer.Option("--base", help="Base parameter value as KEY=VAL for --what-if. Repeatable."),
        ] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Show recorded design evolution lineage and optional empirical what-if preview."""
        from ..service import design_lineage_timeline, what_if_preview_service

        session: Session = ctx.obj
        try:
            store = session.store()
            report = design_lineage_timeline(
                store,
                template,
                run_id=run_id,
                limit=limit,
                allow_fake=allow_fake,
            )
            if what_if:
                deltas = _parse_params(what_if)
                base_params = _parse_params(base or [])
                if not base_params:
                    # Fall back to the latest milestone's recorded params when available.
                    for ev in reversed(report.get("milestones") or []):
                        if isinstance(ev.get("params"), dict) and ev["params"]:
                            base_params = {
                                str(k): float(v)
                                for k, v in ev["params"].items()
                                if isinstance(v, (int, float)) and not isinstance(v, bool)
                            }
                            break
                report["what_if"] = what_if_preview_service(
                    store,
                    template,
                    base_params=base_params,
                    deltas=deltas,
                    allow_fake=allow_fake,
                )
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        milestones = report.get("milestones") or []
        typer.echo(f"{template}: {len(milestones)} lineage milestone(s) (total {report.get('n_total', len(milestones))})")
        for ev in milestones[:15]:
            typer.echo(f"  {ev.get('event_time', ev.get('timestamp', ''))}  run={ev.get('run_id', '')}  cost={ev.get('cost')}")
        if "what_if" in report:
            typer.echo("what-if preview computed (derived first-order estimate; not a solver result)")

    @app.command("dossier")
    def dossier_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        run_id: Annotated[str | None, typer.Option("--run-id", help="Restrict dossier to one run_id.")] = None,
        out_dir: Annotated[Path | None, typer.Option("--out-dir", help="Optional folder to write dossier files.")] = None,
        no_latex: Annotated[bool, typer.Option("--no-latex", help="Skip LaTeX tables.")] = False,
        no_svg: Annotated[bool, typer.Option("--no-svg", help="Skip SVG summary chart.")] = False,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Build a reproducible design dossier with markdown, LaTeX tables, SVG summary, and citations."""
        from ..service import auto_dossier_export

        session: Session = ctx.obj
        try:
            report = auto_dossier_export(
                session.store(),
                template,
                run_id=run_id,
                out_dir=out_dir,
                include_latex=not no_latex,
                include_svg=not no_svg,
                allow_fake=allow_fake,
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
            f"dossier {report.get('template')}: points={report.get('n_points', 0)}  "
            f"rules={report.get('n_rules', 0)}  notes={report.get('n_notes', 0)}"
        )
        written = report.get("written_files") or []
        if written:
            typer.echo("wrote: " + ", ".join(str(p) for p in written))

    @app.command("bench-diagnose")
    def bench_diagnose_cmd(
        ctx: typer.Context,
        template: Annotated[str | None, typer.Option("--template", help="Optional template family.")] = None,
        symptom: Annotated[str, typer.Option("--symptom", help="Observed bench issue or symptom.")] = "",
        photo: Annotated[Path | None, typer.Option("--photo", help="Board/connector photo file.")] = None,
        vna_image: Annotated[Path | None, typer.Option("--vna-image", help="VNA plot SVG or image file.")] = None,
        touchstone: Annotated[Path | None, typer.Option("--touchstone", help="Measured Touchstone (.sNp/.ts) file.")] = None,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Run multimodal bench co-diagnosis over photos, VNA plots, and Touchstone measurements."""
        from ..service import bench_diagnose_service

        session: Session = ctx.obj
        try:
            report = bench_diagnose_service(
                session.store(),
                template=template or "",
                symptom=symptom,
                photo_path=photo,
                vna_image_path=vna_image,
                touchstone_path=touchstone,
                allow_fake=allow_fake,
            )
        except (ValueError, FileNotFoundError, RuntimeError, OSError, ImportError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        actions = report.get("checklist") or report.get("actions") or []
        typer.echo(f"bench-diagnose: {len(actions)} check(s)")
        for item in actions[:10]:
            if isinstance(item, dict):
                typer.echo(f"  - [{item.get('priority', '?')}] {item.get('action', item.get('title', item))}")
            else:
                typer.echo(f"  - {item}")

    @app.command("robustness")
    def robustness_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Option("--template", help="Template family, e.g. wilkinson_power_divider.")],
        metric: Annotated[str, typer.Option("--metric", help="Recorded metric name to evaluate flatness on.")] = "s11_max_db",
        radius_pct: Annotated[float, typer.Option("--radius-pct", help="Relative parameter neighborhood radius.")] = 0.08,
        top_k: Annotated[int, typer.Option("--top-k", help="Maximum feasible designs to return.")] = 10,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Compute empirical neighborhood robustness atlas for a template family."""
        from ..service import robustness_atlas_report

        session: Session = ctx.obj
        try:
            report = robustness_atlas_report(
                session.store(),
                template=template,
                metric=metric,
                radius_pct=radius_pct,
                top_k=top_k,
                allow_fake=allow_fake,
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
            f"robustness {report['template']} ({report['metric']}): "
            f"ranked={report['n_ranked']}/{report['n_feasible_candidates']} feasible  "
            f"tiers={report['tier_counts']}"
        )
        for item in report.get("designs") or []:
            typer.echo(
                f"  [{item['robustness_tier']:22s}] score={item['flatness_score']}  "
                f"metric={item['metric_value']}  id={item['asset_id']}"
            )

    @app.command("sparam-hygiene")
    def sparam_hygiene_cmd(
        ctx: typer.Context,
        target: Annotated[str, typer.Argument(help="Local S-parameter file path (.sNp/.ts/.csv) or indexed asset_id.")],
        port_map: Annotated[
            str,
            typer.Option("--port-map", help="Differential port pairing for 4-port files: 12_34 or 13_24."),
        ] = "12_34",
        json_output: JsonFlag = False,
    ) -> None:
        """Audit S-parameter passivity, reciprocity, and sweep hygiene (factual telemetry only)."""
        from ..service import sparam_hygiene_report
        from ..waveforms import is_touchstone_ext

        session: Session = ctx.obj
        candidate = Path(target)
        if candidate.is_dir():
            session.close()
            typer.secho(
                f"error: expected an S-parameter file (.sNp/.ts/.csv) or indexed asset_id, got directory: {target}",
                err=True,
            )
            raise typer.Exit(code=2)
        looks_like_path = (
            "/" in target
            or "\\" in target
            or is_touchstone_ext(candidate.suffix)
            or candidate.suffix.lower() == ".csv"
        )
        if not candidate.is_file() and looks_like_path:
            session.close()
            typer.secho(f"S-parameter file not found: {target}", err=True)
            raise typer.Exit(code=2)
        try:
            if candidate.is_file():
                session.close()
                report = sparam_hygiene_report(None, path=candidate, diff_port_map=port_map)
            else:
                report = sparam_hygiene_report(session.store(), target, diff_port_map=port_map)
        except (KeyError, ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"sparam-hygiene: ports={report.get('n_ports')}  points={report.get('n_points')}  "
            f"max_sv={report.get('max_singular_value')}  max_recip_db={report.get('max_reciprocity_dev_db')}  "
            f"flags={report.get('flags') or []}"
        )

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

    @app.command("compare-parts")
    def compare_parts_cmd(
        ctx: typer.Context,
        names: Annotated[list[str], typer.Argument(help="Two or more part/laminate names to compare.")],
        metrics: Annotated[
            str | None,
            typer.Option("--metrics", help="Comma-separated metric filter (e.g. dk,df,h_mm)."),
        ] = None,
        limit: Annotated[int, typer.Option("--limit", help="Maximum matched assets inspected per part.")] = 20,
        json_output: JsonFlag = False,
    ) -> None:
        """Build a citation-locked side-by-side datasheet/laminate comparison matrix."""
        from ..service import compare_library_parts

        session: Session = ctx.obj
        target_home = session.home or session.config().home
        session.close()
        expanded_names = [part.strip() for raw in names for part in raw.split(",") if part.strip()]
        metric_list = [m.strip() for m in metrics.split(",") if m.strip()] if metrics else None
        try:
            report = compare_library_parts(
                target_home,
                expanded_names,
                metrics=metric_list,
                limit_per_part=limit,
            )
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
            f"compare-parts: parts={report.get('parts') or []}  "
            f"metrics={report.get('metrics') or []}  "
            f"conflicts={len(report.get('conflicts') or [])}"
        )

    @app.command("design-brief")
    def design_brief_cmd(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        band: Annotated[str, typer.Option("--band", help="Optional band range, e.g. 2.3-2.5 GHz.")] = "",
        substrate: Annotated[str, typer.Option("--substrate", help="Optional substrate name.")] = "",
        parts: Annotated[
            str | None,
            typer.Option("--parts", help="Optional comma-separated part/laminate names to compare."),
        ] = None,
        top_k: Annotated[int, typer.Option("--top-k", help="Top entries per section.")] = 5,
        json_output: JsonFlag = False,
    ) -> None:
        """Compose a one-shot pre-simulation design brief with warnings and citations."""
        from ..service import get_design_brief

        session: Session = ctx.obj
        target_home = session.home or session.config().home
        session.close()
        part_names = tuple(p.strip() for p in parts.split(",") if p.strip()) if parts else ()
        try:
            report = get_design_brief(
                target_home,
                template=template,
                band=band,
                substrate=substrate,
                part_names=part_names,
                top_k=top_k,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        except (FileNotFoundError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        if json_output:
            _emit(report, True)
            return
        sections = report.get("sections") or {}
        sec_summary = ", ".join(
            f"{k}={v.get('status') if isinstance(v, dict) else '?'}" for k, v in sections.items()
        )
        typer.echo(
            f"design-brief {report.get('template')}: {sec_summary}  "
            f"warnings={len(report.get('warnings') or [])}  "
            f"citations={len(report.get('citations') or [])}"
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
        hints = build_solver_hints(session.store(), template, limit=limit)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(hints, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if json_output or out is None:
            _emit(hints, True if json_output else False)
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
        targets = build_spec_targets(session.store(), template, limit=limit)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(targets, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        if json_output or out is None:
            _emit(targets, True if json_output else False)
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

    @app.command("diagnose-symptom")
    def diagnose_symptom_cmd(
        ctx: typer.Context,
        sparam: Annotated[Path | None, typer.Option("--sparam", help="Optional Touchstone file for anomaly cues.")] = None,
        symptom: Annotated[str | None, typer.Option("--symptom", help="Symptom keywords.")] = None,
        root_cause: Annotated[str | None, typer.Option("--root-cause", help="Root-cause tag filter.")] = None,
        template: Annotated[str | None, typer.Option("--template", help="Optional template family filter.")] = None,
        adjoint_gradients: Annotated[
            Path | None,
            typer.Option("--adjoint-gradients", help="Optional rfauto-helm gradients.json for direction alignment."),
        ] = None,
        limit: Annotated[int, typer.Option("--limit", help="Max matched items.")] = 10,
        json_output: JsonFlag = False,
    ) -> None:
        """Match failure archetypes, refuted_by edges, and causal Wilson-LCB remediations."""
        from ..family_exchange import diagnose_symptom

        session: Session = ctx.obj
        try:
            adj_payload = _read_json_file(adjoint_gradients) if adjoint_gradients is not None else None
            res = diagnose_symptom(
                session.store(),
                sparam_path=sparam,
                symptom=symptom,
                root_cause=root_cause,
                template=template,
                adjoint_gradients=adj_payload if isinstance(adj_payload, dict) else None,
                limit=limit,
            )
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
            f"diagnose-symptom: archetypes={len(res['matched_archetypes'])}  "
            f"assets={len(res['matching_assets'])}  refuted_edges={len(res['refuted_edges'])}  "
            f"remediations={len(res.get('recommended_remediations') or [])}"
        )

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
        limit: Annotated[int, typer.Option("--limit", help="Max rows per section.")] = 200,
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
        typer.echo(
            f"hygiene-audit: missing_or_corrupt={len(res['missing_or_corrupt'])}  "
            f"convergence_failures={len(res['convergence_failures'])}  "
            f"poison={len(res['poison_samples'])}  "
            f"quarantined={len(res['quarantined_asset_ids'])}  "
            f"physics={res['physics_audit_status']}"
        )

    @app.command("export-trajectories")
    def export_trajectories_cmd(
        ctx: typer.Context,
        out: Annotated[Path, typer.Option("--out", help="Destination JSONL file path.")],
        format: Annotated[str, typer.Option("--format", help="Dataset format: sft or dpo.")] = "sft",
        verified_only: Annotated[
            bool,
            typer.Option(
                "--verified-only/--allow-unverified",
                help="Restrict SFT exports to verified/approved designs only.",
            ),
        ] = True,
        template: Annotated[str | None, typer.Option("--template", help="Optional template_family filter.")] = None,
        limit: Annotated[int | None, typer.Option("--limit", help="Maximum records to emit.")] = None,
        include_notes: Annotated[
            bool,
            typer.Option("--include-notes/--no-notes", help="Include approved design notes as reasoning context."),
        ] = True,
        dedupe: Annotated[
            bool,
            typer.Option(
                "--dedupe/--no-dedupe",
                help="Deduplicate identical parameter-metric evaluations by canonical SHA-256 fingerprint.",
            ),
        ] = True,
        stratify_dpo: Annotated[
            bool,
            typer.Option(
                "--stratify-dpo/--no-stratify-dpo",
                help="Balance DPO pairs round-robin across physical failure modes.",
            ),
        ] = True,
        json_output: JsonFlag = False,
    ) -> None:
        """Export sanitized, provenance-cited SFT/DPO RF design trajectories to JSONL."""
        from ..trajectory_export import TrajectoryExportRefused, export_trajectories

        session: Session = ctx.obj
        try:
            res = export_trajectories(
                session.store(),
                out,
                format=format,
                verified_only=verified_only,
                template=template,
                limit=limit,
                include_notes=include_notes,
                dedupe=dedupe,
                stratify_dpo=stratify_dpo,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        except TrajectoryExportRefused as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(res, True)
            return
        typer.echo(
            f"export-trajectories ({res['format']}): emitted={res['emitted']}  "
            f"deduped={res.get('deduped_count', 0)}  "
            f"excluded_nda={res['excluded_nda']}  excluded_unverified={res['excluded_unverified']}  "
            f"excluded_refuted={res['excluded_refuted']}  -> {res['out_path']}"
        )
