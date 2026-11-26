# Contributing and licence

## Development setup

Python 3.11+. From a checkout:

```bash
pip install -e ".[dev]"     # tests, lint, MCP SDK, and the docs/ocr/data extras
ruff check .                # lint (line length 100; E501 is not enforced)
pytest                      # the whole suite; tests are quick and self-contained
```

Tests create their own scratch libraries and synthetic files; nothing in a
checkout or your home folder is touched. Two useful subsets:

```bash
pytest tests/test_search.py tests/test_pipeline.py   # the cores
pytest tests/test_docs.py                            # docs match the registry; no machine details
```

## What a contribution should look like

- **A connector** is the most common and most welcome change. Read
  [writing a connector](writing-a-connector.md) first: the contract is small
  and the version stamp does the upgrade work for you. Add tests with a
  synthetic sample file written by the test itself (see any
  `tests/test_*.py` for the pattern) — real project files do not belong in
  the repository.
- **A search or pipeline change** needs a test that pins the behaviour you
  are changing; the existing suites cover the guarantees in
  [architecture](architecture.md), and a change that weakens one of them
  (read-only sources, resumable scans, one bad file never stops a scan) will
  be asked to justify itself.
- **A docs change**: `tests/test_docs.py` must keep passing — the connector
  table must be regenerated after registry changes, and no machine details
  may enter the tree.

## House rules that are not negotiable

- Source folders are only ever read; by-products live in the library.
- The library reports what files record. It produces no physics numbers of
  its own; derived values carry their method; a tool's conclusion is
  reported as that tool's conclusion.
- Nothing calls a model that the user did not configure, and nothing
  downloads a model at run time.
- No machine-specific details in the repository: paths, user names, hosts,
  intranet addresses, or real project data. Test samples are synthetic.

## Dependencies and licences

The rule: **every dependency, direct or transitive, must carry a permissive
licence, and no GPL or LGPL package is accepted.** design-kb is distributed
as a wheel that bundles none of its dependencies; they are fetched by the
installer, each under its own licence.

The audit for 0.1.0 read the metadata of every package in two clean
installations (the wheel alone, and the wheel with the `all` extra) and
traced each package back to the core or to the extra that pulls it in:

- **Core** (15 packages with `typer` and `pyyaml`): MIT and BSD, plus ISC
  (`shellingham`) and PSF-2.0 (`typing_extensions`), both permissive.
- **`mcp`, `docs`, `ocr`, `data` extras**: MIT, BSD or Apache-2.0 throughout.
- **`ansys` extra** (the largest tree, about twenty packages through PyAEDT):
  MIT, BSD or Apache-2.0, except `certifi`, which is MPL-2.0. MPL is weak
  file-level copyleft: obligations arise only for modified copies of its own
  files, so it is commonly treated as acceptable; it is listed here so that
  you can judge for yourself.

Packages whose declared licence is not one of the three main ones:

| Package | Declared | Where it comes from | Assessment |
|---|---|---|---|
| `certifi` | MPL-2.0 | `ansys` (through `requests`) | file-level copyleft, see above |
| `tqdm` | MPL-2.0 AND MIT | `ocr` (through `rapidocr-onnxruntime`) | dual licence; the package's own LICENSE file is MIT, a few command-line wrapper files are MPL-2.0 |
| `scipy` | BSD-3-Clause | `data` | the wheel bundles `libgcc` under GPL-3.0 with the GCC Runtime Library Exception, which permits use in and distribution with non-GPL programs; the bundled OpenBLAS and LAPACK are BSD |
| `pillow` | MIT-CMU | `docs`, `ocr` | MIT with a disclaimer clause |
| `cffi` | MIT-0 | `docs` | MIT with no attribution requirement |
| `pypdfium2` | BSD-3-Clause, Apache-2.0 | `docs`, `ocr` | dual licence; bundled third-party components are listed in the package |

No package in any tree declares GPL or LGPL on its own. When you add a
dependency, run the same check: install into a fresh virtual environment and
read `importlib.metadata` (`License`, `License-Expression`, classifiers)
rather than trusting a website.

## Licence

Apache-2.0. The `LICENSE` file is included in the wheel and the sdist.
