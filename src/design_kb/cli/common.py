"""Shared CLI session state, option annotations, and formatting helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer

from ..config import LibraryConfig
from ..logging import setup_logging
from ..store import Store
from ..vectors import DEFAULT_EMBED_KINDS

EMBED_KINDS = list(DEFAULT_EMBED_KINDS)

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

    def hint_if_missing_library(self) -> None:
        """Emit a stderr hint when ``--home`` lacks ``dkb.sqlite3`` (never alters stdout)."""
        if self.home is None:
            return
        db_path = self.home / "dkb.sqlite3"
        if db_path.is_file():
            return
        candidates: list[Path] = [Path(f"{self.home}-library")]
        if self.home.name.lower() == "library":
            candidates.append(self.home.parent.parent / f"{self.home.parent.name}-library")
        sibling = next((c for c in candidates if (c / "dkb.sqlite3").is_file()), None)
        if sibling is not None:
            typer.echo(
                f"hint: no library found at {self.home}; did you mean {sibling}?",
                err=True,
            )
        else:
            typer.echo(
                f"hint: no initialized library at {self.home} (missing dkb.sqlite3).",
                err=True,
            )

    def store(self, *, require_existing: bool = False, suppress_hint: bool = False) -> Store:
        if self._store is None:
            config = self.config()
            db_path = config.home / "dkb.sqlite3"
            if require_existing and not db_path.is_file():
                if not suppress_hint:
                    self.hint_if_missing_library()
                typer.secho(
                    f"no initialized library at {config.home}; run 'dkb --home {config.home} init' first.",
                    err=True,
                )
                raise typer.Exit(code=1)
            if not suppress_hint:
                self.hint_if_missing_library()
            config.home.mkdir(parents=True, exist_ok=True)
            self._store = Store.open(db_path)
        return self._store

    def close(self) -> None:
        if self._store is not None:
            try:
                self._store.close()
            finally:
                self._store = None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        typer.echo(data)


def _print(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _n(value: int) -> str:
    return f"{value:,}"


def _indent(value: Any, limit: int | None = None) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    if limit and len(text) > limit:
        text = text[:limit] + f"\n… ({len(text) - limit} more characters)"
    return "\n".join("    " + line for line in text.splitlines())


def _configured_encoder(config: LibraryConfig, override: str | None = None) -> Any:
    spec = override if override is not None else config.models.vector_encoder
    if not spec:
        return None
    from ..vectors import encoder_cached

    prov = config.models.onnx_provider
    return encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)


def _configured_reranker(config: LibraryConfig, *, enabled: bool = True) -> Any:
    if not enabled or not config.models.reranker:
        return None
    from ..vectors import reranker_cached

    prov = config.models.onnx_provider
    return reranker_cached(config.models.reranker, provider=prov) if prov else reranker_cached(config.models.reranker)


def _read_json_file(path: Path) -> Any:
    from ..textutil import read_text_auto

    return json.loads(read_text_auto(Path(path)))
