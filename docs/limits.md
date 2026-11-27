# Limits and known gaps

These are measured facts about 0.1.0, stated plainly so you can plan around
them.

## Search

- **Word search is monolingual.** A Chinese question does not find an English
  passage, and the other way round: CJK text is indexed as single characters
  plus adjacent pairs, Latin text as words. There is no translation and no
  cross-language model unless you configure the optional vector layer.
- **Stemming is shallow.** The full-text index stems English with SQLite's
  Porter tokenizer, which does not merge every word form: `placed` finds
  `place`, but `placement` does not find `place`. Queries are rescued by the
  ranking: a passage holding fewer of your words still comes back, lower,
  with its `coverage`.
- **Abbreviations are not bridged.** `eval` does not match `evaluation`,
  `rev` does not match `revision`.
- **`total` is a pool, not an answer count.** It counts every asset holding
  at least one of the query's words, and it is large for common words. Use
  `--min-coverage` (CLI and MCP) to require more of the query's words.
- **Speed.** On a library of about 123,000 assets, a query whose words are
  very common takes 0.04 to 1.8 seconds. A query mixing several very common
  words can return thousands of partial matches; narrow with `--kind`,
  `--ext`, `--root` or more specific words.
- **Short texts win ties.** In a library that also holds many logs and
  documents, a generic technical query can be followed by short log
  fragments: bm25 favours short texts when coverage ties.
- **Copies are folded by the words they share.** After `dkb dedup mark`,
  assets of one kind that hold at least the configured share of their
  distinct words in common (0.9 by default) fold behind one hit, even where
  a detail of the text differs; the others are listed on the hit. The share
  is counted exactly for a text of up to 64 distinct words and estimated
  within a few percent for a longer one, so two long texts a handful of
  words apart always count as copies. Most of what the near pass finds on a
  real library is boilerplate — catalog entries of solver output files.
- **A question nothing matches strongly takes longer.** With a reranker, a
  pool whose best score is below 0.12 is widened, up to two more pools. On
  a busy CPU that took such questions from about 6 to 12–17 seconds (the
  reranker reads 0.2 seconds per passage there). What it promotes is the
  best of a weak pool: on the real set it brought one answer from nowhere
  to first and pushed another from first to third.
- **An approximate vector index is not the default.** Measured on 31,864
  vectors of 1024 dimensions: the exact scan answers in about 3 ms; an HNSW
  graph was 1.75 times faster and missed 6–9% of the top ten on real
  questions. Nothing above 52,000 vectors has been measured, so `auto` keeps
  the exact scan up to 200,000 and a named backend is a choice you make.

## Reading files

- **OCR is only as good as its engine.** On a label with wide letter spacing
  it merged words (`EVAL BOARD WD-2242 REV B` was read as
  `EVALBOARDWD-2242REVB`), so label pictures are found mainly by file name.
  Low-confidence lines are kept and marked, not corrected.
- **PDF table recognition is heuristic.** Tables without ruling lines are
  detected by alignment; unusual layouts can misassign columns.
- **The Docling backend has not been run with the real package.** Its guard,
  its reading order and its fallback to the default reader are tested against
  a stand-in; a first run with Docling installed may meet a difference in
  its API.
- **Proprietary formats are not read without their vendor software.** An
  Ansys project is read (L2) only with AEDT installed, `ansys_read` on, and a
  licence available; a binary Altium document is registered with a note, not
  parsed.
- **Old Office formats need LibreOffice** (`office_converter`); until it is
  found, those files wait at the catalog with the reason in `dkb coverage`.
- **Layout coverage is top-level only.** From a GDSII file the drawn coverage
  is computed for polygons placed in the top cell; a hierarchy that places
  everything through references reports cells, layers and extent but no
  coverage.

## Structure and semantics

- **The context pack reads names, not meaning.** It recognises template
  families, frequencies, substrates and solver names it has aliases for;
  anything else falls through to word search. Nothing infers beyond matching
  names.
- **Model output is held back.** What a configured model says waits in the
  review queue; nothing is searchable until a person approves it. A caption
  cannot be machine-checked and says so in its record.
- **Vectors are word-overlap unless you bring a model.** The built-in encoder
  is not semantic: "power divider" and "Wilkinson" are strangers to it. A
  local ONNX sentence-embedding model changes that; none is downloaded.

## Packaging

- The `all` extra includes `ansys` (PyAEDT), which brings a larger dependency
  tree; on machines without Ansys it installs but is used only when
  `ansys_read` is switched on. The other extras install and work without it.
- The `docling` extra brings a large machine-learning stack and is not part
  of `all`.

## The local page

- **The charts were checked on synthetic data.** The S-parameter curves, the
  Smith chart and the Pareto scatter were exercised in one browser against a
  small made-up library; curve points come from the source files on disk, so
  a library whose roots are not mounted shows notes instead of curves.
