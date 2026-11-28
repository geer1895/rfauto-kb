# rfauto-kb

**A local-first, plugin-based knowledge base for engineering design files.**
Point it at folders of designs, simulations, datasheets, books, netlists,
measurements, CAD and boards. It catalogs everything, reads what it can
without vendor software, and answers questions with citations back to the
original file. Nothing is sent anywhere: the library, the search index and
every by-product live in one folder on your machine.

Built to work next to rfauto — and usable entirely on its own.

Formerly design-kb. The repository is rfauto-kb; the Python package is
design-kb; the command is dkb.

English | [简体中文](README.zh-CN.md)

---

## Why this exists

> During the development of [rfauto](https://github.com/geer1895/rfauto), I
> noticed one thing: for local models, design ability is slightly behind the
> strongest open models — and the way to close that gap is to give them clear
> *examples*. In some tests and designs I found that a local model given an
> explicit, worked case improves noticeably. That started the question: how can
> the knowledge already on my machine be put to work, to make a local model
> better at design?
>
> RF engineering happens to lack open-source RAG knowledge bases, so I offer
> this as a starting point (抛砖引玉). I hope it helps people who want to
> organise their own material, or who design with local models where online
> models are not allowed. It works well together with rfauto — and it also
> works entirely on its own.

## What it is — and what it is not

**It is** an indexing and retrieval layer over files you already have: it
scans them read-only, cuts them into searchable *assets* (a passage, a table, a
figure, one design run, one rule), and serves those assets through a CLI, a
local web page and an MCP server. Every answer says which file and which place
inside it the text came from.

**It is not** a physics engine or an autorouter. It does not produce design
numbers of its own. It organises and retrieves what is already recorded, and it
reports a tool's conclusion *as that tool's conclusion*. A value derived along
the way (a count, an extremum, a range) is labelled as derived.

## See it in two commands

```bash
pip install "design-kb[docs,ocr]"
dkb demo
```

`dkb demo` writes 20 synthetic sample files, indexes them into a library of
their own, and scores a retrieval test against the result — about four seconds
on a laptop. Your own library is never touched.

```text
wrote 20 sample files into dkb-demo
library: dkb-demo-library
scan: 19 seen, 19 read, 0 empty, 0 unreadable, 0 failed, in 1.44 s
  1  passed  rank 1  isolation resistor placement
  ...
 20  passed  rank 1  load_s2p function

recall@5 1.00 (20 of 20 scored, 0 skipped)  mrr 1.00  passed (mark 0.9)
```

Then ask it something:

```bash
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library context "WD-2242 divider @2.4GHz"
dkb --home dkb-demo-library serve --port 8765    # http://localhost:8765
```

![Search, ink theme](docs/images/ui-search-dark.png)

## What you get

- **Five levels of understanding per file.** Cataloged (L0) → parsed (L1) →
  read by a vendor tool on a copy (L2) → document structure with page
  references (L3) → approved model output with evidence (L4).
- **Search without models.** Full text over English, numbers and Chinese,
  ranked first by how many of the query's words a passage holds, so a missing
  word never blanks the answer; every hit reports its coverage. Structured
  filters on any JSON field of an asset.
- **Optional local vectors and reranking.** A local ONNX encoder and
  cross-encoder reranker (`bge-m3-int8` and `bge-reranker-v2-m3-int8` in our
  tests) plug into the same search; word and vector candidates are fused and
  reranked. Everything runs offline on the CPU.
- **Copies of one text fold together.** A data lake holds many documents
  several times. A near-duplicate pass finds which assets are copies, picks one
  to stand for them, and search folds the rest behind one hit. Nothing is
  deleted.
- **Design memory.** Prior packs (where a family's parameters have actually
  worked), context packs, diagnostics chained from recorded rules, "find
  designs by spec", a Pareto front of recorded points, first-order transfer to
  another band or substrate, and leak-free dataset exports.
- **Evidence-checked notes.** What you learn goes in with verbatim quotes that
  are checked first; a model's note waits for a person; a note a later finding
  overturns is superseded, never deleted.
- **Read-only sources.** A scan opens the source tree only for reading; while
  it runs, the process is made unable to write into the roots. Interrupting and
  re-running a scan is safe; one broken file never stops it.
- **Three front ends, one library.** `dkb` on the command line, a local web
  page with RF charts (curves, Smith chart, Pareto), and an MCP server with 18
  tools for IDEs and agents.

## Why a knowledge base, not a longer prompt

The premise of this project is narrow: a local model is not short of words, it
is short of the right *examples*. In our own trials, a model given the
library's retrieved, cited passages produced better design answers than the
same model prompted directly or handed a bundle of documents — and with the
same context budget it ranged wider, because the budget went to the passages
that mattered instead of to whatever happened to fit.

Three mechanisms do the work:

- **Retrieval narrows the context to evidence.** The model sees the passages
  that answer the question, each with its file, locator and asset id, instead
  of a long prompt plus a folder it cannot read.
- **Duplicates stop crowding the window.** Copies of one text fold to a single
  place, so several mirrors of the same handbook do not eat the context.
- **The library carries design memory, not just text.** Priors, recorded
  bounds, diagnostic rules and a Pareto front give the model numbers that were
  actually built and measured, with provenance, instead of plausible-sounding
  values.

What the repository measures automatically is **retrieval**, not prose
quality. On a private 165,000-asset library of real engineering files:

| Measure | Result |
|---|---|
| recall@5, 32 questions over real files | **0.9688** (31/32) |
| MRR / nDCG@5 on the same set | **0.8198** / **0.8571** |
| recall@5 / MRR, 22-question sample set | **1.0000** / **0.8788** |
| duplicated assets folded behind one hit | 43,318 in 9,602 clusters |
| design-task set, citation verification | **100%** (synthetic library) |

A controlled model-against-model A/B — the same local model answering from a
raw prompt, from a bundle of documents, and from this library — is not part of
the automated suite yet; it needs a fixed local endpoint. The figures above
measure the part this project owns: whether the right evidence is in front of
the model, with a source it can be held to.

## If you are new to RAG

RAG ("retrieval-augmented generation") is a simple idea: before a model
answers, give it the most relevant passages from *your* documents, so the
answer is grounded in your material instead of the model's memory. To do that,
the documents must first be indexed:

1. **Scan** — walk the folders, record every file, never modify it.
2. **Read** — connectors turn each format into text and fields (a PDF into
   pages and headings, an S-parameter file into ports and curves).
3. **Assets** — the text is cut into searchable units with a pointer back to
   the file and line/page.
4. **Retrieve** — a question is matched by words (exact, robust, offline) and
   optionally by vectors (semantic, cross-language), then reranked.
5. **Answer with citations** — anything returned can be traced, and quotes can
   be verified verbatim.

design-kb does steps 1–4, plus a citation checker for step 5. It does not
generate prose itself: that is the job of the model you plug into it over MCP.

## How it works

```mermaid
flowchart LR
  A["Your folders<br/>(read-only)"] -->|scan, resume, write-guard| B["Connectors<br/>33 built-in formats"]
  B --> C["Assets + FTS5 + vectors<br/>one SQLite library"]
  C --> D["Search<br/>word + vector + rerank<br/>copies folded"]
  C --> E["Tools<br/>prior · diagnose · find<br/>pareto · verify · graph"]
  D --> F["CLI · Web UI · MCP"]
  E --> F
```

### The five levels

| Level | Meaning | Example |
|---|---|---|
| L0 | catalog only | a `.vtu` mesh: name, size, hash |
| L1 | parsed by a connector | a Touchstone file into ports, points, S-parameters |
| L2 | a vendor tool on a copy | an Ansys project read through PyAEDT |
| L3 | document structure | headings, tables, figures with page references |
| L4 | approved model output | a caption or extract a person reviewed |

Files whose format has no connector are still cataloged (L0) and stay
searchable by name and path; `dkb coverage` shows what was understood and what
is still only cataloged.

### Formats read out of the box

33 connectors, all optional-extras aware — a connector whose extra is not
installed steps aside and the file falls back to a catalog entry.

| Family | Formats |
|---|---|
| Documents | PDF (pages, headings, tables, figures; scanned pages through OCR), Word, PowerPoint, Excel, legacy Office via LibreOffice, HTML, EPUB, plain text, Markdown |
| RF & EDA | Touchstone 1.x/2.0, CITIfile, MDIF, SPICE netlists, Verilog/SystemVerilog/VHDL, constraint sidecars, KiCad and Eagle boards, Gerber, Excellon, IPC-D-356, ODB++, GDSII (OASIS with `gdstk`) |
| Data | CSV/TSV tables, NPY/NPZ, HDF5, MAT, Parquet, arrays with derived summaries |
| CAD & images | DXF, STEP, STL, SVG, bitmap pictures, Ansys projects (PyAEDT on a copy) |
| Structure | ZIP archives expanded member by member; a folder holding a trigger file claimed whole by one connector |

The table is generated from the registry:
[`docs/connectors.md`](docs/connectors.md). Writing your own connector is a
single file with an `extract` method — see
[`docs/writing-a-connector.md`](docs/writing-a-connector.md).

### Ranking, honestly

Word search ranks by how many query terms a passage holds, then bm25; each hit
says its coverage, and `--min-coverage 1` requires every word. With vectors
configured, candidates from both sides are fused, copies fold to one hit, and a
reranker rescales the shortlist. The thresholds are documented in
[`docs/search.md`](docs/search.md), including where the method is weak.

Measured on a private 165,000-asset library (the numbers are aggregates, no
content): a 32-question set over real files scored recall@5 0.9688 and MRR
0.8198 with the full stack; a 22-question set over synthetic documents scored
1.0000 and 0.8788. `dkb eval` reproduces such numbers, reports nDCG@k, MAP and
latency percentiles, and `dkb eval --diff` compares two saved reports.

### Copies, and what folding changes

On that library, 43,318 assets were found to be copies of another (9,602
clusters) — mirrored folders and regenerated documentation. After
`dkb dedup mark`, search treats each cluster as one candidate, lists the other
copies on the hit, and embedding skips them by default. Without folding, three
of the 32 evaluation questions were lost to duplicate passages filling the top
of the page.

### The optional model layer

Nothing downloads a model at run time and nothing calls out unless you
configure it. Two places accept local models: a sentence-embedding/reranking
pair for search (ONNX folders you place on disk), and an OpenAI-compatible
endpoint for captions, field extraction and notes. Model output goes through a
review queue; extracted fields survive only when their quotes are found
verbatim in the source.

## Tour of the web page

`dkb serve` is a single read-only page over HTTP, bound to loopback by default.
It has two complete themes, 墨 (ink) and 纸 (paper), switched in the header and
remembered; the charts are redrawn live on a switch. Every tab starts with a
one-sentence introduction and a collapsible explanation of its terms, and the
header carries a glossary.

| Light theme | Curves and Smith chart |
|---|---|
| ![Search, paper theme](docs/images/ui-search-light.png) | ![S-parameters](docs/images/ui-curves-dark.png) |

**Curves.** Pick S-parameter assets from the library and draw every recorded
parameter in dB against frequency, with the target band and a −10 dB guide,
beside the S11 trajectory on a Smith chart. Files with magnitude only say why
the Smith chart is empty.

**Pareto.** Choose a template family and two or three objectives; recorded
points on the front are bright, dominated points are dimmed, and clicking a
point opens the asset behind it.

![Pareto front](docs/images/ui-pareto-dark.png)

**Prior pack.** For a family, the recommended search box from the points that
were actually recorded — IQR by default, min–max as an option — with the
individual recorded points listed under it.

![Prior pack](docs/images/ui-prior-dark.png)

**Diagnose.** Describe a symptom; recorded rules, parameter sensitivity and the
prior range are chained into a suggestion sheet, with citations you can verify
in one click.

![Diagnose](docs/images/ui-diagnose-dark.png)

**Glossary.** Every term a newcomer meets — asset, root, L0–L4, derived,
fidelity tier, coverage, copy folding, citation check — defined in one dialog.

![Glossary](docs/images/ui-glossary-dark.png)

## Using it next to rfauto

[rfauto](https://github.com/geer1895/rfauto) is a separate, independently
developed tuning tool. design-kb ships three connectors that read what rfauto
writes — run folders, its structured knowledge files and evaluation points — so
one library can hold a project's tuning history next to its datasheets and
measurements. The two projects are independent: design-kb neither imports
rfauto nor bundles it, and every rfauto-related feature is off until such
folders are added as roots.

What that enables, once a runs folder is registered:

```bash
dkb prior wilkinson_power_divider --f0 2.4      # where it has actually worked
dkb diagnose "S11 谐振频率偏高" --template wilkinson_power_divider
dkb find-design --band 2.3 2.5 --s11-max -15
dkb pareto wilkinson_power_divider --objective il_db:min --objective s11_db:min
```

A worked example and the format contract are in [`docs/rfauto.md`](docs/rfauto.md).
The warm-start benchmark protocol lives in [`docs/benchmarks.md`](docs/benchmarks.md).

## Serving it to an agent (MCP)

```bash
dkb mcp                                   # stdio, for an IDE or agent
dkb mcp --transport http --port 8765      # streamable HTTP, loopback only
```

18 tools cover search, context packs, priors, diagnosis, spec finding,
comparison, Pareto, stats, coverage, graph walking, notes and citation
verification. Every tool has an output schema; the protocol and client snippets
are in [`docs/mcp.md`](docs/mcp.md).

## Using it from Codex, Claude Code, Cursor or Gemini CLI

Any harness that speaks MCP can attach design-kb; the agent then searches your
files, opens the hits, pulls recorded priors and diagnostics, and has its quotes
checked. Install the server extra, build a library once, and point the harness at
`dkb --home <library> mcp`.

**Codex CLI** — register once, or write `~/.codex/config.toml`:

```bash
codex mcp add design-kb -- dkb --home /path/to/library mcp
```

```toml
[mcp_servers.design-kb]
command = "dkb"
args = ["--home", "/path/to/library", "mcp"]
startup_timeout_sec = 20
tool_timeout_sec = 120
```

**Claude Code** — `claude mcp add --transport stdio design-kb -- dkb --home /path/to/library mcp`,
or commit a project `.mcp.json` with the same `command`/`args` under
`mcpServers`. **Cursor** reads `.cursor/mcp.json` with the same JSON shape;
**Gemini CLI** takes `gemini mcp add design-kb dkb -- --home /path/to/library mcp`
or an `mcpServers` block in its `settings.json`.

Then give the agent the rules so it cites instead of improvising. Paste this in
`AGENTS.md` (Codex), `CLAUDE.md` (Claude Code) or the editor's rules file:

```markdown
## Design knowledge base
- Use the `design-kb` MCP server before answering about parts, designs or history.
- Search with `dkb_search`, open hits with `dkb_get`; quote verbatim with the asset id.
- Never invent a value or a citation; say when the library has nothing.
- Before finalising, call `dkb_verify_citations` and fix any failed quote.
```

Prompts that work well (the full set, per-harness steps and troubleshooting are
in [`docs/agents.md`](docs/agents.md)):

> Use design-kb. Search "isolation resistor placement 0.5 mm", open the three best
> hits with dkb_get, and answer in two sentences quoting the supporting sentence
> with its asset id. Then verify the quotes with dkb_verify_citations.

> My 2.4 GHz Wilkinson divider has S11 resonance slightly high. Call dkb_diagnose
> with template wilkinson_power_divider, list every rule with its recorded hint
> and citation, and verify the citations before answering.

> Find recorded designs for 2.3–2.5 GHz with S11 ≤ −15 dB (dkb_find_design), show
> the top three with parameters and fidelity tier, compare them with dkb_compare,
> and give the recorded bounds from dkb_prior_pack — label anything derived.

The agent writes the prose; every number and quote must come back from a tool
call, and `dkb_verify_citations` is the gate before an answer goes out.

## Privacy and safety

- Sources are opened read-only; during a scan an audit hook makes this process
  unable to write into them.
- The library is one SQLite database plus its index, under a folder you choose
  (`~/.design-kb` by default, `--home` or `DKB_HOME` to move it).
- No telemetry, no uploads, no model downloads at run time.
- Exports are scrubbed of machine details and refused while the check still
  recognises anything; a root marked NDA never leaves.
- The web page and the HTTP transport bind to the loopback address and refuse external
  resources: no CDN, no web font, no remote image.

## Install

design-kb is installed **from a checkout**. It is not published to PyPI, and by
project decision it never will be: what you run is exactly what the repository
holds.

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd design-kb
pip install -e "."                     # core: catalog, full text, structured search
pip install -e ".[mcp]"                # + MCP server
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB and text recognition
pip install -e ".[all]"                # everything that installs cleanly
```

Python 3.11+. Every extra works offline. The dependency trees were audited for
0.1.0: no GPL or LGPL package (details in
[`docs/contributing.md`](docs/contributing.md#dependencies-and-licences)).

### Your own library

```bash
dkb init
dkb root add papers <folder>          # only ever read
dkb scan
dkb status
dkb search "input return loss" --kind table
dkb serve
```

## Repository layout

```
src/design_kb/        the package (store, pipeline, search, service, web, mcp, connectors/)
tests/                618 tests, no network
docs/                 architecture, CLI, configuration, connectors, search, MCP, limits, ...
benchmarks/           warm-start protocol and recorded results
examples/             sample configs, hooks, task sets
```

## Status, limits, roadmap

0.1.0, beta. The storage, ingestion, search, MCP and export cores are covered by
tests; format connectors keep being added. Known gaps are written down honestly
in [`docs/limits.md`](docs/limits.md): approximate vector indexes do not beat
the exact scan at our sizes, Docling is wired but not yet run here, some formats
have only synthetic samples, and the model layer has not been tested against a
real external LLM endpoint on this machine.

Roadmap (roughly in order): a design-task evaluation set over a real library,
latency measurements on a quiet machine, structural retrieval for small tables,
and a CST connector when a machine with CST is available.

## Contributing

Development setup, tests and the licence policy are in
[`docs/contributing.md`](docs/contributing.md). Connectors are the easiest way
in: one file, one `extract` method, one test.

## License

Apache-2.0 — see [LICENSE](LICENSE). Dependencies must carry a permissive
licence; no GPL or LGPL package is accepted. The 0.1.0 audit is summarised in
[`docs/contributing.md`](docs/contributing.md#dependencies-and-licences).

## Changelog

See [CHANGELOG.md](CHANGELOG.md).
