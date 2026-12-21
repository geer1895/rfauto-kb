# Configuration

Where configuration lives: `dkb.toml` inside the library folder (created by
`dkb init`, written by every command that changes configuration, and safe to
edit by hand). The library folder is `~/.design-kb` by default, or `--home`
on any command, or the `DKB_HOME` environment variable. There is no global
configuration outside the library: two libraries, two configurations.

Generated file after `dkb init` (values are the defaults):

```toml
# design-kb library configuration. Written by `dkb`; edit freely.

[ingest]
batch_size = 50
max_file_mb = 512
table_max_mb = 64
table_max_rows = 2000000
archive_max_members = 5000
archive_max_total_mb = 4096
archive_max_hash_mb = 2048
archive_depth = 2
exclude_dirs = [".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".ruff_cache", ".pytest_cache"]
ocr = true
ocr_max_pages = 200
ocr_max_pixels = 20000000
doc_budget_s = 300
office_converter = ""
ansys_read = false
ansys_version = ""
ansys_timeout_s = 900
ansys_copy_mb = 500
pdf_backend = "default"
docling_artifacts_dir = ""

[connectors]
disabled = []
```

Roots are appended as `[[roots]]` blocks when you run `dkb root add`:

```toml
[[roots]]
name = "papers"
path = "<the folder to scan>"
nda = false
exclude = []
```

## `[ingest]` — every field

Ingestion stops at nothing; these settings bound the work and switch the slow
passes. A connector that follows a setting records it in its version stamp:
changing a setting re-reads the affected files on the next scan.

| Field | Default | Meaning |
|---|---|---|
| `batch_size` | 50 | Files committed per transaction; interrupting a scan loses at most this much work. |
| `max_file_mb` | 512 | Larger files are cataloged by name only (`too_large`), never hashed or read. |
| `table_max_mb` | 64 | Megabytes read of one CSV or TSV file; the rest is cut off and the asset says so. Followed by `table`. |
| `table_max_rows` | 2000000 | Rows read of one CSV or TSV file at most. Followed by `table`. |
| `archive_max_members` | 5000 | An archive with more members stops expanding there, with a warning. |
| `archive_max_total_mb` | 4096 | Unpacked size written to disk per archive, across all members. |
| `archive_max_hash_mb` | 2048 | Unpacked size hashed per archive; members beyond it are cataloged without a content hash. |
| `archive_depth` | 2 | Archives inside archives are expanded up to this depth. |
| `exclude_dirs` | see above | Folder names skipped everywhere; any folder whose name ends in `venv` and `site-packages` are always skipped as well. |
| `ocr` | true | Read text in pictures and scanned PDF pages. Does nothing until the `ocr` extra is installed; with it, this is the on/off switch. Followed by the `pdf` and `image` connectors. |
| `ocr_max_pages` | 200 | Recognised pages per PDF at most. |
| `ocr_max_pixels` | 20000000 | A larger picture is scaled down before recognition. |
| `doc_budget_s` | 300 | Seconds per document for the slow passes (tables, recognition); the pass keeps its intermediate results when the budget runs out. |
| `office_converter` | `""` | Program that converts DOC/PPT/XLS/RTF/OpenDocument (LibreOffice's `soffice`); found on the PATH when empty. Setting it makes old Office files re-read on the next scan. Followed by `office_legacy`. |
| `ansys_read` | false | Read Ansys projects through AEDT. Off: it starts Ansys Electronics Desktop, which needs a licence. Followed by `ansys`. |
| `ansys_version` | `""` | AEDT version to ask for, e.g. `"2025.1"`; the newest installed when empty. Followed by `ansys`. |
| `ansys_timeout_s` | 900 | Seconds before the AEDT probe gives up on one project. |
| `ansys_copy_mb` | 500 | A project whose results folder is larger is not copied for reading; it is registered with a note instead. |
| `pdf_backend` | `"default"` | `"docling"` reads PDFs through IBM Docling (reading order, borderless tables, formulas): needs the `docling` extra and a local folder of model artifacts in `docling_artifacts_dir`. Without either, the default reader is used and the document says so. Followed by `pdf`. |
| `docling_artifacts_dir` | `""` | Folder holding Docling's model artifacts, already on disk. Nothing is ever downloaded at run time. Followed by `pdf`. |
| `ansys_agent_read` | false | Allow non-interactive on-demand L2 PyAEDT launches via `dkb read` / `dkb_read_file`. Requires `ansys_read = true` as well; `--allow-aedt` / `allow_aedt=true` provides a one-shot override only when `ansys_read = true`. Excluded from connector version stamp. |
| `contract_check` | false | Optional `rfauto-contract` physics audit on Touchstone files during ingestion. Records `contract_audit.physics_verified`; invalid records remain indexed and are excluded by default from priors, finder, and dataset exports. Followed by `sparam_file`. |

## `[connectors]`

| Field | Default | Meaning |
|---|---|---|
| `disabled` | `[]` | Connector ids to leave out entirely, e.g. `["ansys"]`. |

## `[models]` — the optional model layer

Written only when at least one value is set; until then nothing in the
package talks to a model. OpenAI-compatible chat endpoints; see
[the model layer](models.md).

| Field | Default | Meaning |
|---|---|---|
| `chat_base_url` | `""` | e.g. `"http://localhost:11434/v1"` for a local server. Empty: no model is called, ever. |
| `chat_model` | `""` | The model name the endpoint knows. |
| `chat_api_key_env` | `""` | *Name* of the environment variable holding the key. The key itself is never stored in the library and never written to disk; it is read from the environment at the moment of a call. |
| `vision_base_url` | `""` | A separate endpoint for pictures; empty means pictures go to the chat endpoint. |
| `vision_model` | `""` | Model for pictures; empty means `chat_model`. |
| `vector_encoder` | `""` | `"hashing"` (the built-in), or the folder of a local ONNX model (see [vectors](models.md#vectors)). Used by `dkb embed`, `dkb similar`, and automatic hybrid search/context when vectors are present. |
| `reranker` | `""` | Optional folder of a local ONNX cross-encoder (reads optional `dkb_reranker.json`). When set, rescores top hybrid candidates in `dkb search`, `dkb context`, `dkb eval`, and MCP tools. |
| `vector_index` | `""` | Where vectors are looked up. Empty: the exact in-memory scan up to 200,000 vectors, an approximate index above (see [search](search.md)); `"flat"` always scans exactly; `"usearch"` or `"sqlite-vec"` name a backend from the `ann` extra and fail clearly when it is missing. |

## `[search]` — query-time retrieval options

Written only when changed from defaults.

| Field | Default | Meaning |
|---|---|---|
| `query_expansion` | `true` | Enable bilingual RF/EM domain synonym expansion in search, `dkb eval`, and MCP `dkb_search` (ignored when `--min-coverage > 0`). |
| `synonyms_file` | `""` | Optional YAML, JSON, or TOML file (relative to library home or absolute) with extra synonym groups. |

## `[dedup]` — copies of one text

Written only when changed from defaults. `dkb dedup report` finds, and `dkb dedup mark`
records, which assets are copies of which; search then folds the copies behind one hit and
`dkb embed` skips them.

| Field | Default | Meaning |
|---|---|---|
| `similarity` | 0.9 | The share of distinct words two texts of one kind must hold in common to count as copies. Higher: only closer texts fold. |
| `min_chars` | 200 | A shorter text is not compared for nearness — too little to tell a copy from a passage on the same subject — and only groups as an exact copy: same kind, title and words. |

## `[substrates]` — constants a person attested

Designs record their substrate by name (`ro4350b_h0.508`). The library never looks up what
a material is: to scale a recorded design onto another laminate (`dkb transfer-prior`), the
permittivity has to come from somewhere, and this table is that somewhere — one block per
material, matched by the full recorded name or by its name without the thickness suffix:

```toml
[substrates."ro4350b"]
er = 3.66
```

`h_mm` may be given the same way; otherwise the thickness is read off the name when it is
written there. Every number the tools use says where it came from.

## Environment

| Variable | Meaning |
|---|---|
| `DKB_HOME` | The library folder, when `--home` is not given. |
| *(your key variable)* | Whatever name you set in `chat_api_key_env`; read at call time, never stored. |
