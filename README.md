# design-kb

A local-first, plugin-based knowledge base for engineering design files.
Point it at folders of designs, simulations, datasheets, books, netlists,
measurements and CAD. It catalogs everything, structures what it can read, and
lets you search across all of it with citations back to the original file.

It is built to work on its own and to sit next to deterministic design tools
(such as [rfauto](https://github.com/geer1895/rfauto)) without either one
importing the other.

> Status: pre-alpha. The storage, ingestion and search core is in place;
> format connectors are being added one family at a time.

## What it does

- **No file is rejected.** Every file is cataloged by name, folder, type, size,
  hash and neighbours. Formats with a connector are read more deeply.
- **Five levels of understanding**, each building on the previous:

  | Level | Name | Meaning |
  |---|---|---|
  | L0 | catalog | registered only: findable, contents unread |
  | L1 | parsed | structure read deterministically |
  | L2 | tool | metadata read through a vendor tool, on a copy |
  | L3 | document | headings, paragraphs, tables, figures with page references |
  | L4 | semantic | model-assisted description, with evidence attached |

- **Search without models.** Full text (English, numbers, Chinese) and
  structured field filters work offline with no embedding model.
- **Citations.** Every result points back to a file, a location inside it, and
  the root it came from.
- **Source folders are read-only.** All scratch and by-products live inside the
  library folder.

## What it does not do

- It does not compute physics. It reports what your files record, and labels
  anything derived.
- It does not read proprietary formats without the vendor's software.
  Those files are still findable and linked to their neighbours.

## Quick start

```bash
pip install -e .            # from a checkout
dkb init                    # creates ~/.design-kb (or $DKB_HOME)
dkb root add papers path/to/folder
dkb scan papers
dkb coverage                # what was understood, and what is still waiting
dkb search "wilkinson 功分器" --kind section
```

## Adding a connector

A connector is a small class with an `id`, a `version`, the `extensions` it
claims and an `extract(ctx)` method that yields asset drafts. It never touches
the database and never writes beside the source file. Built-in connectors live
in `src/design_kb/connectors/`; third-party packages register through the
`design_kb.connectors` entry point group.

## License

Apache-2.0. Dependencies must carry a permissive license (MIT, BSD or Apache).
