# Quickstart

## Install

Python 3.11 or newer. design-kb is installed from a checkout; it is not
published to PyPI, by project decision:

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # the core: typer and pyyaml, nothing else
pip install -e ".[mcp]"                # + the MCP server
pip install -e ".[docs]"               # + PDF, Word, PowerPoint, Excel, HTML, EPUB, pictures
pip install -e ".[docs,ocr,mcp]"       # + text recognition for scans and images
pip install -e ".[all]"                # everything that installs cleanly
```

The extras are described on
[Connectors](connectors.md) and
[The optional model layer](models.md). All of them work offline; nothing
downloads a model at run time.

Check the installation:

```bash
$ dkb doctor
{
  "design_kb": "0.16.0",
  "python": "3.12.16",
  "sqlite": "3.54.1",
  "fts5": true,
  "library": "<your library folder>",
  "config_exists": false,
  "connectors": [
    {"id": "rfauto_run", "version": "3", "extensions": []},
    ...40 more, ending with the catalog fallback (41 in all)...
  ]
}
```

`fts5: true` is the one that matters: full-text search needs SQLite's FTS5
module, which is in every normal CPython build.

## Try it in two commands

```bash
dkb demo
```

This writes 30 synthetic sample files into a new folder `dkb-demo` (notes, a
datasheet page, tables, a recipe, S-parameters, a netlist, an HDL module, CAD,
a board, pictures, a script — all labelled as demo material), registers that
folder as the root `demo` of a library of its own (`dkb-demo-library`), scans
it, and scores a retrieval evaluation set against the result:

```text
wrote 20 sample files into dkb-demo
library: dkb-demo-library
scan: 19 seen, 19 read, 0 empty, 0 unreadable, 0 failed, in 1.22 s
  1  passed  rank 1  isolation resistor placement
  2  passed  rank 1  width of the 70.7 ohm arm on FR-4
  3  passed  rank 1  isolated port terminated in 50 ohm
  4  passed  rank 1  two-port calibration reference plane
  5  passed  rank 1  absolute maximum input power WD-2242
  6  passed  rank 1  output isolation specification frequency range
  7  passed  rank 1  dimension drawing 10.0 mm by 5.0
  8  passed  rank 1  measured centre frequency RO4350B second prototype
  9  passed  rank 1  return loss limit table
 10  passed  rank 1  recipe wilkinson_power_divider arm_len_mm
 11  passed  rank 1  WD-2242 divider S-parameter file
 12  passed  rank 1  LOWPASS subcircuit
 13  passed  rank 1  counter module verilog
 14  passed  rank 1  demo bracket STEP units
 15  passed  rank 1  demo_bracket facets
 16  passed  rank 1  OUTLINE layer circle DXF
 17  passed  rank 1  R1 100 ohm VCC footprint
 18  passed  rank 1  drill tools 0.800
 19  passed  rank 1  Divider layout label PORT 1
 20  passed  rank 1  load_s2p function

recall@5 1.00 (20 of 20 scored, 0 skipped)  mrr 1.00  passed (mark 0.9)
```

Cases that need an extra that is missing are reported as `skipped`, never as
`passed`; the recall mark (0.9 by default) applies only to the scored ones.
Without the `docs` extra the three datasheet cases above come back as
`skipped (needs: bs4)` and the score is computed over the rest. The demo
never writes into your own library — delete the two folders and nothing is
left.

Then ask the library something:

```bash
$ dkb --home dkb-demo-library search "isolation resistor"
```

```text
13 hit(s); showing 13

1. [section] A Short Handbook of Power Dividers > The isolation resistor  (L3, deterministic, 2/2 words)
   demo:handbook/dividers.md  s2  id=d5a783f0f69b176f15aa0b1e
   The 100 ohm resistor between the output ports absorbs the odd mode. Place it within 0.5 mm of the output ports to keep the isolation above 20 dB.

2. [document] dividers  (L3, deterministic, 2/2 words)
   demo:handbook/dividers.md  root  id=b37f2f664932968672db529d
   A Short Handbook of Power Dividers The isolation resistor Choosing the arms Measurements

3. [document] review_notes  (L1, deterministic, 2/2 words)
   demo:datasheets/review_notes.txt  root  id=657b6b50fc88f7be1c2f84d4
   …requency was 2.42 GHz and the input return loss -19 dB. The isolation resistor was moved 0.3 mm closer to the ports on the second prototype.
   … (10 more hits, from the board's R1 component down to the datasheet's table)
```

Each hit names the root and file it came from, its locator inside the file,
and how many of the query's words it holds (`2/2 words`). The passage that
holds both words comes first even though a look-alike document repeats one of
them.

And gather the material for a design question:

```bash
$ dkb --home dkb-demo-library context "WD-2242 divider @2.4GHz"
```

The pack (JSON) records which facets of the question were recognised (here:
the frequency 2.4 GHz), then lists the items worth reading, each with the file
it came from. What the question named is not searched as words again, so the
family's own pages do not crowd out everything else.

## Your own library

The library lives in one folder: a SQLite database, the full-text index, the
configuration file `dkb.toml`, and any by-products. It defaults to
`~/.design-kb`; `--home` or the `DKB_HOME` environment variable moves it
anywhere.

```bash
dkb init                       # create the library and its config file
dkb root add papers <folder>   # register a folder to scan (it is only ever read)
dkb scan                       # index it; interrupt and re-run safely
dkb status                     # what the library holds
dkb coverage                   # how far each kind of file was understood
dkb search "input return loss" --kind table
```

Register several roots (by subject, by project, whatever suits you); a scan
without a root name goes through all of them. Folders whose content must
never be exported are registered with `--nda`. Exclusions, per-root:

```bash
dkb root add boards <folder> --exclude "*.log" --exclude "snapshots/*" --nda
```

## Read further

- What the scan guarantees and what the levels mean:
  [architecture](architecture.md)
- Every setting, with defaults: [configuration](configuration.md)
- Every command and option: [CLI reference](cli.md)
- Search behaviour, `--min-coverage`, `--where`, evaluation sets:
  [search and retrieval](search.md)
- Serve it to an agent or IDE: [MCP integration](mcp.md)
