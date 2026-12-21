# Troubleshooting

## `dkb doctor` says FTS5 is missing

Full-text search needs SQLite's FTS5 module. Every normal CPython build has
it; stripped-down Python distributions (some Office suites ship one) do not.
Use a regular Python, and make sure `dkb` on your PATH is the one from that
Python's `Scripts/` folder.

## A scan reports files as `degraded`

`dkb coverage` shows, per extension, the statuses; the scan log
(`logs/dkb.log` in the library) carries the reasons. Common ones:

- *old Office formats*: install LibreOffice or point the
  `office_converter` setting at it; the next scan picks the files up by
  itself (no `--force` needed).
- *PyAEDT is not installed* / *read through AEDT only when ansys_read is
  on*: the `ansys` connector refuses by design until both are true.
- A connector raised on one file: that file alone is affected; the scan
  continues.

## A scan reports `empty` for a file

A connector claimed the file but extracted nothing (for example a text file
with no content the connector keeps). The file stays findable at level 0.

## A file changed but the scan skips it

Files are skipped when size and mtime are unchanged and the version stamp is
the same. If an editor preserved the mtime (or you copied a tree with
timestamps), use `dkb scan --force` once.

## Search finds too much / `total` is huge

`total` counts every asset holding at least one of the query's words. Ask
for `--min-coverage 1` (every word), or add `--kind`, `--ext`, `--root`, or
more specific words. See [limits](limits.md#search).

## A Chinese query finds nothing in English text (and the reverse)

Word search is monolingual by design; see [limits](limits.md). Configure the
optional vector layer if you need cross-language recall.

## `dkb mcp` exits with "the MCP SDK is not installed"

The core has no MCP dependency. Install the extra from a source checkout:
`pip install -e ".[mcp]"`.

## `dkb demo` refuses: "not empty"

The demo writes only into a new or empty folder so it can never overwrite
anything. Give it `--folder <new place>` or remove the old one.

## `dkb export` refuses to write

The check still recognises a machine detail in the pack. The error names the
places and patterns; fix the source records or the selection, or (only when
you understand what it found) `--force`, which writes the pack and says so
in its manifest.

## MCP HTTP: the client cannot reconnect

The server hands out a session id on `initialize` (the `Mcp-Session-Id`
response header); every later request must carry it. A client that skipped
`initialize`, or drops the header, gets errors. See [MCP integration](mcp.md).

## Models: `dkb caption` says no model is configured

Nothing is asked unless `[models]` in `dkb.toml` sets at least
`chat_base_url` and `chat_model`. This is by design, not a fault.

## A root will not scan: "a root must not be the library folder"

The library folder (and anything inside it) cannot be a root — the scanner
would index its own database. Register the folders your files live in; keep
the library somewhere else.

## venv-like folders are skipped

Any folder whose name ends in `venv`, and `site-packages`, are never
indexed; a record that an exclusion now covers is dropped on the next scan.
Rename the folder if the material inside is real content.
