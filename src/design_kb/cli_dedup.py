"""The ``dkb dedup`` commands: look at the copies in the library, or mark what stands for them.

Both commands read the assets and their file paths. Only ``mark`` writes, and
what it writes is the derived mapping in ``asset_duplicates``: replaceable at
any time, nothing else in the library changes.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated, Any, Protocol

import typer

if TYPE_CHECKING:
    from .config import LibraryConfig
    from .store import Store

app = typer.Typer(
    no_args_is_help=True,
    help="Copies of one text across folders: look at them, or mark the asset that stands for them.",
)

JsonFlag = Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")]
SimilarityOption = Annotated[
    float | None,
    typer.Option(
        "--similarity",
        help="Share of distinct words two texts must hold in common to count as copies. "
             "Default: [dedup] similarity.",
        min=0.5,
        max=1.0,
    ),
]
MinCharsOption = Annotated[
    int | None,
    typer.Option(
        "--min-chars",
        help="Compare for nearness only texts at least this long; shorter ones group only as exact "
             "copies. Default: [dedup] min_chars.",
        min=0,
    ),
]
KindOption = Annotated[
    list[str] | None,
    typer.Option("--kind", help="Only this asset kind. Repeatable. Default: every kind."),
]
LimitOption = Annotated[
    int,
    typer.Option("--limit", help="How many of the largest clusters to show.", min=0),
]


class _Session(Protocol):
    """What the commands use of the CLI session (see cli.Session)."""

    def config(self) -> LibraryConfig: ...
    def store(self) -> Store: ...


def _settings(session: _Session, similarity: float | None, min_chars: int | None) -> tuple[float, int]:
    config = session.config().dedup
    agree = float(config.similarity if similarity is None else similarity)
    short = int(config.min_chars if min_chars is None else min_chars)
    return agree, short


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        typer.echo(data)


@app.command("report")
def report(
    ctx: typer.Context,
    json_output: JsonFlag = False,
    similarity: SimilarityOption = None,
    min_chars: MinCharsOption = None,
    kind: KindOption = None,
    limit: LimitOption = 20,
) -> None:
    """Find the copies among the library's texts and show the largest clusters.

    Reads the library; never writes.
    """
    from .dedup import find_duplicates, report_text, report_to_dict

    session: _Session = ctx.obj
    agree, short = _settings(session, similarity, min_chars)
    store = session.store()
    found = find_duplicates(store, similarity=agree, min_chars=short, kinds=kind or None)
    if json_output:
        _emit(report_to_dict(found), True)
    else:
        typer.echo(report_text(found, store, limit=limit))


@app.command("mark")
def mark(
    ctx: typer.Context,
    json_output: JsonFlag = False,
    similarity: SimilarityOption = None,
    min_chars: MinCharsOption = None,
    kind: KindOption = None,
) -> None:
    """Find the copies and write which asset stands for each, replacing the marks of the kinds covered.

    The ``near_duplicate_of`` relations are made again from what was written.
    """
    from .dedup import find_duplicates, mark_duplicates

    session: _Session = ctx.obj
    agree, short = _settings(session, similarity, min_chars)
    store = session.store()
    found = find_duplicates(store, similarity=agree, min_chars=short, kinds=kind or None)
    written = mark_duplicates(store, found)
    from .graph import index_duplicates

    written["relations"] = index_duplicates(store)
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
