"""Command line interface package: ``dkb``."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from ..cli_dedup import app as dedup_app
from . import design, ingest, manage, search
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
app.add_typer(dedup_app, name="dedup")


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
    session = Session(home, quiet, verbose)
    ctx.obj = session
    ctx.call_on_close(session.close)


ingest.register(app, roots_app)
search.register(app)
design.register(app)
manage.register(app, models_app, graph_app, note_app)


def main() -> None:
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
