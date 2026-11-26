# Writing a connector

A connector turns one file into asset drafts. It never touches the database,
never writes next to the source file, and must not compute physics: it
reports what the file records, and labels anything it derived as derived.

## The contract

```python
from design_kb.contracts import AssetDraft, Connector, ExtractContext, Level

class MyConnector:                     # duck-typed; no base class to inherit
    id = "my_format"                   # unique, stable
    version = "1"                      # bump when what you report changes (below)
    extensions = ("myf",)              # lowercase, no dot; shared extensions are allowed

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        ...
```

`ctx` gives you:

| Member | Meaning |
|---|---|
| `ctx.file` | `FileRecord`: `path`, `rel_path`, `name`, `ext`, `size`, `mtime_ns`, `content_sha256`, `root_id`, `siblings` (up to 50 names beside it), `container` (archive member?), `depth`. |
| `ctx.read_bytes(limit)` / `ctx.read_text(...)` | The file's content, opened read-only. |
| `ctx.settings` | The ingest settings dict (e.g. `ctx.settings["ocr"]`). |
| `ctx.work_dir` | Scratch inside the library; created on first use, removed afterwards. Copy here before handing a file to an external program. |
| `ctx.derived_dir`, `ctx.save_derived(name, data)` | Persistent by-products (rendered pages, extracted figures), stored inside the library; return their relative path. |
| `ctx.claim(*rels)` | Mark sibling files as part of this one: listed and watched, never read alone. Paths are relative to this file's folder; a claim may never leave its folder. |
| `ctx.ignore_dir(*rels)` | Leave a sibling subfolder out entirely (for solver output with thousands of files). |
| `ctx.logger` | The pipeline's logger. |

Optional class attributes the pipeline understands:

- `optional = ("lib", ...)` — libraries you read through. The pipeline
  appends the ones installed to the version stamp of every file you read, so
  installing one later makes an ordinary scan re-read those files. A program
  you may call instead of a library is named through an ingest setting and
  listed under `settings`, which has the same effect.
- `settings = ("key", ...)` — ingest settings your output depends on;
  changing one re-reads your files on the next scan.
- `triggers = ("meta.json", ...)` — file names that hand their whole folder
  to you. Your file is processed first; use `ctx.claim` / `ctx.ignore_dir`
  for the rest of the folder.
- `accepts(path)` — for a shared extension or a trigger: whether this file
  is really yours. Return `False` and the file falls through to the next
  connector, finally to the catalog. Raise nothing here — any exception
  counts as "not mine".

Yield nothing and the file is recorded as `empty`; raise and it is recorded
as `degraded` at level 0 with the reason, and the scan goes on.

## A complete, runnable example

A connector for a made-up `.para` parameter file (`key = value` lines):

```python
"""Read .para files: one asset per file, keys as fields."""

from __future__ import annotations

from collections.abc import Iterable

from design_kb.contracts import AssetDraft, ExtractContext, Level
from design_kb.textutil import text_hash


class ParaConnector:
    id = "para"
    version = "1"
    extensions = ("para",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        fields: dict[str, object] = {}
        for number, line in enumerate(ctx.read_text(errors="replace").splitlines(), 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            key, sep, value = line.partition("=")
            if not sep:
                raise ValueError(f"line {number} is not key = value: {line[:60]!r}")
            fields[key.strip()] = value.strip()

        text = " ".join(f"{key} = {value}" for key, value in sorted(fields.items()))
        yield AssetDraft(
            kind="record",
            title=ctx.file.name,
            locator="root",
            text=text,
            fields={**fields, "derived": {"method": "nothing derived: every value is copied"}},
            tags=["record", "para"],
            level=Level.PARSED,          # structure parsed deterministically
            method="deterministic",
            evidence={"text_sha256": text_hash(text)},
        )
```

Register it from a third-party package through the entry-point group, and
`dkb doctor` lists it next to the built-ins:

```toml
[project.entry-points."design_kb.connectors"]
para = "my_package.connectors:ParaConnector"
```

## Levels, method, evidence

Set `level` to the highest level your reading honestly reaches: `Level.PARSED`
(1) for deterministic structure, `Level.TOOL` (2) when a vendor tool read a
copy, `Level.DOCUMENT` (3) for headings/tables/figures with locators,
`Level.SEMANTIC` (4) is reserved for approved model output — do not write it
from a connector. Set `method` to `deterministic`, `tool`, `ocr` or `llm`.
Put in `evidence` whatever lets a reader check your reading (source line,
page, converter used). Anything you computed — a count, an extremum — goes
under `fields["derived"]` with its method named.

## The version stamp: when to bump `version`

Every file records which connector read it and that connector's version
stamp: your `version`, plus the optional libraries it found on the machine,
plus the settings you follow. The stamp decides whether a re-scan skips a
file. So:

- **Bump the version whenever what you report changes** — a new field, a
  different structure, a bug fix in what is extracted. Files read by the old
  version are re-read on the next ordinary scan.
- **Do not bump it** for changes that do not change what you report.
- List every library you read through under `optional`, and every ingest
  setting your output depends on under `settings`; the stamp handles the
  rest, and `--force` is never needed for an upgrade.

## House rules

- Open the source file only through `ctx` (read-only). Copy into `work_dir`
  before handing anything to an external program, and give that program the
  scratch folder as its working directory — a tool that drops log files
  should drop them inside the library.
- Keep your own failures as `ValueError("what and why")`; the pipeline
  records them as `degraded` with your message in `dkb coverage`.
- Respect the settings that bound work (`max` limits) so one huge file
  cannot dominate a scan.
- Do not claim or read files outside the folder of `ctx.file`; a claim that
  escapes its folder makes the file degraded.
