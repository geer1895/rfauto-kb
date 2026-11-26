# Changelog

All notable changes to design-kb are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[SemVer](https://semver.org/).

## 0.1.0 - 2026-11-26

First public release. A local-first, plugin-based knowledge base for
engineering design files: read-only indexing into a SQLite library,
full-text and structured search, MCP serving (stdio and Streamable HTTP),
prior and context packs, optional connectors and an optional model layer
behind a review queue.

### Added

- **Core library.** SQLite store (schema 5), ingestion pipeline, connector
  registry (built-ins plus third-party packages through the
  `design_kb.connectors` entry-point group), and the `dkb` command line.
- **Scan guarantees.** Source trees are only ever read; while a real scan
  runs, an audit-hook write guard makes this process unable to write into
  the roots. Scans are resumable and idempotent; one broken file is
  recorded as `degraded` with its reason and never stops a scan; a
  connector that reports nothing is recorded as `empty`.
- **Five levels of understanding** per file: catalog (0), parsed (1), tool
  (2, vendor tool on a copy), document (3, headings/tables/figures with
  page references), semantic (4, approved model output with evidence).
- **Connectors.** Documents: PDF (pages, headings, tables, figures; scanned
  pages through OCR), Word, PowerPoint, Excel, legacy Office formats via
  LibreOffice, HTML, EPUB, plain text and Markdown. Engineering: SPICE
  netlists, Verilog/SystemVerilog/VHDL, digital constraint sidecars,
  Touchstone/CITIfile/MDIF, CSV/TSV tables, NPY/NPZ/HDF5/MAT/Parquet,
  scripts and notebooks, CAD formats, KiCad and Eagle boards, Gerber,
  Excellon, IPC-D-356, ODB++, SVG and bitmap pictures. Ansys electronics
  projects (L2) through PyAEDT on a copy, off by default. ZIP archives are
  expanded and their members processed by their own connectors. A folder
  holding a trigger file can be claimed whole by one connector.
- **Search.** Full text over English, numbers and Chinese (CJK indexed as
  characters plus adjacent pairs; English stemmed), ranked first by how
  many of the query's words a hit holds, then bm25; each hit reports its
  coverage; `--min-coverage` requires more. Structured `--where` filters on
  JSON fields, `--kind`, `--root`, `--ext`; `dkb stats` groups counts by one
  field; `dkb coverage` shows what was understood and what still has no
  connector.
- **Evaluation.** `dkb eval` scores retrieval against a YAML case set
  (recall@k, MRR); cases needing a missing optional library are skipped,
  never passed; a look-alike file must not outrank the expected hit.
- **`dkb demo`.** One command: synthetic sample files, a library of their
  own, and a scored evaluation.
- **Prior and context packs.** `dkb prior` ranks a template family's
  historical design points with provenance (params, cost, solver tier,
  band, tool commit), never rescaling between bands or substrates and
  excluding stand-in-channel points unless asked. `dkb context` gathers,
  for a question in plain words, the family's runs, its best points and the
  passages that speak to the rest, each with its origin, within a character
  budget. `dkb graph` shows what an asset states links to.
- **Promotions.** `dkb promote`/`dkb unpromote` record a person's judgement;
  promoted designs lead the packs.
- **Incremental rescans.** Each file records its connector's version stamp,
  including the optional libraries present and the settings followed;
  installing a library or changing a setting makes the next ordinary scan
  re-read the affected files.
- **MCP server.** `dkb mcp` serves status, coverage, search, get, stats,
  prior packs, context packs, the asset graph and guarded scans as `dkb_*`
  tools, over stdio or Streamable HTTP (loopback by default; usable from a
  plain JSON-RPC client).
- **Optional model layer.** OpenAI-compatible chat/vision endpoints
  (configured, never assumed; the API key is read from an environment
  variable at call time and never stored), a review queue where extracted
  values are kept only when the model's supporting quote appears verbatim
  in the document, and approval as level-4 assets with full provenance.
  Vectors from the built-in word-hashing encoder or a local ONNX model;
  `dkb embed` / `dkb similar`; reciprocal rank fusion.
- **Scrubbed exports.** `dkb export` writes selected assets (JSON,
  Markdown, and a portable mini-library), scrubbed of machine details and
  then checked; while the check recognises anything the pack is refused;
  NDA roots never leave.
- **Warm-start benchmark** (`benchmarks/`): a paired protocol (cold vs
  history-fed vs random-fed) with per-pair histories, post-call checks and
  recorded results; on the one task measured so far, warm-starting from
  history saved nothing.
- **Documentation** under `docs/`, and this changelog.

### Hardening

- An adversarial suite (`tests/test_hostile.py`, 64 tests, all fixtures built
  in code) attacks every reader with hostile files: zip bombs and lying sizes,
  path traversal, empty and NUL-bearing member names, nested archives, XML
  entity expansion and billion-laughs payloads, scripts and event handlers in
  HTML and SVG, decompression bombs, private EXIF, non-numeric and huge CAD
  coordinates, encrypted and malformed PDFs, Office files with macros and
  sheets that claim a million rows, JSON and YAML bombs, recursive aliases,
  object-construction tags, trigger files that claim paths outside their
  folder, files that vanish mid-scan, and a connector that tries to write into
  the source. Each must end as a recorded failure or a truthful note, inside
  the time and size caps, with the source tree unchanged.
- What the suite found and this release fixes: one file's failure could stop a
  whole scan; the size an archive's directory claims was trusted for hashing
  and for scratch writes; a member whose hash had been skipped degraded its
  whole archive; non-numeric CAD coordinates crashed the reader; a YAML alias
  bomb was serialised before anyone looked at its size; PDF reading had no
  time budget and scanned pages were rendered without a pixel budget; macros
  in Office files went unreported; the OCR pixel budget did not apply to
  pictures given by path; `.aedtz` projects were unpacked with `extractall`.

### Changed

- Since the first internal commits: ranking by query-word coverage with
  stop words removed; the full-text index gained English stemming (schema
  5, older libraries are rebuilt automatically); `dkb search --min-coverage`
  replaced nothing-for-a-missing-word behaviour.

[Unreleased]: format connectors keep being added; see docs/limits.md for
known gaps.
