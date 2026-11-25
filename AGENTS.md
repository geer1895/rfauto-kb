# Working on design-kb

Rules for anyone (human or agent) changing this repository.

## Invariants

- **Source folders are read-only.** Code that processes a file opens it for
  reading only. Scratch goes under `<library>/tmp`, by-products under
  `<library>/derived`. Nothing is ever written next to a source file.
- **No physics numbers.** The library reports what files record. Anything
  derived carries `method` and `evidence` saying how it was obtained.
- **No verdicts of our own.** Health, pass or fail, freshness: record what the
  producing tool wrote, never re-judge.
- **No import coupling.** This package never imports another design tool's
  modules. Integration is through files, JSON, the command line or MCP.
- **License hygiene.** Dependencies must be MIT, BSD or Apache. GPL, AGPL,
  LGPL and non-commercial licenses are out, including as optional extras.
  Check the license on PyPI before adding a dependency.
- **No runtime downloads.** A library that fetches models on first use is not
  a dependency. Tests and ingestion must work offline.

## Ingestion pipeline rules

These come from other projects' outages and have tests:

- The file hash and the hash of the extracted text are recorded separately.
- A connector that yields nothing is `empty`, which is not a success.
- A scan is resumable: unchanged files are skipped, interrupted scans re-run
  without duplicates, identical files share assets.
- One broken file never stops a scan.
- Walk directories from a single process; spawning a process per file is far
  too slow on Windows.

## Adding a connector

1. Put it in `src/design_kb/connectors/`, claim its extensions, give it a
   `version`. Bump the version whenever extraction output changes: unchanged
   files are re-extracted when the version differs.
2. Yield `AssetDraft` objects. Keep `fields` JSON-safe and small. Put long
   content in `text`.
3. Heavy or optional dependencies go into an extra in `pyproject.toml` and are
   imported inside `extract`, with a clear error if missing.
4. Add tests with small synthetic fixtures under `tests/`. No real project
   data, no machine paths, no hostnames.
5. Run `ruff check .` and `pytest`; both must pass before a commit.

## Commits

One logical step per commit, with a message that says what changed and why.
Never commit machine-specific paths, hostnames, user names or real design data.
