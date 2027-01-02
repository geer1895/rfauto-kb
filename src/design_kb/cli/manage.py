"""Curation, model review, export, evaluation, demo, server, graph, and note CLI commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer

from ..config import LibraryConfig
from .common import (
    JsonFlag,
    Session,
    _emit,
    _n,
    _read_json_file,
)
from .search import _show_note


def _questions(fields: list[str]) -> dict[str, str]:
    questions: dict[str, str] = {}
    for item in fields:
        name, sep, question = item.partition(":")
        if not sep or not name.strip() or not question.strip():
            typer.secho(f'--field takes "<name>: <what to find>", got {item!r}', err=True)
            raise typer.Exit(code=2)
        questions[name.strip()] = question.strip()
    if not questions:
        typer.secho('give at least one --field "<name>: <what to find>"', err=True)
        raise typer.Exit(code=2)
    return questions


def _evidence(items: list[str] | None, json_source: str | None) -> list[dict[str, str]]:
    """Evidence as given on the command line: "<asset id>: <quote>" each, or a JSON list (or a file holding one)."""
    out: list[dict[str, str]] = []
    for item in items or []:
        asset_id, sep, quote = item.partition(":")
        if not sep or not asset_id.strip() or not quote.strip():
            raise typer.BadParameter('evidence is written "<asset id>: <quote>"', param_hint="--evidence")
        out.append({"asset_id": asset_id.strip(), "quote": quote.strip()})
    if json_source:
        src_path = Path(json_source)
        try:
            data = _read_json_file(src_path) if src_path.is_file() else json.loads(json_source)
            parsed = [{"asset_id": str(item["asset_id"]), "quote": str(item.get("quote") or "")} for item in data]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise typer.BadParameter(
                "expected a JSON list of {asset_id, quote}",
                param_hint="--evidence-json",
            ) from exc
        out.extend(parsed)
    if not out:
        raise typer.BadParameter(
            'a note needs evidence: --evidence "<asset id>: <quote>"',
            param_hint="--evidence",
        )
    return out


def _note_summary(note: dict[str, Any]) -> str:
    scope = " · ".join(part for part in (note["scope_template"], note["scope_band"]) if part)
    return f"{note['status']:14s} {note['note_id']}  {note['claim'][:90]}" + (f"   [{scope}]" if scope else "")


def register(
    app: typer.Typer,
    models_app: typer.Typer,
    graph_app: typer.Typer,
    note_app: typer.Typer,
) -> None:
    """Attach management, review, export, evaluation, server, graph, and note commands."""

    @app.command()
    def promote(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="Asset id from `dkb search`, a design or a point.")],
        note: Annotated[str, typer.Option("--note", help="Why this design is good.")] = "",
    ) -> None:
        """Mark a design as good. It then comes first in the prior pack and in a context pack.

        This is your judgement, recorded as yours. The library judges nothing itself.
        """
        session: Session = ctx.obj
        try:
            store = session.store()
            if not store.promote(asset_id, note):
                typer.secho(f"no such asset: {asset_id}", err=True)
                raise typer.Exit(code=1)
            store.commit()
        finally:
            session.close()
        typer.echo(f"promoted {asset_id}" + (f": {note}" if note else ""))

    @app.command()
    def unpromote(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="Asset id from `dkb search`.")],
    ) -> None:
        """Take the mark off a design."""
        session: Session = ctx.obj
        try:
            store = session.store()
            store.unpromote(asset_id)
            store.commit()
        finally:
            session.close()
        typer.echo(f"unpromoted {asset_id}")

    @app.command()
    def caption(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="An image asset id from `dkb search`.")],
        json_output: JsonFlag = False,
    ) -> None:
        r"""Ask the configured vision model to describe a picture. The answer waits for `dkb review approve`.

        Nothing is asked unless a model endpoint is set under \[models] in dkb.toml.
        """
        from ..models import ModelError, provider_from
        from ..review import request_caption

        session: Session = ctx.obj
        try:
            provider = provider_from(session.config(), "vision")
            if provider is None:
                typer.secho(
                    "no model is configured: set chat_base_url and chat_model under [models] in dkb.toml",
                    err=True,
                )
                raise typer.Exit(code=1)
            store = session.store()
            review = request_caption(store, provider, asset_id)
            store.commit()
        except (ValueError, ModelError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(review, True)
        else:
            typer.echo(
                f"review {review.get('review_id', '?')} ({review.get('status', '?')}): "
                f"caption queued for {asset_id}"
            )

    @app.command()
    def extract(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="An asset id from `dkb search`, a passage or a document.")],
        field: Annotated[
            list[str] | None, typer.Option("--field", help='"<name>: <what to find>", repeatable.')
        ] = None,
        json_output: JsonFlag = False,
    ) -> None:
        """Ask the configured model for named fields of a passage. The answer waits for `dkb review approve`.

        A value is kept only if the quote the model gives for it is found in the
        passage, word for word. Everything else is written down as rejected.
        """
        from ..models import ModelError, provider_from
        from ..review import request_extraction

        session: Session = ctx.obj
        try:
            questions = _questions(field or [])
            provider = provider_from(session.config(), "chat")
            if provider is None:
                typer.secho(
                    "no model is configured: set chat_base_url and chat_model under [models] in dkb.toml",
                    err=True,
                )
                raise typer.Exit(code=1)
            store = session.store()
            review = request_extraction(store, provider, asset_id, questions)
            store.commit()
        except (ValueError, ModelError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(review, True)
        else:
            typer.echo(
                f"review {review.get('review_id', '?')} ({review.get('status', '?')}): "
                f"extraction queued for {asset_id} ({len(questions)} field(s))"
            )

    @models_app.command("check")
    def models_check(
        ctx: typer.Context,
        ping: Annotated[bool, typer.Option("--ping", help="Probe configured HTTP endpoints via GET /models.")] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Check configured [models] endpoints, API key env vars, and local ONNX model paths."""
        from ..models import check_models

        session: Session = ctx.obj
        try:
            report = check_models(session.config(), ping=ping)
        finally:
            session.close()
        if json_output:
            _emit(report, True)
        else:
            chat = report["chat"]
            vis = report["vision"]
            typer.echo(
                f"chat:   configured={chat.get('configured')} model={chat.get('model') or '-'} "
                f"base={chat.get('base_url') or '-'}"
            )
            typer.echo(
                f"vision: configured={vis.get('configured')} inherits_chat={vis.get('inherits_chat')} "
                f"model={vis.get('model') or '-'}"
            )
            typer.echo(
                f"vector: {report['vector_encoder'].get('spec') or 'hashing'}  "
                f"reranker: {report['reranker'].get('spec') or 'off'}"
            )
            if report["issues"]:
                typer.echo("issues: " + "; ".join(report["issues"]))
        if not report["ok"]:
            raise typer.Exit(code=1)

    @models_app.command("doctor")
    def models_doctor_cmd(
        ctx: typer.Context,
        json_output: JsonFlag = False,
    ) -> None:
        """Inspect ONNX Runtime providers, local model folders, and optional parsers offline."""
        from ..service import models_doctor_report

        session: Session = ctx.obj
        try:
            report = models_doctor_report(session.config())
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        ort = report["onnxruntime"]
        typer.echo(
            f"onnxruntime: installed={ort['installed']} version={ort.get('version') or '-'} "
            f"configured_provider={ort.get('configured_provider') or 'cpu'} "
            f"available={ort.get('available_providers') or []}"
        )
        vec = report["vector_encoder"]
        rr = report["reranker"]
        typer.echo(
            f"vector_encoder: spec={vec.get('spec') or 'hashing'} exists={vec.get('exists')} "
            f"providers={vec.get('active_providers') or []}"
        )
        if vec.get("error"):
            typer.echo(f"  note: {vec['error']}")
        typer.echo(
            f"reranker: spec={rr.get('spec') or 'off'} exists={rr.get('exists')} "
            f"providers={rr.get('active_providers') or []}"
        )
        if rr.get("error"):
            typer.echo(f"  note: {rr['error']}")
        avail = [k for k, v in report["parsers"].items() if v.get("available")]
        miss = [k for k, v in report["parsers"].items() if not v.get("available")]
        typer.echo(f"parsers available ({len(avail)}): {', '.join(avail) or '-'}")
        typer.echo(f"parsers missing ({len(miss)}): {', '.join(miss) or '-'}")
        for rec in report.get("recommended_extras") or []:
            typer.echo(f"recommended [{rec['extra']}]: {rec['install']}")

    @app.command("compat")
    def compat_cmd(
        ctx: typer.Context,
        folder: Annotated[Path, typer.Argument(help="Folder to inspect strictly read-only.")],
        max_files: Annotated[int, typer.Option("--max-files", help="Maximum number of files to inspect.")] = 50_000,
        json_output: JsonFlag = False,
    ) -> None:
        """Inspect a folder read-only and report connector compatibility and extra hints."""
        from ..service import compat_scan_report

        session: Session = ctx.obj
        session.close()
        report = compat_scan_report(folder, max_files=max_files)
        if json_output:
            _emit(report, True)
            if not report.get("ok"):
                raise typer.Exit(code=1)
            return
        if not report.get("ok"):
            typer.secho(str(report.get("error") or "compatibility scan failed"), err=True)
            raise typer.Exit(code=1)
        typer.echo(
            f"compat: {_n(report['total_files'])} file(s), {_n(report['total_bytes'])} byte(s)"
            + (" [truncated]" if report.get("truncated") else "")
        )
        for cid, info in report.get("by_connector", {}).items():
            exts = ", ".join(info.get("sample_exts") or [])
            typer.echo(
                f"  {cid:18s} {_n(info['count']):>7s}  {info.get('verification_depth', ''):28s}  {exts}"
            )
        cat_exts = report.get("catalog_only_exts") or []
        if cat_exts:
            shown = ", ".join(f"{item['ext']} ({item['count']})" for item in cat_exts[:15])
            typer.echo(f"catalog-only exts: {shown}")
        for rec in report.get("recommended_extras") or []:
            typer.echo(f"recommended [{rec['extra']}]: {rec['install']}  -- {rec['reason']}")


    @app.command()
    def review(
        ctx: typer.Context,
        action: Annotated[str, typer.Argument(help="list | approve | reject")],
        review_id: Annotated[str, typer.Argument(help="A review id, for approve and reject.")] = "",
        reason: Annotated[str, typer.Option("--reason", help="Why it was rejected.")] = "",
        status: Annotated[
            str, typer.Option("--status", help="Only reviews in this state: pending, approved, rejected, failed.")
        ] = "",
    ) -> None:
        """Look over what a model said: list it, let it into the library, or turn it down."""
        from ..review import approve

        session: Session = ctx.obj
        try:
            store = session.store()
            if action == "list":
                _emit(store.list_reviews(status or None), True)
            elif action == "approve" and review_id:
                new_id = approve(store, review_id)
                store.commit()
                if new_id is None:
                    typer.secho(f"nothing pending to approve: {review_id}", err=True)
                    raise typer.Exit(code=1)
                typer.echo(f"approved {review_id}: it is now the asset {new_id}")
            elif action == "reject" and review_id:
                if not store.set_review_status(review_id, "rejected", reason):
                    typer.secho(f"no such review: {review_id}", err=True)
                    raise typer.Exit(code=1)
                store.commit()
                typer.echo(f"rejected {review_id}")
            else:
                typer.secho(
                    "usage: dkb review list | dkb review approve <id> | dkb review reject <id> [--reason ...]",
                    err=True,
                )
                raise typer.Exit(code=2)
        finally:
            session.close()

    @app.command()
    def export(
        ctx: typer.Context,
        out: Annotated[str, typer.Option("--out", help="The pack to write, a .zip.")],
        root: Annotated[str | None, typer.Option("--root", help="One root by name.")] = None,
        query: Annotated[str | None, typer.Option("--query", help="Only what a search returns.")] = None,
        asset_id: Annotated[list[str] | None, typer.Option("--id", help="One asset id. Repeatable.")] = None,
        limit: Annotated[int, typer.Option("--limit", help="At most this many assets.")] = 200000,
        force: Annotated[bool, typer.Option("--force", help="Write even when the check still finds something.")] = False,
    ) -> None:
        """Write a shareable pack: the assets, scrubbed and checked, with a small library holding only them.

        A root marked NDA never leaves. The pack is refused while the check still
        recognises a user folder, an address, a mail address or a secret in it.
        """
        from ..export import ExportRefused
        from ..export import export as export_pack

        session: Session = ctx.obj
        try:
            manifest = export_pack(
                session.store(),
                Path(out),
                root=root,
                query=query,
                asset_ids=asset_id or None,
                limit=limit,
                force=force,
            )
        except (ExportRefused, ValueError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        typer.echo(
            f"wrote {out}: {manifest['n_assets']} asset(s); check found {manifest['check']['findings']} left; "
            f"skipped {manifest['skipped']}"
        )

    @app.command("export-dataset")
    def export_dataset(
        ctx: typer.Context,
        template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
        out: Annotated[str, typer.Option("--out", help="A new folder for the dataset.")],
        format: Annotated[str, typer.Option("--format", help="jsonl (always works) or parquet (needs pyarrow).")] = "jsonl",
        split_by: Annotated[str, typer.Option("--split-by", help="Group the split by run or by study.")] = "run",
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        fractions: Annotated[
            tuple[float, float, float], typer.Option("--fractions", help="train val test, e.g. 0.7 0.15 0.15.")
        ] = (0.7, 0.15, 0.15),
        seed: Annotated[int, typer.Option("--seed", help="Makes the split the same every time.")] = 0,
        points: Annotated[
            str, typer.Option("--points", help="trials (single evaluations), runs (whole runs with several metrics), or both.")
        ] = "trials",
    ) -> None:
        """Write a training set for a surrogate model: one row per evaluation, split by whole runs.

        No run lands in two splits, so a model cannot be tested on its own
        training trajectories. A dataset card sits next to the data. Nothing is
        written while the privacy check still recognises a user folder, an
        address or a secret in the rows.
        """
        from ..dataset_export import DatasetRefused
        from ..dataset_export import export_dataset as write_dataset

        session: Session = ctx.obj
        try:
            result = write_dataset(
                session.store(),
                Path(out),
                template=template,
                format=format,
                split_by=split_by,
                real_only=not allow_fake,
                fractions=fractions,
                seed=seed,
                points=points,
            )
        except (DatasetRefused, ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        parts = "  ".join(
            f"{name} {info['rows']:,} rows in {info['groups']} group(s)"
            for name, info in result["splits"].items()
        )
        typer.echo(f"wrote {out}: {result['rows']:,} row(s) of {template}  {parts}")


    @app.command()
    def demo(
        ctx: typer.Context,
        folder: Annotated[
            Path | None, typer.Option("--folder", help="Where to write the samples. Must be new or empty.")
        ] = None,
        library: Annotated[
            Path | None, typer.Option("--library", help="A library for the demo alone. Default: <folder>-library.")
        ] = None,
        k: Annotated[int, typer.Option("--k", help="The expected hit must be among the first k.")] = 5,
        min_recall: Annotated[float, typer.Option("--min-recall", help="The share of cases that must be answered.")] = 0.9,
        json_output: JsonFlag = False,
    ) -> None:
        """Try the package in two commands: sample files, a library of their own, and a scored evaluation.

        Nothing goes into your own library. Delete the two folders afterwards and
        nothing is left.
        """
        from ..demo import run_demo

        session: Session = ctx.obj
        folder = folder or Path("dkb-demo")
        library = library or folder.with_name(folder.name + "-library")
        config = LibraryConfig.load(library)
        try:
            result = run_demo(config, folder, k=k, min_recall=min_recall)
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit(result, True)
        else:
            scan = result["scan"]
            typer.echo(f"wrote {result['files_written']} sample files into {result['folder']}")
            typer.echo(f"library: {result['library']}")
            typer.echo(
                f"scan: {scan['seen']} seen, {scan['ok']} read, {scan['empty']} empty, "
                f"{scan['degraded']} unreadable, {scan['failed']} failed, in {scan['seconds']} s"
            )
            ev = result["evaluation"]
            recall = ev.get("recall_at_k")
            recall_s = f"{recall:.2f}" if isinstance(recall, (int, float)) else "n/a"
            typer.echo(
                f"eval: {ev['scored']}/{ev['cases']} scored, "
                f"recall@{ev['k']}={recall_s}, mrr={ev.get('mrr')}"
            )
            skipped_n = int(ev.get("skipped") or 0)
            if skipped_n > 0:
                extras_list = result.get("missing_extras") or []
                hint = result.get("missing_extras_hint") or ""
                extra_txt = (
                    f"missing extra [{','.join(extras_list)}]"
                    if extras_list
                    else "; ".join(result.get("skipped_reasons") or [])
                )
                suffix = f"; install from checkout: {hint}" if hint else ""
                typer.echo(f"note: {skipped_n} case(s) skipped ({extra_txt}{suffix})")
            typer.echo(f"\ntry it:  dkb --home '{result['library']}' search \"isolation resistor\"")
            typer.echo(f"         dkb --home '{result['library']}' context \"WD-2242 divider @2.4GHz\"")
        if not result["passed"]:
            raise typer.Exit(code=1)

    @app.command()
    def mcp(
        ctx: typer.Context,
        home: Annotated[Path | None, typer.Option("--home", help="Library folder.")] = None,
        transport: Annotated[str, typer.Option("--transport", help="stdio | http")] = "stdio",
        host: Annotated[str, typer.Option("--host", help="http only. Loopback by default.")] = "127.0.0.1",
        port: Annotated[int, typer.Option("--port", help="http only.")] = 8765,
        profile: Annotated[
            str,
            typer.Option("--profile", help="Tool profile: compact (7 core tools, default) | full (all tools)."),
        ] = "compact",
        print_config: Annotated[
            bool, typer.Option("--print-config", help="Print a client registration snippet and exit.")
        ] = False,
    ) -> None:
        """Serve the library to MCP clients (agents, IDEs, web front ends)."""
        from .. import mcp_server

        session: Session = ctx.obj
        if profile not in ("compact", "full"):
            typer.secho(f"invalid --profile: {profile!r} (expected compact or full)", err=True)
            raise typer.Exit(code=2)
        try:
            mcp_server.main(
                [
                    *(["--home", str(home or session.home)] if (home or session.home) else []),
                    "--transport", transport,
                    "--host", host,
                    "--port", str(port),
                    "--profile", profile,
                    *(["--print-config"] if print_config else []),
                ]
            )
        finally:
            session.close()

    @app.command()
    def serve(
        ctx: typer.Context,
        home: Annotated[Path | None, typer.Option("--home", help="Library folder.")] = None,
        host: Annotated[str, typer.Option("--host", help="Bind host. Loopback by default.")] = "127.0.0.1",
        port: Annotated[int, typer.Option("--port", help="HTTP port.")] = 8780,
    ) -> None:
        """Serve a minimal read-only local web UI for search and inspection."""
        from ..web import serve_http

        session: Session = ctx.obj
        try:
            target_home = home or session.home or session.config().home
            serve_http(target_home, host=host, port=port)
        finally:
            session.close()

    # ------------------------------------------------------- relations between assets
    @graph_app.command("build")
    def graph_build(
        ctx: typer.Context,
        asset_id: Annotated[
            list[str] | None, typer.Option("--id", help="Only the relations of these assets. Repeatable.")
        ] = None,
    ) -> None:
        """Derive the relations between assets from what they record.

        A scan does this for whatever it writes. Without --id every relation is
        cleared and made again from the assets: what to run on a library made
        before relations existed, or after a connector changed what it records.
        """
        from ..graph import RELATIONS
        from ..graph import build as build_graph

        session: Session = ctx.obj
        try:
            result = build_graph(session.store(), asset_ids=asset_id or None)
        finally:
            session.close()
        typer.echo(
            f"{'re-made' if result['partial'] else 'made'} {result['edges']:,} relation(s) "
            f"in {result['seconds']} s"
        )
        for rel, count in sorted(result["by_rel"].items(), key=lambda item: -item[1]):
            typer.echo(f"  {rel:16s} {count:>9,}  {RELATIONS.get(rel, '')}")

    @graph_app.command("stats")
    def graph_stats(ctx: typer.Context, json_output: JsonFlag = False) -> None:
        """How many relations there are of each kind, and which assets have none."""
        from ..graph import RELATIONS, stats

        session: Session = ctx.obj
        try:
            found = stats(session.store())
        finally:
            session.close()
        if json_output:
            _emit(found, True)
            return
        typer.echo(f"{found['edges']:,} relation(s) between {found['nodes']:,} ids")
        for rel, count in sorted(found["by_rel"].items(), key=lambda item: -item[1]):
            typer.echo(f"  {rel:16s} {count:>9,}  {RELATIONS.get(rel, '')}")
        if found["unlinked_by_kind"]:
            typer.echo(
                "no relation at all: "
                + ", ".join(f"{kind} {_n(count)}" for kind, count in found["unlinked_by_kind"].items())
            )

    @graph_app.command("neighbors")
    def graph_neighbors(
        ctx: typer.Context,
        asset_id: Annotated[list[str], typer.Argument(help="Asset id(s) to start from.")],
        hops: Annotated[int, typer.Option("--hops", help="How many relations to follow (1 to 3).")] = 1,
        limit: Annotated[int, typer.Option("--limit", help="At most this many ids.")] = 200,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print JSON.")] = True,
    ) -> None:
        """What the relations lead to, each id with how it was reached."""
        from ..graph import neighbors

        session: Session = ctx.obj
        try:
            found = neighbors(session.store(), asset_id, hops=max(1, min(hops, 3)), limit=max(1, limit))
        finally:
            session.close()
        if json_output:
            _emit(found, True)
            return
        for node in found["nodes"]:
            typer.echo(f"{'  ' * node['hops']}[{node['kind']}] {node['title'][:100]}  {node['why']}")
            typer.echo(f"{'  ' * node['hops']}  id={node['id']}")
        for note in found["notes"]:
            typer.echo(f"note {note['note_id']}: {note['claim']}")

    @graph_app.command("show")
    def graph_show(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="Asset id from `dkb search`.")],
        hops: Annotated[int, typer.Option("--hops", help="2 also lists runs of the same template family.")] = 1,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the links as JSON.")] = True,
    ) -> None:
        """What an asset states about itself: its points, its family, the document it sits in.

        Read from the asset's own record, not from the relations; `dkb graph
        neighbors` walks the relations.
        """
        from ..context import neighborhood

        session: Session = ctx.obj
        try:
            data = neighborhood(session.store(), asset_id, hops=max(1, min(hops, 2)))
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        _emit(data, json_output)

    @graph_app.command("explain")
    def graph_explain(
        ctx: typer.Context,
        src_id: Annotated[str, typer.Argument(help="Starting asset or note id.")],
        dst_id: Annotated[str, typer.Argument(help="Target asset or note id.")],
        max_hops: Annotated[int, typer.Option("--max-hops", help="Maximum hops to search.")] = 4,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print JSON.")] = True,
    ) -> None:
        """Find and explain the shortest relation path between two assets."""
        from ..service import explain_asset_path

        session: Session = ctx.obj
        try:
            data = explain_asset_path(session.store(), src_id, dst_id, max_hops=max(0, max_hops))
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(data, True)
            return
        if not data.get("found"):
            typer.echo(f"no path found between {src_id} and {dst_id} within {max(0, max_hops)} hop(s)")
            return
        typer.echo(f"hops={data['hops']}  {data['summary']}")

    # ----------------------------------------------------------------- design notes
    @note_app.command("add")
    def note_add(
        ctx: typer.Context,
        claim: Annotated[str, typer.Argument(help="What was learned, in one or two sentences.")],
        evidence: Annotated[
            list[str] | None,
            typer.Option("--evidence", "-e", help='A quote and where it is: "<asset id>: <quote>". Repeatable.'),
        ] = None,
        evidence_json: Annotated[
            str | None, typer.Option("--evidence-json", help="A JSON list of {asset_id, quote}, or a file holding one.")
        ] = None,
        template: Annotated[str | None, typer.Option("--template", help="Template family this is about.")] = None,
        band: Annotated[str | None, typer.Option("--band", help='Band this holds for, e.g. "2.3-2.5".')] = None,
    ) -> None:
        """Record what was learned, with the evidence for it.

        Every quote must appear word for word in the asset it cites; one that
        does not and nothing is written. A note entered here stands as yours.
        """
        from ..memory import NoteRejected, add_note

        session: Session = ctx.obj
        try:
            items = _evidence(evidence, evidence_json)
            store = session.store()
            note = add_note(store, claim, items, scope_template=template or "", scope_band=band or "")
            store.commit()
        except NoteRejected as exc:
            typer.secho(str(exc), err=True)
            for item in exc.verification["items"]:
                if not item["ok"]:
                    typer.secho(f"  {item['index']}. {item['asset_id'] or '(no id)'}: {item['reason']}", err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        typer.echo(f"recorded {note['note_id']}: {note['status']}, {len(note['evidence'])} quote(s) verified")

    @note_app.command("list")
    def note_list(
        ctx: typer.Context,
        status: Annotated[
            str | None, typer.Option("--status", help="pending_review, approved, rejected, superseded.")
        ] = None,
        template: Annotated[str | None, typer.Option("--template", help="Notes scoped to this template family.")] = None,
        retired: Annotated[bool, typer.Option("--retired", help="Include superseded notes.")] = False,
        json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
    ) -> None:
        """The design notes on record. Superseded ones are left out unless asked for."""
        session: Session = ctx.obj
        try:
            found = session.store().list_notes(status=status, scope_template=template, retired=retired)
        finally:
            session.close()
        if json_output:
            _emit(found, True)
            return
        if not found:
            typer.echo("no notes" + (" in this state" if status else ""))
        for note in found:
            typer.echo(_note_summary(note))

    @note_app.command("show")
    def note_show(
        ctx: typer.Context,
        note_id: Annotated[str, typer.Argument(help="A note id from `dkb note list`.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Show one note with its evidence."""
        session: Session = ctx.obj
        try:
            _show_note(session, note_id, json_output)
        finally:
            session.close()

    @note_app.command("approve")
    def note_approve(
        ctx: typer.Context,
        note_id: Annotated[str, typer.Argument(help="A note id from `dkb note list`.")],
        reason: Annotated[str, typer.Option("--reason", help="Why you stand behind it.")] = "",
    ) -> None:
        """Let a note take part: you stand behind its evidence. It is then linked to what it cites."""
        from ..memory import approve_note

        session: Session = ctx.obj
        try:
            store = session.store()
            approve_note(store, note_id, reason=reason)
            store.commit()
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        typer.echo(f"approved {note_id}: it now takes part")

    @note_app.command("reject")
    def note_reject(
        ctx: typer.Context,
        note_id: Annotated[str, typer.Argument(help="A note id from `dkb note list`.")],
        reason: Annotated[str, typer.Option("--reason", help="Why it was turned down.")] = "",
    ) -> None:
        """Turn a note down. It stays on record and takes no part."""
        from ..memory import reject_note

        session: Session = ctx.obj
        try:
            store = session.store()
            reject_note(store, note_id, reason=reason)
            store.commit()
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        typer.echo(f"rejected {note_id}")

    @note_app.command("supersede")
    def note_supersede(
        ctx: typer.Context,
        note_id: Annotated[str, typer.Argument(help="The note that no longer holds.")],
        claim: Annotated[str, typer.Argument(help="What holds now.")],
        evidence: Annotated[
            list[str] | None,
            typer.Option("--evidence", "-e", help='A quote and where it is: "<asset id>: <quote>". Repeatable.'),
        ] = None,
        evidence_json: Annotated[
            str | None, typer.Option("--evidence-json", help="A JSON list of {asset_id, quote}, or a file holding one.")
        ] = None,
        template: Annotated[str | None, typer.Option("--template", help="Template family this is about.")] = None,
        band: Annotated[str | None, typer.Option("--band", help='Band this holds for, e.g. "2.3-2.5".')] = None,
        reason: Annotated[str, typer.Option("--reason", help="What overturned the old note.")] = "",
    ) -> None:
        """Replace a note. The old one stays on record, marked superseded, and stops taking part."""
        from ..memory import NoteRejected, supersede

        session: Session = ctx.obj
        try:
            items = _evidence(evidence, evidence_json)
            store = session.store()
            result = supersede(
                store,
                note_id,
                claim,
                items,
                scope_template=template or "",
                scope_band=band or "",
                reason=reason,
            )
            store.commit()
        except NoteRejected as exc:
            typer.secho(str(exc), err=True)
            typer.secho("the old note was left as it was", err=True)
            raise typer.Exit(code=1) from exc
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        typer.echo(f"note {note_id} is superseded by {result['new']['note_id']}")


    # ------------------------------------------------------- feature flags
    features_app = typer.Typer(
        no_args_is_help=True,
        help="Inspect and toggle [features] flags in dkb.toml.",
    )

    @features_app.command("list")
    def features_list_cmd(ctx: typer.Context, json_output: JsonFlag = False) -> None:
        """List all feature flags with effective enabled state and availability."""
        from ..service import list_features_status

        session: Session = ctx.obj
        try:
            items = list_features_status(session.config())
        finally:
            session.close()
        if json_output:
            _emit(items, True)
            return
        for item in items:
            state = "on " if item["enabled"] else "off"
            avail = "avail" if item["available"] else f"missing:{','.join(item['missing_extras'])}"
            typer.echo(f"  {item['feature_id']:24s} {state}  [{item['source']}]  {avail}")

    @features_app.command("enable")
    def features_enable_cmd(
        ctx: typer.Context,
        feature_id: Annotated[str, typer.Argument(help="Feature id from `dkb features list`.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Enable a feature flag and persist it under [features] in dkb.toml."""
        session: Session = ctx.obj
        try:
            cfg = session.config()
            cfg.set_feature(feature_id, True)
            cfg.save()
        except (KeyError, ValueError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        payload = {"feature_id": feature_id, "enabled": True, "path": str(cfg.path)}
        if json_output:
            _emit(payload, True)
        else:
            typer.echo(f"enabled {feature_id} in {cfg.path}")

    @features_app.command("disable")
    def features_disable_cmd(
        ctx: typer.Context,
        feature_id: Annotated[str, typer.Argument(help="Feature id from `dkb features list`.")],
        json_output: JsonFlag = False,
    ) -> None:
        """Disable a feature flag and persist it under [features] in dkb.toml."""
        session: Session = ctx.obj
        try:
            cfg = session.config()
            cfg.set_feature(feature_id, False)
            cfg.save()
        except (KeyError, ValueError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        payload = {"feature_id": feature_id, "enabled": False, "path": str(cfg.path)}
        if json_output:
            _emit(payload, True)
        else:
            typer.echo(f"disabled {feature_id} in {cfg.path}")

    app.add_typer(features_app, name="features")

    # ------------------------------------------------------- derived index rebuilds
    @app.command("rebuild-context")
    def rebuild_context_cmd(
        ctx: typer.Context,
        max_chars: Annotated[int, typer.Option("--max-chars", help="Maximum asset text length to backfill.")] = 450,
        limit: Annotated[int | None, typer.Option("--limit", help="Maximum assets to scan.")] = None,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print summary as JSON.")] = True,
    ) -> None:
        """Backfill same-file context preambles and refresh FTS for short sections/tables."""
        from ..service import backfill_context

        session: Session = ctx.obj
        try:
            report = backfill_context(session.store(), max_text_chars=max_chars, limit=limit)
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"scanned {_n(report['scanned'])}  updated {_n(report['updated'])}  skipped {_n(report['skipped'])}"
        )

    @app.command("rebuild-index")
    def rebuild_index_cmd(
        ctx: typer.Context,
        backend: Annotated[
            str,
            typer.Option("--backend", help="flat | usearch | sqlite-vec (empty for auto)."),
        ] = "",
        encoder: Annotated[
            str | None,
            typer.Option("--encoder", help="Stored encoder name (defaults to configured encoder or first stored)."),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print index health report as JSON.")] = True,
    ) -> None:
        """Force-rebuild the derived vector index file for an encoder."""
        from ..vector_index import build_vector_index

        session: Session = ctx.obj
        try:
            store = session.store()
            enc_name = (encoder or "").strip()
            if not enc_name:
                cfg = session.config()
                spec = (cfg.models.vector_encoder or "").strip()
                if spec:
                    from ..vectors import encoder_cached

                    prov = cfg.models.onnx_provider
                    enc_name = (encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)).name
                else:
                    row = store.conn.execute("SELECT encoder FROM asset_vectors LIMIT 1").fetchone()
                    enc_name = str(row[0]) if row else "hashing"
            report = build_vector_index(store, enc_name, backend_spec=backend)
        except (ImportError, ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"backend={report.get('backend')}  encoder={report.get('encoder')}  "
            f"count={_n(report.get('count', 0))}  dim={report.get('dim', 0)}"
        )


# ---------------------------------------------------------------------------
# dedup subcommands (merged from cli_dedup.py)
# ---------------------------------------------------------------------------
dedup_app = typer.Typer(
    no_args_is_help=True,
    help="Copies of one text across folders: look at them, or mark the asset that stands for them.",
)


def _dedup_settings(
    session: Session, similarity: float | None, min_chars: int | None
) -> tuple[float, int]:
    config = session.config().dedup
    agree = float(config.similarity if similarity is None else similarity)
    short = int(config.min_chars if min_chars is None else min_chars)
    return agree, short


@dedup_app.command("report")
def dedup_report_cmd(
    ctx: typer.Context,
    json_output: JsonFlag = False,
    similarity: Annotated[
        float | None,
        typer.Option(
            "--similarity",
            help="Share of distinct words two texts must hold in common to count as copies. "
            "Default: [dedup] similarity.",
            min=0.5,
            max=1.0,
        ),
    ] = None,
    min_chars: Annotated[
        int | None,
        typer.Option(
            "--min-chars",
            help="Compare for nearness only texts at least this long; shorter ones group only as exact "
            "copies. Default: [dedup] min_chars.",
            min=0,
        ),
    ] = None,
    kind: Annotated[
        list[str] | None,
        typer.Option("--kind", help="Only this asset kind. Repeatable. Default: every kind."),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", help="How many of the largest clusters to show.", min=0),
    ] = 20,
    include_nda: Annotated[
        bool,
        typer.Option("--include-nda", help="Local CLI only: include roots marked --nda in exact file duplicate stats."),
    ] = False,
) -> None:
    """Find the copies among the library's texts and show the largest clusters.

    Reads the library; never writes.
    """
    from ..dedup import find_duplicates, report_text, report_to_dict

    session: Session = ctx.obj
    try:
        agree, short = _dedup_settings(session, similarity, min_chars)
        store = session.store()
        found = find_duplicates(
            store, similarity=agree, min_chars=short, kinds=kind or None, include_nda=include_nda
        )
        if json_output:
            data = report_to_dict(found)
            if isinstance(data.get("clusters"), list):
                data["clusters"] = data["clusters"][:limit]
            _emit(data, True)
        else:
            typer.echo(report_text(found, store, limit=limit))
    finally:
        if hasattr(session, "close"):
            session.close()


@dedup_app.command("mark")
def dedup_mark_cmd(
    ctx: typer.Context,
    json_output: JsonFlag = False,
    similarity: Annotated[
        float | None,
        typer.Option(
            "--similarity",
            help="Share of distinct words two texts must hold in common to count as copies. "
            "Default: [dedup] similarity.",
            min=0.5,
            max=1.0,
        ),
    ] = None,
    min_chars: Annotated[
        int | None,
        typer.Option(
            "--min-chars",
            help="Compare for nearness only texts at least this long; shorter ones group only as exact "
            "copies. Default: [dedup] min_chars.",
            min=0,
        ),
    ] = None,
    kind: Annotated[
        list[str] | None,
        typer.Option("--kind", help="Only this asset kind. Repeatable. Default: every kind."),
    ] = None,
) -> None:
    """Find the copies and write which asset stands for each, replacing the marks of the kinds covered.

    The ``near_duplicate_of`` relations are made again from what was written.
    """
    from ..dedup import find_duplicates, mark_duplicates
    from ..graph import index_duplicates

    session: Session = ctx.obj
    try:
        agree, short = _dedup_settings(session, similarity, min_chars)
        store = session.store()
        found = find_duplicates(store, similarity=agree, min_chars=short, kinds=kind or None)
        written = mark_duplicates(store, found)
        written["relations"] = index_duplicates(store)
    finally:
        if hasattr(session, "close"):
            session.close()
    if json_output:
        _emit(
            {
                "similarity": agree,
                "min_chars": short,
                "kinds": found.kinds,
                "described": found.described,
                "skipped_short": found.skipped_short,
                "short_groups": found.short_groups,
                "seconds": found.seconds,
                **written,
            },
            True,
        )
    else:
        typer.echo(
            f"marked {written['copies']:,} copies of {written['clusters']:,} assets "
            f"in {found.seconds:.1f} s"
        )
