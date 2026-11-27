"""Command line interface: ``dkb``."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer

from . import __version__
from .config import LibraryConfig, RootConfig
from .connectors import default_registry
from .formats import FAMILY_ORDER, family_of
from .logging import setup_logging
from .pipeline import Ingestor
from .search import SearchQuery, parse_where, rebuild_fts, run_stats
from .store import Store
from .vectors import DEFAULT_EMBED_KINDS

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="design-kb: a local knowledge base for engineering design files.",
)
roots_app = typer.Typer(no_args_is_help=True, help="Manage the folders that get scanned.")
models_app = typer.Typer(no_args_is_help=True, help="Inspect and test optional model endpoints.")
graph_app = typer.Typer(no_args_is_help=True, help="The relations between assets: make them, look at them.")
note_app = typer.Typer(no_args_is_help=True, help="Design notes: what was learned, held to its evidence.")
app.add_typer(roots_app, name="root")
app.add_typer(models_app, name="models")
app.add_typer(graph_app, name="graph")
app.add_typer(note_app, name="note")

from .cli_dedup import app as dedup_app  # noqa: E402  (after the app exists: it is mounted on it)

app.add_typer(dedup_app, name="dedup")

JsonFlag = Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")]


@dataclass
class Session:
    home: Path | None
    quiet: bool
    verbose: bool
    _config: LibraryConfig | None = None
    _store: Store | None = None

    def config(self) -> LibraryConfig:
        if self._config is None:
            self._config = LibraryConfig.load(self.home)
            setup_logging(self._config.home, "DEBUG" if self.verbose else "INFO", quiet=self.quiet)
        return self._config

    def store(self) -> Store:
        if self._store is None:
            config = self.config()
            config.home.mkdir(parents=True, exist_ok=True)
            self._store = Store.open(config.home / "dkb.sqlite3")
        return self._store


@app.callback()
def options(
    ctx: typer.Context,
    home: Annotated[
        Path | None,
        typer.Option("--home", envvar="DKB_HOME", help="Library folder."),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="No progress output.")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    """Library folder defaults to $DKB_HOME, else ~/.design-kb."""
    ctx.obj = Session(home, quiet, verbose)


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        typer.echo(data)


def _print(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _n(value: int) -> str:
    return f"{value:,}"


@app.command()
def init(ctx: typer.Context) -> None:
    """Create the library folder, its database and a default config file."""
    session: Session = ctx.obj
    config = session.config()
    config.home.mkdir(parents=True, exist_ok=True)
    session.store().close()
    if not config.path.exists():
        config.save()
    typer.echo(f"library ready at {config.home}")


@app.command()
def doctor(ctx: typer.Context) -> None:
    """Check that this Python can run design-kb, and list the loaded connectors."""
    session: Session = ctx.obj
    fts5 = False
    try:
        probe = sqlite3.connect(":memory:")
        probe.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        fts5 = True
    except sqlite3.OperationalError:
        pass
    registry = default_registry(session.config().connectors_disabled)
    _print(
        {
            "design_kb": __version__,
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "fts5": fts5,
            "library": str(session.config().home),
            "config_exists": session.config().path.is_file(),
            "connectors": [
                {"id": plugin.id, "version": plugin.version, "extensions": list(plugin.extensions)}
                for plugin in registry.all()
            ],
        }
    )
    if not fts5:
        typer.secho("FTS5 is missing: search will not work with this Python.", err=True)
        raise typer.Exit(code=1)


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
    config = session.config()
    if not path.is_dir():
        typer.secho(f"not a folder: {path}", err=True)
        raise typer.Exit(code=1)
    root = RootConfig(name=name, path=path.resolve(), exclude=list(exclude or []), nda=nda)
    config.roots = [r for r in config.roots if r.name != name] + [root]
    config.save()
    typer.echo(f"root '{name}' -> {root.path}")


@roots_app.command("list")
def root_list(ctx: typer.Context, json_output: JsonFlag = False) -> None:
    """Show registered folders."""
    config: LibraryConfig = ctx.obj.config()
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


@roots_app.command("remove")
def root_remove(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Root name.")],
) -> None:
    """Forget a folder and delete everything indexed from it."""
    session: Session = ctx.obj
    config = session.config()
    if config.root(name) is None:
        typer.secho(f"unknown root: {name}", err=True)
        raise typer.Exit(code=1)
    removed = session.store().delete_root(name)
    session.store().close()
    session._store = None
    config.roots = [r for r in config.roots if r.name != name]
    config.save()
    typer.echo(f"removed root '{name}' and {_n(removed)} file records")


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
    json_output: JsonFlag = False,
) -> None:
    """Scan roots and update the library. Interrupting and re-running is safe.

    While a root is being scanned this process cannot create, change, rename or
    delete anything inside it, not even by accident through a connector.
    """
    session: Session = ctx.obj
    config = session.config()
    registry = default_registry(config.connectors_disabled)
    if root is not None and config.root(root) is None:
        typer.secho(f"unknown root: {root}", err=True)
        raise typer.Exit(code=1)
    targets = [config.root(root)] if root else config.roots
    store = session.store()
    ingestor = Ingestor(store, registry, config.home, config.ingest, guard=not no_guard)
    reports = []
    for target in targets:
        report = ingestor.scan(target, dry_run=dry_run, limit=limit, force=force)
        reports.append(report.to_dict())
        if not json_output:
            typer.echo(_format_scan(report.to_dict()), err=True)
    if embed_missing and not dry_run:
        from .vectors import embed as embed_assets
        from .vectors import encoder_cached

        spec = config.models.vector_encoder or "hashing"
        encoder = encoder_cached(spec)
        roots_filter = [root] if root is not None else None
        made = embed_assets(store, encoder, EMBED_KINDS, roots=roots_filter)
        store.commit()
        if not json_output:
            typer.echo(f"embedded {made} asset(s) with {encoder.name}", err=True)
    if json_output:
        _emit(reports if root is None else reports[0], True)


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
    return head + tail + note


@app.command()
def status(ctx: typer.Context, json_output: JsonFlag = False) -> None:
    """Counts of what is in the library."""
    session: Session = ctx.obj
    data = session.store().status()
    if json_output:
        _emit(data, True)
        return
    typer.echo(f"files {_n(data['files'])}  assets {_n(data['assets'])}")
    typer.echo("files by status: " + ", ".join(f"{k} {_n(v)}" for k, v in data["files_by_status"].items()))
    typer.echo("files by level:  " + ", ".join(f"L{k} {_n(v)}" for k, v in data["files_by_level"].items()))
    typer.echo("assets by kind:  " + ", ".join(f"{k} {_n(v)}" for k, v in data["assets_by_kind"].items()))


@app.command()
def coverage(
    ctx: typer.Context,
    root: Annotated[str | None, typer.Argument(help="Root name; default: every root.")] = None,
    json_output: JsonFlag = False,
) -> None:
    """How far each kind of file was understood, and which kinds still have no connector."""
    session: Session = ctx.obj
    store = session.store()
    if root is None:
        per_ext: dict[str, dict[str, Any]] = {}
        for row in store.list_roots():
            for ext, stat in store.coverage(row["id"])["per_ext"].items():
                merged = per_ext.setdefault(
                    ext, {"ext": ext, "count": 0, "max_level": 0, "by_status": {},
                          "by_level": {}},
                )
                merged["count"] += stat["count"]
                merged["max_level"] = max(merged["max_level"], stat["max_level"])
                for key in ("by_status", "by_level"):
                    for name, count in stat[key].items():
                        merged[key][name] = merged[key].get(name, 0) + count
    else:
        record = store.get_root(root)
        if record is None:
            typer.secho(f"unknown root: {root}", err=True)
            raise typer.Exit(code=1)
        per_ext = store.coverage(record["id"])["per_ext"]
    families: dict[str, dict[str, Any]] = {}
    for ext, stat in per_ext.items():
        family = family_of(ext)
        bucket = families.setdefault(
            family, {"files": 0, "by_level": defaultdict(int), "by_status": defaultdict(int)},
        )
        bucket["files"] += stat["count"]
        for key in ("by_level", "by_status"):
            for name, count in stat[key].items():
                bucket[key][name] += count
    if json_output:
        _emit(
            {
                "families": {
                    name: {"files": bucket["files"], "by_level": dict(bucket["by_level"]),
                           "by_status": dict(bucket["by_status"])}
                    for name, bucket in families.items()
                },
                "per_extension": per_ext,
            },
            True,
        )
        return
    typer.echo(f"{'family':12s} {'files':>8s}  levels (ok files)            status")
    for name in (*FAMILY_ORDER, *(f for f in families if f not in FAMILY_ORDER)):
        bucket = families.get(name)
        if not bucket:
            continue
        levels = "  ".join(f"L{level} {_n(bucket['by_level'].get(level, 0))}" for level in "01234")
        state = ", ".join(f"{k} {_n(v)}" for k, v in sorted(bucket["by_status"].items()))
        typer.echo(f"{name:12s} {_n(bucket['files']):>8s}  {levels}  {state}")
    waiting = sorted(
        ((ext, stat["count"]) for ext, stat in per_ext.items() if stat["max_level"] == 0),
        key=lambda item: -item[1],
    )
    if waiting:
        shown = ", ".join(f".{ext or '(none)'} {count}" for ext, count in waiting[:25])
        more = "" if len(waiting) <= 25 else f"  … and {len(waiting) - 25} more"
        typer.echo(f"\nno connector yet (level 0): {shown}{more}")


@app.command()
def stats(
    ctx: typer.Context,
    by: Annotated[str, typer.Option("--by", help="Field to group by, e.g. fidelity_tier.")],
    kind: Annotated[list[str] | None, typer.Option("--kind", help="Asset kind. Repeatable.")] = None,
    root: Annotated[list[str] | None, typer.Option("--root", help="Root name. Repeatable.")] = None,
    where: Annotated[
        list[str] | None,
        typer.Option("--where", help="Field condition, e.g. real_solver=true. Repeatable."),
    ] = None,
    json_output: JsonFlag = False,
) -> None:
    """Count what a filter matches, grouped by one field. Missing values are kept."""
    session: Session = ctx.obj
    try:
        conditions = [parse_where(item) for item in (where or [])]
        groups = run_stats(
            session.store(),
            SearchQuery(kinds=list(kind or []), roots=list(root or []), where=conditions),
            by,
        )
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    if json_output:
        _emit({"by": by, "groups": groups}, True)
        return
    total = sum(group["count"] for group in groups)
    width = max((len(str(group["value"])) for group in groups), default=4)
    for group in groups:
        value = "(not recorded)" if group["value"] is None else str(group["value"])
        typer.echo(f"{value:{width}s}  {_n(group['count']):>10s}  {group['count'] / total:6.1%}" if total else value)
    typer.echo(f"{'total':{width}s}  {_n(total):>10s}")


def _configured_encoder(config: LibraryConfig, override: str | None = None):
    spec = override if override is not None else config.models.vector_encoder
    if not spec:
        return None
    from .vectors import encoder_cached

    return encoder_cached(spec)


def _configured_reranker(config: LibraryConfig, *, enabled: bool = True):
    if not enabled or not config.models.reranker:
        return None
    from .vectors import reranker_cached

    return reranker_cached(config.models.reranker)


@app.command()
def search(
    ctx: typer.Context,
    query: Annotated[str | None, typer.Argument(help="Free text. Omit to filter only.")] = None,
    kind: Annotated[list[str] | None, typer.Option("--kind", help="Asset kind. Repeatable.")] = None,
    root: Annotated[list[str] | None, typer.Option("--root", help="Root name. Repeatable.")] = None,
    ext: Annotated[list[str] | None, typer.Option("--ext", help="File extension. Repeatable.")] = None,
    where: Annotated[
        list[str] | None,
        typer.Option("--where", help="Field condition, e.g. template=wilkinson or f0_ghz>=2. Repeatable."),
    ] = None,
    limit: Annotated[int, typer.Option("--limit")] = 20,
    offset: Annotated[int, typer.Option("--offset")] = 0,
    min_coverage: Annotated[
        float,
        typer.Option("--min-coverage", help="Keep only hits holding at least this share of the words (1 = every word)."),
    ] = 0.0,
    mode: Annotated[
        str,
        typer.Option("--mode", help="Retrieval mode: auto (hybrid when vectors exist), word, vector, or hybrid."),
    ] = "auto",
    expand: Annotated[
        bool | None,
        typer.Option("--expand/--no-expand", help="Use RF bilingual synonym query expansion (default: from config)."),
    ] = None,
    graph: Annotated[
        bool,
        typer.Option("--graph", help="Also list what the relations lead to from the best hits (after them)."),
    ] = False,
    json_output: JsonFlag = False,
) -> None:
    """Search the library. Uses hybrid word + vector ranking when vectors are available."""
    from .search import hybrid_search
    from .synonyms import load_library_synonyms

    session: Session = ctx.obj
    try:
        conditions = [parse_where(item) for item in (where or [])]
        cfg = session.config()
        encoder = _configured_encoder(cfg) if mode != "word" else None
        reranker = _configured_reranker(cfg) if mode != "word" else None
        use_expand = cfg.search.query_expansion if expand is None else expand
        extra_synonyms = load_library_synonyms(cfg) if use_expand else ()
        hits, total = hybrid_search(
            session.store(),
            SearchQuery(
                text=query,
                kinds=list(kind or []),
                roots=list(root or []),
                exts=list(ext or []),
                where=conditions,
                limit=limit,
                offset=offset,
                min_coverage=min_coverage,
            ),
            encoder=encoder,
            reranker=reranker,
            mode=mode,
            expand=use_expand,
            extra_synonyms=extra_synonyms,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    linked = []
    if graph and hits:
        from .search import related_hits

        linked = related_hits(session.store(), hits, query, kinds=list(kind or []), roots=list(root or []))
    if json_output:
        _emit({"total": total, "hits": hits, "linked": linked}, True)
        return
    typer.echo(f"{_n(total)} hit(s); showing {len(hits)}")
    for index, hit in enumerate(hits, start=offset + 1):
        where_ = hit["files"][0] if hit["files"] else {}
        location = f"{where_.get('root', '?')}:{where_.get('rel_path', '?')}"
        held = f", {hit['covered']['terms']}/{hit['covered']['of']} words" if hit["covered"] else ""
        sim = f", sim {hit['similarity']:.3f}" if "similarity" in hit else ""
        rr = f", rr {hit['rerank_score']:.3f}" if "rerank_score" in hit else ""
        typer.echo(f"\n{index}. [{hit['kind']}] {hit['title']}  (L{hit['level']}, {hit['method']}{held}{sim}{rr})")
        typer.echo(f"   {location}  {hit['locator']}  id={hit['asset_id']}")
        if hit["snippet"]:
            typer.echo(f"   {hit['snippet']}")
    if linked:
        typer.echo(f"\nreached through the relations from the hits above ({len(linked)}):")
        for hit in linked:
            typer.echo(f"\n  [{hit['kind']}] {hit['title']}  id={hit['asset_id']}")
            for step in hit["graph"]["path"]:
                typer.echo(f"      {step['rel']}  {step['id']}")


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
    json_output: Annotated[bool, typer.Option("--json", help="Print the pack as JSON.")] = True,
) -> None:
    """Historical design points of one template family, ranked, with provenance.

    Values are copied from the records; nothing is rescaled. Points from the
    stand-in channel are left out unless --allow-fake is given.
    """
    from .service import prior_pack

    session: Session = ctx.obj
    pack = prior_pack(
        session.store(), template_family,
        band_ghz=list(band) if band else None, f0_ghz=f0, substrate=substrate,
        top_k=top, fidelity=fidelity, allow_fake=allow_fake,
    )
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
    json_output: Annotated[bool, typer.Option("--json", help="Print the prior spec as JSON.")] = True,
) -> None:
    """Export PiBO/Optuna prior search space, drift guard, and diverse warm-start seeds."""
    from .prior_export import parse_bound_flag
    from .service import export_prior_spec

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
    _emit(spec, json_output)


@app.command()
def compare(
    ctx: typer.Context,
    asset_ids: Annotated[list[str], typer.Argument(help="Two to ten asset_id values to compare.")],
    json_output: Annotated[bool, typer.Option("--json", help="Print the comparison as JSON.")] = True,
) -> None:
    """Compare parameters, recorded metrics, and empirical trends across recorded assets."""
    from .service import compare_design_assets

    session: Session = ctx.obj
    try:
        rep = compare_design_assets(session.store(), asset_ids)
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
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
    json_output: Annotated[bool, typer.Option("--json", help="Print results as JSON.")] = True,
) -> None:
    """Find historical designs, trials, and S-parameter records matching target RF specs."""
    from .service import find_designs_by_spec

    session: Session = ctx.obj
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
    _emit(rep, json_output)


@app.command()
def context(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="A question in plain words, e.g. 'wilkinson @2.4GHz FR-4 hfss'.")],
    budget: Annotated[int, typer.Option("--budget", help="Characters of material to gather.")] = 6000,
    items: Annotated[int, typer.Option("--items", help="At most this many items.")] = 14,
    allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Print the pack as JSON.")] = True,
) -> None:
    """Gather the material for one question: runs, recorded points and passages, each with its origin.

    The question is read for a template family, a frequency, a substrate and
    whether real-solver evidence is wanted. What is not recognised is searched
    as free text. The pack says which facets it used.
    """
    from .context import context_pack

    session: Session = ctx.obj
    cfg = session.config()
    encoder = _configured_encoder(cfg)
    reranker = _configured_reranker(cfg)
    pack = context_pack(
        session.store(),
        query,
        budget_chars=budget,
        max_items=items,
        allow_fake=allow_fake,
        encoder=encoder,
        reranker=reranker,
    )
    _emit(pack, json_output)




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
    if not session.store().promote(asset_id, note):
        typer.secho(f"no such asset: {asset_id}", err=True)
        raise typer.Exit(code=1)
    session.store().commit()
    typer.echo(f"promoted {asset_id}" + (f": {note}" if note else ""))


@app.command()
def unpromote(
    ctx: typer.Context,
    asset_id: Annotated[str, typer.Argument(help="Asset id from `dkb search`.")],
) -> None:
    """Take the mark off a design."""
    session: Session = ctx.obj
    session.store().unpromote(asset_id)
    session.store().commit()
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
    from .models import ModelError, provider_from
    from .review import request_caption

    session: Session = ctx.obj
    provider = provider_from(session.config(), "vision")
    if provider is None:
        typer.secho("no model is configured: set chat_base_url and chat_model under [models] in dkb.toml", err=True)
        raise typer.Exit(code=1)
    try:
        review = request_caption(session.store(), provider, asset_id)
    except (ValueError, ModelError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
    _emit(review, json_output or True)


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
    from .models import ModelError, provider_from
    from .review import request_extraction

    session: Session = ctx.obj
    questions = _questions(field or [])
    provider = provider_from(session.config(), "chat")
    if provider is None:
        typer.secho("no model is configured: set chat_base_url and chat_model under [models] in dkb.toml", err=True)
        raise typer.Exit(code=1)
    try:
        review = request_extraction(session.store(), provider, asset_id, questions)
    except (ValueError, ModelError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
    _emit(review, True)


@models_app.command("check")
def models_check(
    ctx: typer.Context,
    ping: Annotated[bool, typer.Option("--ping", help="Probe configured HTTP endpoints via GET /models.")] = False,
    json_output: JsonFlag = False,
) -> None:
    """Check configured [models] endpoints, API key env vars, and local ONNX model paths."""
    from .models import check_models

    session: Session = ctx.obj
    report = check_models(session.config(), ping=ping)
    if json_output:
        _emit(report, True)
    else:
        chat = report["chat"]
        vis = report["vision"]
        typer.echo(f"chat:   configured={chat.get('configured')} model={chat.get('model') or '-'} base={chat.get('base_url') or '-'}")
        typer.echo(f"vision: configured={vis.get('configured')} inherits_chat={vis.get('inherits_chat')} model={vis.get('model') or '-'}")
        typer.echo(f"vector: {report['vector_encoder'].get('spec') or 'hashing'}  reranker: {report['reranker'].get('spec') or 'off'}")
        if report["issues"]:
            typer.echo("issues: " + "; ".join(report["issues"]))
    if not report["ok"]:
        raise typer.Exit(code=1)


@app.command()
def review(
    ctx: typer.Context,
    action: Annotated[str, typer.Argument(help="list | approve | reject")],
    review_id: Annotated[str, typer.Argument(help="A review id, for approve and reject.")] = "",
    reason: Annotated[str, typer.Option("--reason", help="Why it was rejected.")] = "",
    status: Annotated[str, typer.Option("--status", help="Only reviews in this state: pending, approved, rejected, failed.")] = "",
) -> None:
    """Look over what a model said: list it, let it into the library, or turn it down."""
    from .review import approve

    session: Session = ctx.obj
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
        typer.secho("usage: dkb review list | dkb review approve <id> | dkb review reject <id> [--reason ...]", err=True)
        raise typer.Exit(code=2)


EMBED_KINDS = list(DEFAULT_EMBED_KINDS)


@app.command()
def embed(
    ctx: typer.Context,
    encoder: Annotated[
        str, typer.Option("--encoder", help='"hashing", or a folder holding model.onnx and tokenizer.json.')
    ] = "hashing",
    kind: Annotated[
        list[str] | None, typer.Option("--kind", help="Asset kinds to embed; repeatable.")
    ] = None,
    root: Annotated[
        list[str] | None, typer.Option("--root", help="Only embed assets belonging to these roots; repeatable.")
    ] = None,
    exclude_ext: Annotated[
        list[str] | None, typer.Option("--exclude-ext", help="Skip assets coming from these extensions; repeatable.")
    ] = None,
    max_file_assets: Annotated[
        int | None, typer.Option("--max-file-assets", help="Skip assets only present in files exceeding N assets.")
    ] = None,
    limit: Annotated[
        int | None, typer.Option("--limit", help="Maximum assets to embed in this run.")
    ] = None,
    include_copies: Annotated[
        bool, typer.Option("--include-copies", help="Also embed assets marked as copies of another (dkb dedup mark).")
    ] = False,
) -> None:
    """Give the library's text a vector from an encoder, for hybrid search and `dkb similar`. Optional.

    Assets that `dkb dedup mark` found to be copies of another get none: they are the same text as
    the asset standing for them.
    """
    import time

    from .vectors import embed as embed_assets
    from .vectors import encoder_cached

    session: Session = ctx.obj
    t0 = time.perf_counter()
    try:
        enc = encoder_cached(session.config().models.vector_encoder or encoder)
        made = embed_assets(
            session.store(),
            enc,
            kind or EMBED_KINDS,
            roots=root or None,
            exclude_exts=exclude_ext or None,
            max_file_assets=max_file_assets,
            limit=limit,
            skip_copies=not include_copies,
        )
        left = 0 if include_copies else session.store().count_copies_without_vector(enc.name, kind or EMBED_KINDS)
    except (RuntimeError, OSError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
    typer.echo(f"{made} asset(s) embedded with {enc.name} in {time.perf_counter() - t0:.2f} s")
    if left:
        typer.echo(f"{left:,} marked copy/copies left without a vector: the asset standing for them carries the text")


@app.command()
def similar(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="What is looked for, in plain words.")],
    k: Annotated[int, typer.Option("--k", help="How many to return.")] = 10,
    encoder: Annotated[str, typer.Option("--encoder", help='"hashing", or a folder holding a model.')] = "hashing",
    json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = True,
) -> None:
    """The assets nearest to a text by vector. Needs `dkb embed` first; never downloads a model."""
    from .vectors import encoder_from
    from .vectors import similar as nearest

    session: Session = ctx.obj
    try:
        found = nearest(session.store(), encoder_from(session.config().models.vector_encoder or encoder), query, k)
    except (RuntimeError, OSError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    _emit(found, json_output)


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
    from .export import ExportRefused
    from .export import export as export_pack

    session: Session = ctx.obj
    try:
        manifest = export_pack(session.store(), Path(out), root=root, query=query, asset_ids=asset_id or None,
                               limit=limit, force=force)
    except (ExportRefused, ValueError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"wrote {out}: {manifest['n_assets']} asset(s); check found {manifest['check']['findings']} left; "
               f"skipped {manifest['skipped']}")


@app.command("eval")
def eval_set(
    ctx: typer.Context,
    set_file: Annotated[
        Path | None, typer.Option("--set", help="The evaluation set: a YAML list of cases.")
    ] = None,
    k: Annotated[int, typer.Option("--k", help="The expected hit must be among the first k.")] = 5,
    min_recall: Annotated[
        float, typer.Option("--min-recall", help="Exit with 1 when the share of answered cases is below this.")
    ] = 0.9,
    mode: Annotated[
        str, typer.Option("--mode", help="Retrieval mode: auto, word, vector, or hybrid.")
    ] = "auto",
    encoder: Annotated[
        str | None, typer.Option("--encoder", help='Override [models].vector_encoder (e.g. "hashing" or a folder).')
    ] = None,
    rerank: Annotated[
        bool, typer.Option("--rerank/--no-rerank", help="Use configured [models].reranker when available.")
    ] = True,
    expand: Annotated[
        bool | None,
        typer.Option("--expand/--no-expand", help="Use RF bilingual synonym query expansion (default: from config)."),
    ] = None,
    tasks: Annotated[
        Path | None,
        typer.Option("--tasks", help="A design-assist task set (YAML): run the service tools and check their answers instead of scoring search."),
    ] = None,
    diff: Annotated[
        tuple[Path, Path] | None,
        typer.Option("--diff", help="Compare two saved --json reports, without touching a library: --diff BASELINE.json CURRENT.json."),
    ] = None,
    json_output: JsonFlag = False,
) -> None:
    """Score search against an evaluation set, or run a design-assist task set.

    --set FILE.yaml: a case is a query and what must come back for it (the
    file, the kind, a locator, a passage). `dkb demo` writes a set next to its
    sample files. --tasks FILE.yaml runs the service tools (find by spec,
    diagnose, priors, compare) against their expectations. --diff A.json
    B.json compares two saved --json reports with no library open.
    """
    session: Session = ctx.obj
    if diff is not None:
        _eval_diff(*diff, as_json=json_output)
        return
    if tasks is not None:
        _eval_tasks(session, tasks, encoder=encoder, rerank=rerank, expand=expand, json_output=json_output)
        return
    if set_file is None:
        typer.secho("give --set FILE.yaml, --tasks FILE.yaml, or --diff BASE.json CURRENT.json", err=True)
        raise typer.Exit(code=2)
    from .eval import evaluate, load_cases
    from .synonyms import load_library_synonyms

    try:
        cases = load_cases(set_file)
    except (OSError, ValueError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    try:
        cfg = session.config()
        enc = _configured_encoder(cfg, encoder) if mode != "word" else None
        rr = _configured_reranker(cfg, enabled=rerank) if mode not in ("word", "vector") else None
        use_expand = cfg.search.query_expansion if expand is None else expand
        extra_synonyms = load_library_synonyms(cfg) if use_expand else ()
        scored = evaluate(
            session.store(), cases, k=k, encoder=enc, reranker=rr, mode=mode,
            expand=use_expand, extra_synonyms=extra_synonyms,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    if json_output:
        _emit({"set": str(set_file), **scored}, True)
        return
    for item in scored["results"]:
        if item["status"] == "skipped":
            typer.echo(f"{item['number']:3d}  skipped  {item['query']}   ({item['reason']})")
            continue
        where = item["top"][0] if item["top"] else {}
        came = f"{where['kind']} '{where['title']}' in {where['file']}" if where else "nothing"
        typer.echo(f"{item['number']:3d}  {item['status']:6s}  rank {item['rank'] or '-'}  {item['query']}")
        if item["status"] == "failed":
            typer.echo(f"           first back: {came}")
    _emit_score(scored, min_recall)
    if (scored["recall_at_k"] or 0) < min_recall:
        raise typer.Exit(code=1)


def _eval_diff(baseline_path: Path, current_path: Path, *, as_json: bool) -> None:
    """Compare two saved reports. Pure reading: the library is never opened."""
    from .eval import diff_reports

    try:
        baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
        current = json.loads(Path(current_path).read_text(encoding="utf-8"))
        if not isinstance(baseline, dict) or not isinstance(current, dict):
            raise ValueError("both files must hold a saved --json report (a JSON object)")
        report = diff_reports(baseline, current)
    except (OSError, ValueError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    if as_json:
        _emit({"baseline": str(baseline_path), "current": str(current_path), **report}, True)
        return
    typer.echo(f"{len(report['rows'])} case(s): "
               f"{report['moved']['up']} up, {report['moved']['down']} down, {report['moved']['same']} same, "
               f"{report['moved']['new']} new, {report['moved']['gone']} gone")
    for row in report["rows"]:
        if row["change"] == "same" and row["status_before"] == row["status_after"]:
            continue  # an unchanged case says nothing in a diff
        rank = "new" if row["change"] == "new" else "gone" if row["change"] == "gone" else (
            f"{row['rank_before'] or '-'} -> {row['rank_after'] or '-'} ({row['change']})")
        status = row["status_after"] or row["status_before"] or "?"
        if row["status_before"] != row["status_after"]:
            status = f"{row['status_before'] or '?'} -> {row['status_after'] or '?'}"
        typer.echo(f"{row['number']:4d}  {rank:16s}  {status:17s}  {row['query']}")
    for metric in report["metrics"]:
        before, after, delta = metric["before"], metric["after"], metric["delta"]
        mark = f"  ({delta:+g})" if delta is not None else ""
        typer.echo(f"{metric['metric']:>15s}  {before} -> {after}{mark}")
    if report["recall_down"]:
        typer.secho(f"recall@k went down: {report['recall_before']} -> {report['recall_after']}", err=True)
        raise typer.Exit(code=1)


def _eval_tasks(
    session: Session,
    tasks_file: Path,
    *,
    encoder: str | None,
    rerank: bool,
    expand: bool | None,
    json_output: bool,
) -> None:
    """Run a design-assist task set over the library and print one pass/fail line per task."""
    from .eval_tasks import load_tasks, run_tasks
    from .synonyms import load_library_synonyms

    try:
        tasks = load_tasks(tasks_file)
    except (OSError, ValueError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    try:
        cfg = session.config()
        enc = _configured_encoder(cfg, encoder)
        rr = _configured_reranker(cfg, enabled=rerank)
        use_expand = cfg.search.query_expansion if expand is None else expand
        extra_synonyms = load_library_synonyms(cfg) if use_expand else ()
        report = run_tasks(session.store(), tasks, encoder=enc, reranker=rr,
                           expand=use_expand, extra_synonyms=extra_synonyms)
    except (ValueError, RuntimeError, OSError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    if json_output:
        _emit({"tasks_file": str(tasks_file), **report}, True)
        return
    for item in report["results"]:
        typer.echo(f"{item['number']:3d}  {item['status']:6s}  {item['id']}  ({item['tool']})")
        for check in item["checks_failed"]:
            typer.echo(f"       - {check}")
    verified = report["citations_verified"]
    typer.echo(f"\ntasks {report['tasks']}  passed {report['passed']}  recall "
               f"{report['recall'] if report['recall'] is not None else '-'}  "
               f"citations verified {verified}/{report['citations_total']}")
    if report["passed"] < report["tasks"]:
        raise typer.Exit(code=1)


def _emit_score(scored: dict[str, Any], min_recall: float) -> None:
    recall = scored["recall_at_k"]
    if recall is None:
        typer.echo("no case could be scored: every case needs an extra that is not installed")
        return
    answered = round(recall * scored["scored"])
    verdict = "passed" if recall >= min_recall else "below the mark"
    typer.echo(f"\nrecall@{scored['k']} {recall:.2f} ({answered} of {scored['scored']} scored, "
               f"{scored['skipped']} skipped)  mrr {scored['mrr']:.2f}  {verdict} (mark {min_recall})")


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
    from .demo import run_demo

    folder = folder or Path("dkb-demo")
    library = library or folder.with_name(folder.name + "-library")
    config = LibraryConfig.load(library)
    try:
        result = run_demo(config, folder, k=k, min_recall=min_recall)
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    if json_output:
        _emit(result, True)
    else:
        scan = result["scan"]
        typer.echo(f"wrote {result['files_written']} sample files into {result['folder']}")
        typer.echo(f"library: {result['library']}")
        typer.echo(f"scan: {scan['seen']} seen, {scan['ok']} read, {scan['empty']} empty, "
                   f"{scan['degraded']} unreadable, {scan['failed']} failed, in {scan['seconds']} s")
        scored = result["evaluation"]
        for item in scored["results"]:
            if item["status"] == "skipped":
                typer.echo(f"{item['number']:3d}  skipped  {item['query']}   ({item['reason']})")
            else:
                typer.echo(f"{item['number']:3d}  {item['status']:6s}  rank {item['rank'] or '-'}  {item['query']}")
        _emit_score(scored, min_recall)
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
    print_config: Annotated[
        bool, typer.Option("--print-config", help="Print a client registration snippet and exit.")
    ] = False,
) -> None:
    """Serve the library to MCP clients (agents, IDEs, web front ends)."""
    from . import mcp_server

    session: Session = ctx.obj
    mcp_server.main(
        [
            *(["--home", str(home or session.home)] if (home or session.home) else []),
            "--transport", transport, "--host", host, "--port", str(port),
            *(["--print-config"] if print_config else []),
        ]
    )


@app.command()
def get(
    ctx: typer.Context,
    asset_id: Annotated[str, typer.Argument(help="Asset id from `dkb search`.")],
    json_output: JsonFlag = False,
) -> None:
    """Show one asset in full. A design note (its id starts with "note:") is shown the same way."""
    session: Session = ctx.obj
    if asset_id.startswith("note:"):
        _show_note(ctx, asset_id[len("note:"):], json_output)
        return
    asset = session.store().get_asset(asset_id)
    if asset is None:
        typer.secho(f"no such asset: {asset_id}", err=True)
        raise typer.Exit(code=1)
    if json_output:
        _emit(asset, True)
        return
    typer.echo(f"[{asset['kind']}] {asset['title']}  level L{asset['level']}  method {asset['method']}")
    for item in asset["files"]:
        typer.echo(f"  file: {item['root']}:{item['rel_path']}")
    if asset["locator"]:
        typer.echo(f"  locator: {asset['locator']}")
    if asset["tags"]:
        typer.echo(f"  tags: {', '.join(asset['tags'])}")
    typer.echo("  fields:")
    typer.echo(_indent(asset["fields"]))
    if asset["text"]:
        typer.echo("  text:")
        typer.echo(_indent(asset["text"], limit=4000))


def _indent(value: Any, limit: int | None = None) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    if limit and len(text) > limit:
        text = text[:limit] + f"\n… ({len(text) - limit} more characters)"
    return "\n".join("    " + line for line in text.splitlines())


@app.command("reindex")
def reindex(ctx: typer.Context) -> None:
    """Rebuild the full-text index from the assets table."""
    session: Session = ctx.obj
    typer.echo(f"indexed {_n(rebuild_fts(session.store()))} assets")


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
    from .service import diagnose_design_issue, verify_answer_citations
    from .synonyms import load_library_synonyms

    session: Session = ctx.obj
    cfg = session.config()
    extra_syn = load_library_synonyms(cfg) if cfg.search.query_expansion else ()
    rep = diagnose_design_issue(
        session.store(),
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
        rep["verification"] = verify_answer_citations(session.store(), rep["citations"])
    if json_output:
        _emit(rep, True)
    else:
        facets = rep["facets"]
        typer.echo(f"template: {facets['template_family'] or '-'}  f0: {facets['f0_ghz'] or '-'} GHz  symptom: {facets['symptom'] or '-'}")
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
    from .service import verify_answer_citations

    session: Session = ctx.obj
    try:
        raw = json.loads(Path(file).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        typer.secho(f"cannot read citation list {file}: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not isinstance(raw, list):
        typer.secho("citation file must contain a JSON list of objects", err=True)
        raise typer.Exit(code=2)
    report = verify_answer_citations(session.store(), raw)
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
def watch(
    ctx: typer.Context,
    root: Annotated[str | None, typer.Option("--root", help="Watch one root by name; omit for all.")] = None,
    interval: Annotated[float, typer.Option("--interval", help="Polling interval in seconds.")] = 5.0,
    embed: Annotated[bool, typer.Option("--embed", help="Incrementally embed changed assets too.")] = False,
    once: Annotated[bool, typer.Option("--once", help="Run one cycle and exit (good as a post-run hook).")] = False,
    json_output: JsonFlag = False,
) -> None:
    """Watch roots for changes and ingest incrementally (read-only on roots)."""
    from .watch import watch_roots

    session: Session = ctx.obj
    try:
        history = watch_roots(
            session.config(),
            session.store(),
            root_name=root,
            interval_s=interval,
            embed_new=embed,
            max_cycles=1 if once else None,
            on_cycle=(
                None
                if json_output
                else lambda s: typer.echo(
                    f"cycle {s['cycle']}: scanned {len(s['scanned'])} root(s), embedded {s['embedded']}"
                )
            ),
        )
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    if json_output:
        _emit(history, True)


@app.command()
def serve(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host", help="Bind host. Loopback by default.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="HTTP port.")] = 8780,
) -> None:
    """Serve a minimal read-only local web UI for search and inspection."""
    from .web import serve_http

    session: Session = ctx.obj
    serve_http(session.config().home, host=host, port=port)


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
    from .graph import RELATIONS
    from .graph import build as build_graph

    session: Session = ctx.obj
    result = build_graph(session.store(), asset_ids=asset_id or None)
    typer.echo(f"{'re-made' if result['partial'] else 'made'} {result['edges']:,} relation(s) "
               f"in {result['seconds']} s")
    for rel, count in sorted(result["by_rel"].items(), key=lambda item: -item[1]):
        typer.echo(f"  {rel:16s} {count:>9,}  {RELATIONS.get(rel, '')}")


@graph_app.command("stats")
def graph_stats(ctx: typer.Context, json_output: JsonFlag = False) -> None:
    """How many relations there are of each kind, and which assets have none."""
    from .graph import RELATIONS, stats

    session: Session = ctx.obj
    found = stats(session.store())
    if json_output:
        _emit(found, True)
        return
    typer.echo(f"{found['edges']:,} relation(s) between {found['nodes']:,} ids")
    for rel, count in sorted(found["by_rel"].items(), key=lambda item: -item[1]):
        typer.echo(f"  {rel:16s} {count:>9,}  {RELATIONS.get(rel, '')}")
    if found["unlinked_by_kind"]:
        typer.echo("no relation at all: " + ", ".join(
            f"{kind} {_n(count)}" for kind, count in found["unlinked_by_kind"].items()))


@graph_app.command("neighbors")
def graph_neighbors(
    ctx: typer.Context,
    asset_id: Annotated[list[str], typer.Argument(help="Asset id(s) to start from.")],
    hops: Annotated[int, typer.Option("--hops", help="How many relations to follow (1 to 3).")] = 1,
    limit: Annotated[int, typer.Option("--limit", help="At most this many ids.")] = 200,
    json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = True,
) -> None:
    """What the relations lead to, each id with how it was reached."""
    from .graph import neighbors

    session: Session = ctx.obj
    found = neighbors(session.store(), asset_id, hops=max(1, min(hops, 3)), limit=max(1, limit))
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
    json_output: Annotated[bool, typer.Option("--json", help="Print the links as JSON.")] = True,
) -> None:
    """What an asset states about itself: its points, its family, the document it sits in.

    Read from the asset's own record, not from the relations; `dkb graph
    neighbors` walks the relations.
    """
    from .context import neighborhood

    session: Session = ctx.obj
    try:
        _emit(neighborhood(session.store(), asset_id, hops=max(1, min(hops, 2))), json_output)
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc


# ----------------------------------------------------------------- design notes
def _evidence(items: list[str] | None, json_source: str | None) -> list[dict[str, str]]:
    """Evidence as given on the command line: "<asset id>: <quote>" each, or a JSON list (or a file holding one)."""
    out: list[dict[str, str]] = []
    for item in items or []:
        asset_id, sep, quote = item.partition(":")
        if not sep or not asset_id.strip() or not quote.strip():
            raise typer.BadParameter('evidence is written "<asset id>: <quote>"', param_hint="--evidence")
        out.append({"asset_id": asset_id.strip(), "quote": quote.strip()})
    if json_source:
        raw = json_source
        if Path(json_source).is_file():
            raw = Path(json_source).read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
            items = [{"asset_id": str(item["asset_id"]), "quote": str(item.get("quote") or "")} for item in data]
        except (ValueError, KeyError, TypeError) as exc:
            raise typer.BadParameter("expected a JSON list of {asset_id, quote}", param_hint="--evidence-json") from exc
        out.extend(items)
    if not out:
        raise typer.BadParameter('a note needs evidence: --evidence "<asset id>: <quote>"',
                                param_hint="--evidence")
    return out


def _note_summary(note: dict[str, Any]) -> str:
    scope = " · ".join(part for part in (note["scope_template"], note["scope_band"]) if part)
    return f"{note['status']:14s} {note['note_id']}  {note['claim'][:90]}" + (f"   [{scope}]" if scope else "")


def _show_note(ctx: typer.Context, note_id: str, json_output: bool) -> None:
    session: Session = ctx.obj
    note = session.store().get_note(note_id)
    if note is None:
        typer.secho(f"no such note: note:{note_id}", err=True)
        raise typer.Exit(code=1)
    if json_output:
        _emit({"asset_id": f"note:{note_id}", "kind": "design_note", **note}, True)
        return
    typer.echo(f"[design_note] {note['claim']}  status {note['status']}  by {note['origin']}"
               + (f" ({note['model']})" if note["model"] else ""))
    typer.echo(f"  scope: template {note['scope_template'] or '(any)'} · band {note['scope_band'] or '(any)'}"
               f" · valid from {note['valid_at']}")
    if note["invalid_at"]:
        typer.echo(f"  no longer takes part since {note['invalid_at']}"
                   + (f", replaced by {note['superseded_by']}" if note["superseded_by"] else ""))
    if note["reason"]:
        typer.echo(f"  reason: {note['reason']}")
    typer.echo("  evidence:")
    for item in note["evidence"]:
        typer.echo(f"    {item['asset_id']}{' (no longer in the library)' if not item['in_library'] else ''}: "
                   f"{item['quote']}")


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
    from .memory import NoteRejected, add_note

    session: Session = ctx.obj
    items = _evidence(evidence, evidence_json)
    try:
        note = add_note(session.store(), claim, items, scope_template=template or "", scope_band=band or "")
    except NoteRejected as exc:
        typer.secho(str(exc), err=True)
        for item in exc.verification["items"]:
            if not item["ok"]:
                typer.secho(f"  {item['index']}. {item['asset_id'] or '(no id)'}: {item['reason']}", err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
    typer.echo(f"recorded {note['note_id']}: {note['status']}, {len(note['evidence'])} quote(s) verified")


@note_app.command("list")
def note_list(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status", help="pending_review, approved, rejected, superseded.")] = None,
    template: Annotated[str | None, typer.Option("--template", help="Notes scoped to this template family.")] = None,
    retired: Annotated[bool, typer.Option("--retired", help="Include superseded notes.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """The design notes on record. Superseded ones are left out unless asked for."""
    session: Session = ctx.obj
    found = session.store().list_notes(status=status, scope_template=template, retired=retired)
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
    _show_note(ctx, note_id, json_output)


@note_app.command("approve")
def note_approve(
    ctx: typer.Context,
    note_id: Annotated[str, typer.Argument(help="A note id from `dkb note list`.")],
    reason: Annotated[str, typer.Option("--reason", help="Why you stand behind it.")] = "",
) -> None:
    """Let a note take part: you stand behind its evidence. It is then linked to what it cites."""
    from .memory import approve_note

    session: Session = ctx.obj
    try:
        approve_note(session.store(), note_id, reason=reason)
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
    typer.echo(f"approved {note_id}: it now takes part")


@note_app.command("reject")
def note_reject(
    ctx: typer.Context,
    note_id: Annotated[str, typer.Argument(help="A note id from `dkb note list`.")],
    reason: Annotated[str, typer.Option("--reason", help="Why it was turned down.")] = "",
) -> None:
    """Turn a note down. It stays on record and takes no part."""
    from .memory import reject_note

    session: Session = ctx.obj
    try:
        reject_note(session.store(), note_id, reason=reason)
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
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
    from .memory import NoteRejected, supersede

    session: Session = ctx.obj
    items = _evidence(evidence, evidence_json)
    try:
        result = supersede(session.store(), note_id, claim, items, scope_template=template or "",
                           scope_band=band or "", reason=reason)
    except NoteRejected as exc:
        typer.secho(str(exc), err=True)
        typer.secho("the old note was left as it was", err=True)
        raise typer.Exit(code=1) from exc
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    session.store().commit()
    typer.echo(f"note {note_id} is superseded by {result['new']['note_id']}")


# ------------------------------------------------------------------- trade-offs
def _objectives(items: list[str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in items:
        name, sep, direction = item.rpartition(":")
        if not sep:
            name, direction = item, "min"
        direction = direction.strip().lower() or "min"
        if not name.strip() or direction not in ("min", "max"):
            raise typer.BadParameter('an objective is written "<metric>:min" or "<metric>:max"',
                                    param_hint="--objective")
        out.append({"metric": name.strip(), "direction": direction})
    if len(out) < 2:
        raise typer.BadParameter("a trade-off needs at least two objectives", param_hint="--objective")
    return out


@app.command()
def pareto(
    ctx: typer.Context,
    template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
    objective: Annotated[
        list[str] | None,
        typer.Option("--objective", "-o", help='A recorded metric and which way is better: "s11_db_max_in_band:min". '
                    "At least two."),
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
    from .pareto import compute_pareto_front

    session: Session = ctx.obj
    objectives = _objectives(objective or [])
    try:
        found = compute_pareto_front(session.store(), template, objectives, real_only=not allow_fake, limit=limit)
    except ValueError as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if json_output:
        _emit(found, True)
        return
    wanted = " / ".join(f"{item['metric']} {item['direction']}" for item in objectives)
    typer.echo(f"{template}: {found['n_points']:,} point(s), {found['n_excluded']:,} left out for a missing metric; "
               f"Pareto front {len(found['front'])} of them  ({wanted})")
    for point in found["front"]:
        values = "  ".join(f"{name}={value:g}" for name, value in point["objective_values"].items())
        typer.echo(f"  cost {point.get('cost')}  {point.get('fidelity_tier') or point.get('channel') or ''}  "
                   f"{json.dumps(point.get('params'), ensure_ascii=False)}  {values}  id={point['asset_id']}")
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
        str | None, typer.Option("--trials", help="JSON file of the target's own trials [{params, metrics}]: adds the "
                                                   "ranking-consistency weights.")
    ] = None,
    top_k: Annotated[int, typer.Option("--top", help="How many source tasks.")] = 5,
    json_output: Annotated[bool, typer.Option("--json", help="Print JSON.")] = True,
) -> None:
    """For a target with no exact match in the library: the nearest recorded tasks and a first-order scaling.

    The scaling moves the recorded lengths with the guided wavelength
    (1 / (f sqrt(er))). It is a derived starting range, labelled as one on
    every number, and has to be checked with a solver.
    """
    from .transfer import compute_rgpe_weights, match_source_tasks, suggest_scaled_bounds

    session: Session = ctx.obj
    wanted = substrate
    if substrate and "=" in substrate:
        wanted = {}
        for pair in substrate.split(","):
            key, sep, value = pair.partition("=")
            if not sep or key.strip() not in ("er", "h", "h_mm"):
                raise typer.BadParameter('write the substrate as a name or "er=3.66,h=0.508"',
                                         param_hint="--substrate")
            wanted["h_mm" if key.strip() in ("h", "h_mm") else "er"] = float(value)
    try:
        sources = match_source_tasks(session.store(), template=template, band_ghz=list(band) if band else None,
                                     substrate=wanted, top_k=top_k, substrates=session.config().substrates)
        scaled = suggest_scaled_bounds(session.store(), template, target_band_ghz=list(band) if band else None,
                                       target_substrate=wanted, substrates=session.config().substrates)
    except (ValueError, RuntimeError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    result: dict[str, Any] = {"template": template, "band_ghz": list(band) if band else None, "sources": sources,
                              "scaled_bounds": scaled}
    if trials:
        try:
            own = json.loads(Path(trials).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            typer.secho(f"cannot read the trials: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        result["weights"] = compute_rgpe_weights(own, sources)
    if not json_output:
        for source in sources:
            typer.echo(f"  source {source['run_id']}  {source['template_family']}  band {source.get('band_ghz')}  "
                       f"distances {json.dumps(source['distances'])}")
        for name, entry in scaled.get("scaled_params", {}).items():
            if entry.get("scaled"):
                typer.echo(f"  {name}: {entry['suggested_range']['low']} to {entry['suggested_range']['high']} mm "
                           f"(x{entry['scale_factor']['median']}, from {entry['n_sources']} point(s))")
            else:
                typer.echo(f"  {name}: not scaled ({entry.get('reason')})")
        for warning in scaled.get("warnings", []):
            typer.echo(f"  {warning}")
        typer.echo("derived by first-order wavelength scaling: a starting range, to be checked with a solver")
        return
    _emit(result, True)


@app.command("export-dataset")
def export_dataset(
    ctx: typer.Context,
    template: Annotated[str, typer.Argument(help="Template family, e.g. wilkinson_power_divider.")],
    out: Annotated[str, typer.Option("--out", help="A new folder for the dataset.")],
    format: Annotated[str, typer.Option("--format", help="jsonl (always works) or parquet (needs pyarrow).")] = "jsonl",
    split_by: Annotated[str, typer.Option("--split-by", help="Group the split by run or by study.")] = "run",
    allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
    fractions: Annotated[
        tuple[float, float, float] | None, typer.Option("--fractions", help="train val test, e.g. 0.7 0.15 0.15.")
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
    from .dataset_export import DatasetRefused
    from .dataset_export import export_dataset as write_dataset

    session: Session = ctx.obj
    try:
        result = write_dataset(session.store(), Path(out), template=template, format=format, split_by=split_by,
                               real_only=not allow_fake, fractions=fractions, seed=seed, points=points)
    except DatasetRefused as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except (ValueError, RuntimeError, OSError) as exc:
        typer.secho(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    parts = "  ".join(f"{name} {info['rows']:,} rows in {info['groups']} group(s)" for name, info in result["splits"].items())
    typer.echo(f"wrote {out}: {result['rows']:,} row(s) of {template}  {parts}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
