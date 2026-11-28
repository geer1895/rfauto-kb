# design-kb

A local-first, plugin-based knowledge base for engineering design files.
Point it at folders of designs, simulations, datasheets, books, netlists,
measurements, CAD and boards. It catalogs everything, reads what it can
without vendor software, and answers questions with citations back to the
original file. Nothing is sent anywhere: the library, the search index and
every by-product live in one folder on your machine.

**What it is not:** it does not compute physics and does not produce design
numbers of its own. It organises and retrieves what is already recorded in
your files, and it reports a tool's conclusion as that tool's conclusion. A
value that was derived along the way (a count, an extremum) is labelled as
derived. When a model is configured, its output goes through a review queue
and nothing it said is searchable until a person approves it.

## Install

```bash
pip install design-kb                 # core: catalog, full text, structured search
pip install "design-kb[mcp]"          # + serve the library over MCP
pip install "design-kb[docs,ocr,mcp]" # + PDF/Office/HTML, text recognition, MCP
pip install "design-kb[all]"          # everything that installs cleanly (see docs/limits.md)
```

Every extra works offline, and nothing downloads a model at run time. The
dependency trees were audited for 0.1.0: no package is GPL or LGPL; a few carry
another permissive licence (details in
[docs/contributing.md](docs/contributing.md#dependencies-and-licences)). The
`ansys` extra additionally needs an Ansys Electronics Desktop installation and
its licence.

## Quick start

```bash
pip install "design-kb[docs,ocr]"
dkb demo                                             # sample files + a library of their own + a scored retrieval test
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library context "WD-2242 divider @2.4GHz"
rm -r dkb-demo dkb-demo-library                      # the demo owns exactly these two folders
```

`dkb demo` writes a small, deliberately mixed set of *synthetic* files into a
new folder, indexes them into a library of its own, and scores a retrieval
evaluation set against it. Cases that need a missing extra are reported as
skipped, never as passed. Your own library (`~/.design-kb`, or `$DKB_HOME`) is
never touched. The full walk-through is in [docs/quickstart.md](docs/quickstart.md).

## Highlights

- **Five levels of understanding.** Every file is cataloged (L0); formats
  with a connector are parsed (L1); vendor tools can read projects on a copy
  (L2); documents come apart into headings, tables and figures with page
  references (L3); approved model output sits at L4 with its evidence
  attached.
- **Search without models.** Full text (English, numbers, Chinese) and
  structured field filters work offline. Ranking is by how many of the
  query's words a passage holds, so a missing word never blanks the answer;
  each hit says its coverage.
- **Context packs.** One command gathers, for a question in plain words, the
  runs of the family it names, the best points recorded, and the passages
  that speak to the rest — each with its origin, within a character budget.
- **Relations between assets.** Read out of the records by fixed rules: a
  run uses a template and fired on rules, a trial belongs to a run, a passage
  is part of its document. Search can follow them from its best hits, and each
  result says how it was reached.
- **Design notes held to their evidence.** What was learned goes in with
  verbatim quotes that are checked first; a model's note waits for a person;
  a note a later finding overturns is superseded, never deleted.
- **Trade-offs, transfer, training sets.** The Pareto front of a family's
  recorded points, a first-order scaling to a band or substrate with no exact
  match (labelled as derived on every number), and leak-free dataset exports —
  each saying that it describes what was recorded, not what is true.
- **Copies of one text.** A data lake holds many documents several times.
  `dkb dedup` finds which assets are copies of which, picks one to stand for
  them by where it sits, and from then on search folds the copies behind one
  hit, lists the others on it, and embedding skips them. Nothing is deleted.
- **RF and EDA formats.** Netlists, S-parameter files (Touchstone 1.x and 2.0,
  CITIfile, MDIF), layout (GDSII without any extra, OASIS with one), boards,
  CAD, tables and arrays, with derived quality fields where the data allows
  (−10 dB bandwidth, reciprocity, the largest singular value).
- **A local page with RF charts.** `dkb serve` draws S-parameter curves with
  the target band, an S11 Smith chart and a Pareto front as inline SVG — no
  CDN, no web font, loopback only. Two complete themes (ink dark, paper
  light) with a switch in the header that redraws the charts and is
  remembered.
- **MCP server.** The same library over stdio for IDEs and agents, or over
  HTTP (loopback by default) for a web front end: tools with annotations and
  output schemas, read-only resources, and the prompts for the workflows that
  recur in RF work.
- **Read-only sources.** A scan opens the source tree only for reading, and
  the process is made unable to write into it while it runs. Interrupting and
  re-running a scan is safe; one broken file never stops it.
- **Exports you can hand to someone.** Selected assets are scrubbed of
  machine details and checked; while the check still recognises anything, the
  pack is refused. A root marked NDA never leaves.

## Documentation

| | |
|---|---|
| [Quickstart](docs/quickstart.md) | install, first library, first questions |
| [Architecture](docs/architecture.md) | the library folder, the scan guarantees, the levels |
| [Configuration](docs/configuration.md) | every setting in `dkb.toml` |
| [CLI reference](docs/cli.md) | every command and option |
| [Connectors](docs/connectors.md) | what is read, and how far |
| [Writing a connector](docs/writing-a-connector.md) | the contract, a runnable example, versioning |
| [Search and retrieval](docs/search.md) | ranking, coverage, filters, evaluation sets |
| [MCP integration](docs/mcp.md) | stdio and HTTP, the tool list, client snippets |
| [The optional model layer](docs/models.md) | vectors, model endpoints, the review queue |
| [Privacy and security](docs/privacy.md) | what is read, what is written, what never leaves |
| [Using it next to rfauto](docs/rfauto.md) | runs, priors, warm-start benchmarks |
| [Benchmarks](docs/benchmarks.md) | the warm-start protocol and recorded results |
| [Limits and known gaps](docs/limits.md) | what the search cannot do yet, honestly |
| [Troubleshooting](docs/troubleshooting.md) | common failures and what they mean |
| [Contributing](docs/contributing.md) | development setup, tests, licence |

## Relationship to rfauto

[rfauto](https://github.com/geer1895/rfauto) is a separate, independently
developed tuning tool. design-kb ships connectors that read the folders and knowledge
files rfauto writes, so one library can hold a project's tuning history next
to its datasheets and measurements; details and a worked example are in
[docs/rfauto.md](docs/rfauto.md). The two projects are independent:
design-kb neither imports rfauto nor bundles it, and every rfauto-related
feature is off until such folders are added as roots.

## Status

0.1.0, beta: the storage, ingestion, search, MCP and export cores are in
place and covered by tests; format connectors keep being added. See
[CHANGELOG.md](CHANGELOG.md) and [docs/limits.md](docs/limits.md) before
relying on it.

## License

Apache-2.0 (see [LICENSE](LICENSE)). Dependencies must carry a permissive
licence, and no GPL or LGPL package is accepted; what the 0.1.0 audit found is
summarised in
[docs/contributing.md](docs/contributing.md#dependencies-and-licences).
