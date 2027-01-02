"""Ingestion, root management, on-demand reading, and index-rebuild CLI commands."""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any

import typer

from .. import __version__
from ..config import LibraryConfig, RootConfig
from .common import EMBED_KINDS, JsonFlag, Session, _emit, _n, _print


def _format_scan(report: dict[str, Any]) -> str:
    head = (
        f"{report['root']}: seen {_n(report['seen'])}  skipped {_n(report['skipped'])}  "
        f"ok {_n(report['ok'])}  empty {_n(report['empty'])}  "
        f"degraded {_n(report.get('degraded', 0))}  failed {_n(report['failed'])}"
    )
    tail = (
        f"  too_large {_n(report['too_large'])}  missing {_n(report['missing'])}  "
        f"claimed {_n(report.get('claimed', 0))}  ignored {_n(report.get('ignored', 0))}  "
        f"assets written {_n(report['assets_written'])}  "
        f"hashed {report['bytes_hashed'] / 1e6:.1f} MB  in {report['seconds']} s"
    )
    note = "" if report["complete"] else "  (partial scan: missing files were not checked)"
    if report.get("guarded"):
        note += "  [write-protected during this scan]"
    if report["dry_run"]:
        tail = f"  would process {_n(report['would_process'])}  in {report['seconds']} s"
    lines = [head + tail + note]
    if report.get("interrupted"):
        lines.append("  interrupted: checkpointed WAL cleanly; re-run dkb scan to resume.")
    missing_extra = report.get("missing_extra_files") or {}
    if int(missing_extra.get("count") or 0) > 0:
        exts = ", ".join(
            f".{ext} {cnt}" for ext, cnt in sorted((missing_extra.get("extensions") or {}).items())
        )
        extras_list = ",".join(missing_extra.get("extras") or [])
        lines.append(
            f"  note: {_n(int(missing_extra['count']))} file(s) stayed at L0 "
            f"(missing extra [{extras_list}]: {exts}); "
            f"install from checkout: {missing_extra.get('install_hint', '')}"
        )
    return "\n".join(lines)


def register(app: typer.Typer, roots_app: typer.Typer) -> None:
    """Attach ingestion and root-management commands."""

    @app.command()
    def init(ctx: typer.Context) -> None:
        """Create the library folder, its database and a default config file."""
        session: Session = ctx.obj
        try:
            config = session.config()
            config.home.mkdir(parents=True, exist_ok=True)
            session.store(suppress_hint=True)
            if not config.path.exists():
                config.save()
            typer.echo(f"library ready at {config.home}")
        finally:
            session.close()

    @app.command()
    def doctor(ctx: typer.Context, json_output: JsonFlag = False) -> None:
        """Check that this Python can run design-kb, and list the loaded connectors."""
        _ = json_output  # doctor always emits JSON; accept --json for CLI parity
        session: Session = ctx.obj
        try:
            fts5 = False
            try:
                probe = sqlite3.connect(":memory:")
                probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
                fts5 = True
            except sqlite3.OperationalError:
                pass
            cfg = session.config()
            from ..connectors import default_registry, probe_extras

            registry = default_registry(cfg.connectors_disabled)
            optional_extras = probe_extras()
            warnings: list[str] = []
            ocr_warn = optional_extras.get("ocr", {}).get("warning")
            if ocr_warn:
                warnings.append(ocr_warn)
            _print(
                {
                    "design_kb": __version__,
                    "python": sys.version.split()[0],
                    "sqlite": sqlite3.sqlite_version,
                    "fts5": fts5,
                    "library": str(cfg.home),
                    "config_exists": cfg.path.is_file(),
                    "optional_extras": optional_extras,
                    "warnings": warnings,
                    "connectors": [
                        {"id": plugin.id, "version": plugin.version, "extensions": list(plugin.extensions)}
                        for plugin in registry.all()
                    ],
                }
            )
            if not fts5:
                typer.secho("FTS5 is missing: search will not work with this Python.", err=True)
                raise typer.Exit(code=1)
        finally:
            session.close()

    @roots_app.command("add")
    def root_add(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Short name used in commands.")],
        path: Annotated[Path, typer.Argument(help="Folder to scan. Only ever read.")],
        exclude: Annotated[
            list[str] | None,
            typer.Option("--exclude", help="Glob to skip, relative to the root. Repeatable."),
        ] = None,
        nda: Annotated[bool, typer.Option("--nda", help="Mark as sensitive: never exported.")] = False,
    ) -> None:
        """Register a folder to scan."""
        session: Session = ctx.obj
        try:
            config = session.config()
            if not path.is_dir():
                typer.secho(f"not a folder: {path}", err=True)
                if Path(name).is_dir():
                    typer.secho(
                        f'hint: arguments look swapped; run: dkb root add {path} "{name}"',
                        err=True,
                    )
                else:
                    typer.secho(
                        f"hint: pass an existing folder path: dkb root add {name} <path>",
                        err=True,
                    )
                raise typer.Exit(code=1)
            root = RootConfig(name=name, path=path.resolve(), exclude=list(exclude or []), nda=nda)
            config.roots = [r for r in config.roots if r.name != name] + [root]
            config.save()
            typer.echo(f"root '{name}' -> {root.path}")
        finally:
            session.close()

    @roots_app.command("list")
    def root_list(ctx: typer.Context, json_output: JsonFlag = False) -> None:
        """Show registered folders."""
        session: Session = ctx.obj
        try:
            config: LibraryConfig = session.config()
            roots = [root.to_dict() for root in config.roots]
            if json_output:
                _emit(roots, True)
                return
            if not roots:
                typer.echo("no roots. add one with: dkb root add NAME PATH")
            for root in roots:
                marks = []
                if root["nda"]:
                    marks.append("nda")
                if root["exclude"]:
                    marks.append(f"exclude {len(root['exclude'])} pattern(s)")
                typer.echo(f"{root['name']:24s} {root['path']}{'  [' + ', '.join(marks) + ']' if marks else ''}")
        finally:
            session.close()

    @roots_app.command("remove")
    def root_remove(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Root name.")],
    ) -> None:
        """Forget a folder and delete everything indexed from it."""
        session: Session = ctx.obj
        try:
            config = session.config()
            if config.root(name) is None:
                typer.secho(f"unknown root: {name}", err=True)
                if config.roots:
                    names = ", ".join(r.name for r in config.roots)
                    typer.secho(f"hint: registered roots: {names}", err=True)
                else:
                    typer.secho("hint: no roots registered yet; run: dkb root add <name> <path>", err=True)
                raise typer.Exit(code=1)
            removed = session.store().delete_root(name)
            session.close()
            config.roots = [r for r in config.roots if r.name != name]
            config.save()
            typer.echo(f"removed root '{name}' and {_n(removed)} file records")
        finally:
            session.close()

    @app.command()
    def scan(
        ctx: typer.Context,
        root: Annotated[str | None, typer.Argument(help="Root name; default: every root.")] = None,
        dry_run: Annotated[bool, typer.Option("--dry-run", help="Report what would change.")] = False,
        limit: Annotated[int | None, typer.Option("--limit", help="Stop after N processed files.")] = None,
        force: Annotated[bool, typer.Option("--force", help="Re-extract even unchanged files.")] = False,
        no_guard: Annotated[
            bool,
            typer.Option("--no-guard", help="Do not make this process unable to write into the roots."),
        ] = False,
        embed_missing: Annotated[
            bool,
            typer.Option("--embed", help="After scanning, compute vectors for any newly added text assets."),
        ] = False,
        workers: Annotated[
            int,
            typer.Option("--workers", help="Parallel file extraction threads (1-8; SQLite writes stay on main thread)."),
        ] = 1,
        fast: Annotated[
            bool,
            typer.Option(
                "--fast",
                help="Fast local scan: disables OCR and uses min(4, cpu_count) workers when --workers is 1.",
            ),
        ] = False,
        ocr: Annotated[
            bool | None,
            typer.Option("--ocr/--no-ocr", help="Override [ingest].ocr for this scan only."),
        ] = None,
        json_output: JsonFlag = False,
    ) -> None:
        """Scan roots and update the library. Interrupting and re-running is safe.

        While a root is being scanned this process cannot create, change, rename or
        delete anything inside it, not even by accident through a connector.
        """
        from ..connectors import default_registry
        from ..pipeline import Ingestor

        session: Session = ctx.obj
        try:
            config = session.config()
            if root is None and not config.roots:
                db_exists = (config.home / "dkb.sqlite3").is_file()
                toml_exists = (config.home / "dkb.toml").is_file()
                if not db_exists and not toml_exists:
                    session.hint_if_missing_library()
                    typer.secho(
                        f"error: no initialized library at {config.home}; run 'dkb --home {config.home} init' and 'dkb --home {config.home} root add <name> <path>' first.",
                        err=True,
                    )
                    raise typer.Exit(code=2)
            registry = default_registry(config.connectors_disabled)
            if root is not None and config.root(root) is None:
                typer.secho(f"unknown root: {root}", err=True)
                root_path = Path(root)
                if root_path.is_dir():
                    resolved_input = root_path.resolve()
                    matched = next(
                        (r for r in config.roots if Path(r.path).resolve() == resolved_input),
                        None,
                    )
                    if matched is not None:
                        typer.secho(
                            f"hint: '{root}' is a folder path matching registered root '{matched.name}'; run: dkb scan {matched.name}",
                            err=True,
                        )
                    else:
                        typer.secho(
                            f'hint: \'{root}\' is a folder path, not a registered root name; run: dkb root add <name> "{root}" then dkb scan <name>',
                            err=True,
                        )
                elif config.roots:
                    names = ", ".join(r.name for r in config.roots)
                    typer.secho(f"hint: registered roots: {names}", err=True)
                else:
                    typer.secho(
                        "hint: no roots registered yet; run: dkb root add <name> <path>",
                        err=True,
                    )
                raise typer.Exit(code=1)
            ingest_cfg = config.ingest
            if ocr is not None:
                ingest_cfg = replace(ingest_cfg, ocr=ocr)
            elif fast:
                ingest_cfg = replace(ingest_cfg, ocr=False)
            eff_workers = min(4, os.cpu_count() or 1) if (fast and workers == 1) else workers
            targets = [config.root(root)] if root else config.roots
            if not targets:
                msg = "No roots configured. Run 'dkb root add <name> <path>' first."
                if json_output:
                    _emit({"roots_scanned": 0, "reports": [], "message": msg}, True)
                else:
                    typer.echo(msg)
                return
            store = session.store()
            ingestor = Ingestor(store, registry, config.home, ingest_cfg, guard=not no_guard)
            reports = []
            for target in targets:
                report = ingestor.scan(
                    target, dry_run=dry_run, limit=limit, force=force, workers=eff_workers
                )
                reports.append(report.to_dict())
                if not json_output:
                    typer.echo(_format_scan(report.to_dict()), err=True)
            if embed_missing and not dry_run:
                from ..vectors import embed as embed_assets
                from ..vectors import encoder_cached

                spec = config.models.vector_encoder or "hashing"
                prov = config.models.onnx_provider
                encoder = encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)
                roots_filter = [root] if root is not None else None
                made = embed_assets(store, encoder, EMBED_KINDS, roots=roots_filter)
                store.commit()
                if not json_output:
                    typer.echo(f"embedded {made} asset(s) with {encoder.name}", err=True)
            if json_output:
                _emit(reports if root is None else reports[0], True)
        finally:
            session.close()

    @app.command()
    def watch(
        ctx: typer.Context,
        root: Annotated[str | None, typer.Option("--root", help="Watch one root by name; omit for all.")] = None,
        interval: Annotated[float, typer.Option("--interval", help="Polling interval in seconds.")] = 5.0,
        embed: Annotated[bool, typer.Option("--embed", help="Incrementally embed changed assets too.")] = False,
        once: Annotated[bool, typer.Option("--once", help="Run one cycle and exit (good as a post-run hook).")] = False,
        use_watchdog: Annotated[
            bool,
            typer.Option("--use-watchdog", help="Use LibraryWatcher (watchdog when installed, else polling)."),
        ] = False,
        no_waveforms: Annotated[
            bool,
            typer.Option("--no-waveforms", help="Skip waveform signature refresh during LibraryWatcher cycles."),
        ] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Watch roots for changes and ingest incrementally (read-only on roots)."""
        session: Session = ctx.obj
        try:
            import time

            from ..watcher import LibraryWatcher

            cfg = session.config()
            watcher = LibraryWatcher(
                cfg,
                poll_interval_s=interval,
                refresh_waveforms=not no_waveforms,
                use_watchdog=use_watchdog,
                guard=True,
                root_name=root,
                embed=embed,
            )
            if once:
                result = watcher.run_once()
                if json_output:
                    _emit(result, True)
                else:
                    n_ok = sum(1 for e in result if e.get("status") == "ok") if isinstance(result, list) else 0
                    n_del = sum(1 for e in result if e.get("event") == "deleted") if isinstance(result, list) else 0
                    typer.echo(
                        f"backend={watcher.backend}  ingested={n_ok}  deleted={n_del}  events={len(result)}"
                    )
                return
            watcher.start()
            if not json_output:
                typer.echo(
                    f"watching with LibraryWatcher (backend={watcher.backend}); Ctrl+C to stop",
                    err=True,
                )
            try:
                while True:
                    time.sleep(max(0.2, interval))
            except KeyboardInterrupt:
                watcher.stop()
            if json_output:
                _emit(watcher.status(), True)
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()

    @app.command()
    def read(
        ctx: typer.Context,
        root: Annotated[str, typer.Argument(help="Registered root name.")],
        rel_path: Annotated[str, typer.Argument(help="Path relative to the root folder.")],
        force: Annotated[bool, typer.Option("--force", help="Re-extract even if unchanged.")] = False,
        allow_aedt: Annotated[
            bool,
            typer.Option("--allow-aedt", help="Allow on-demand PyAEDT L2 read (requires [ingest].ansys_read = true)."),
        ] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Read and ingest a single file on demand without walking its root."""
        from ..service import read_single_file

        session: Session = ctx.obj
        try:
            result = read_single_file(
                session.store(),
                session.config(),
                root,
                rel_path,
                force=force,
                allow_aedt=allow_aedt,
            )
        except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit(result, True)
            return
        assets = result.get("assets") or []
        suffix = " [cached]" if result.get("cached") else ""
        typer.echo(
            f"{result['root']}:{result['rel_path']} -> {result['status']} (L{result['level']}), "
            f"{len(assets)} asset(s){suffix}"
        )
        for asset in assets:
            typer.echo(f"  [{asset['kind']}] {asset['title']}")

    @app.command("rebuild-facets")
    def rebuild_facets(ctx: typer.Context, json_output: JsonFlag = False) -> None:
        """Rebuild the design_facets lookup table from assets."""
        session: Session = ctx.obj
        try:
            store = session.store()
            written = store.rebuild_design_facets()
            store.commit()
        finally:
            session.close()
        if json_output:
            _emit({"facets_written": written}, True)
            return
        typer.echo(f"rebuilt {_n(written)} design facet(s)")

    @app.command("rebuild-waveforms")
    def rebuild_waveforms(
        ctx: typer.Context,
        limit: Annotated[int | None, typer.Option("--limit", help="Maximum s_param assets to scan.")] = None,
        workers: Annotated[
            int,
            typer.Option("--workers", help="Parallel curve/feature extraction threads (1-8)."),
        ] = 1,
        json_output: JsonFlag = False,
    ) -> None:
        """Rebuild S-parameter waveform signatures for mask and curve search."""
        from ..waveforms import rebuild_waveform_signatures

        session: Session = ctx.obj
        try:
            report = rebuild_waveform_signatures(session.store(), limit=limit, workers=workers)
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(
            f"scanned {_n(report['scanned'])}  indexed {_n(report['indexed'])}  "
            f"skipped {_n(report['skipped'])}  failed {_n(report['failed'])}"
        )
