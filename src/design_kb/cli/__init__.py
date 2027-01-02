"""Command line interface package: ``dkb``."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
from typer.core import TyperGroup

from .. import __version__
from . import analyze, design, ingest, manage, search
from .common import (
    EMBED_KINDS,
    JsonFlag,
    Session,
    _configured_encoder,
    _configured_reranker,
    _emit,
    _n,
    _print,
)
from .manage import dedup_app


def _hoist_global_home(args: list[str]) -> list[str]:
    """Allow global ``--home <path>`` or ``--home=<path>`` to appear after a subcommand."""
    if not args or args[0].startswith("--"):
        return args
    hoisted: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            rest.extend(args[i:])
            break
        if tok == "--home" and i + 1 < len(args):
            hoisted.extend([tok, args[i + 1]])
            i += 2
            continue
        if tok.startswith("--home="):
            hoisted.append(tok)
            i += 1
            continue
        rest.append(tok)
        i += 1
    # Only hoist when a subcommand token precedes --home (never break subcommand-local --home flags).
    if not hoisted:
        return args
    sub = rest[0] if rest else ""
    if sub in {"mcp", "serve"}:
        return args
    return [*hoisted, *rest]


class _DKBGroup(TyperGroup):
    def parse_args(self, ctx, args):  # type: ignore[override]
        return super().parse_args(ctx, _hoist_global_home(list(args)))


app = typer.Typer(
    cls=_DKBGroup,
    no_args_is_help=True,
    add_completion=False,
    help=(
        "rfauto-kb (repo) / design-kb (package) / design_kb (import) / dkb (CLI): "
        "a local knowledge base for engineering design files."
    ),
)
roots_app = typer.Typer(no_args_is_help=True, help="Manage the folders that get scanned.")
models_app = typer.Typer(no_args_is_help=True, help="Inspect and test optional model endpoints.")
graph_app = typer.Typer(no_args_is_help=True, help="The relations between assets: make them, look at them.")
note_app = typer.Typer(no_args_is_help=True, help="Design notes: what was learned, held to its evidence.")

app.add_typer(roots_app, name="root")
app.add_typer(models_app, name="models")
app.add_typer(graph_app, name="graph")
app.add_typer(note_app, name="note")
app.add_typer(dedup_app, name="dedup")


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"design-kb {__version__}")
        raise typer.Exit(code=0)


@app.callback()
def options(
    ctx: typer.Context,
    home: Annotated[
        Path | None,
        typer.Option("--home", envvar="DKB_HOME", help="Library folder."),
    ] = None,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="No progress output.")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
) -> None:
    """Library folder defaults to $DKB_HOME, else ~/.design-kb."""
    session = Session(home, quiet, verbose)
    ctx.obj = session
    ctx.call_on_close(session.close)


ingest.register(app, roots_app)
search.register(app)
design.register(app)
analyze.register(app)
manage.register(app, models_app, graph_app, note_app)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
                if enc and enc != "utf8":
                    reconfigure(errors="replace")
            except (AttributeError, OSError, ValueError):
                pass
    app()


__all__ = [
    "EMBED_KINDS",
    "JsonFlag",
    "Session",
    "_configured_encoder",
    "_configured_reranker",
    "_emit",
    "_n",
    "_print",
    "app",
    "graph_app",
    "main",
    "models_app",
    "note_app",
    "roots_app",
]
