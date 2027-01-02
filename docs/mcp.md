# MCP integration

The library can be served to MCP clients: IDEs, agents, a web front end. The
tools are thin — each opens the library and calls the same function the
command line calls, and hands back JSON. Names are prefixed `dkb_` so that
next to a design tool's other tools these stay tellable apart.

Harness-by-harness setup (Codex CLI, Claude Code, Cursor, Gemini CLI), the
rules to give an agent, worked prompts and troubleshooting are in
[the agent guide](agents.md).

## Starting it

```bash
dkb mcp --home <library folder>            # stdio: the client starts the process
dkb mcp --transport http --port 8765       # streamable HTTP, loopback only by default
```

`--print-config` prints a registration snippet instead of serving:

```json
{
  "mcpServers": {
    "design-kb": {"command": "dkb", "args": ["mcp"]}
  }
}
```

(add `"--home", "<library folder>"` to `args` for a specific library).

For HTTP the equivalent entry is `{"url": "http://localhost:8765/mcp"}`
(`--print-config --transport http` prints the same with the loopback address
written out numerically; `localhost` is that same interface). The server
binds to the loopback interface unless told otherwise; a non-loopback
`--host` prints a warning, because everything indexed becomes reachable on
the network.

## The tools (29 full / 7 compact)

Tools marked **`[compact]`** are exposed under the default `dkb mcp --profile compact` (`7` tools). All `29` tools are exposed under `dkb mcp --profile full` (exact `TOOL_META` parity).

| Tool | Arguments | Returns |
|---|---|---|
| `dkb_status` | — | Counts of files, assets by kind, by level, by status; registered roots (NDA roots excluded). |
| `dkb_coverage` | `root` | Connector parsing depth by file family; separates `missing_extra` from `no_connector_yet` (NDA roots excluded). |
| `dkb_search` **`[compact]`** | `query`, `kinds`, `where`, `root`, `limit` (default 10), `offset`, `min_coverage`, `mode`, `expand`, `graph_expand`, `max_tokens` | `total` and ranked hits with `asset_id`, file/root, snippet, `coverage`, main fields, and optional `linked` graph neighbors. |
| `dkb_get` **`[compact]`** | `asset_id`, `max_chars`, `offset` | One asset (or `note:...`) in full: fields, text (paginated when `max_chars` set), evidence, and relative file paths. |
| `dkb_stats` | `by`, `kinds`, `where`, `root` | Counts grouped by field value (`null` preserved for missing values; NDA roots excluded). |
| `dkb_prior_pack` | `template_family`, `band_ghz`, `f0_ghz`, `substrate`, `top_k`, `fidelity`, `allow_fake`, `max_tokens` | Ranked historical design points with provenance (params, cost, solver tier, band, commit); untrusted/incomplete records gated by `N-6`. |
| `dkb_prior_spec` | `template_family`, `target_bounds`, `band_ghz`, `f0_ghz`, `substrate`, `fidelity`, `allow_fake`, `include_outcomes`, `method`, `n_diverse_seeds` | Optimizer-ready PiBO/Optuna prior search space, vintage `drift_guard`, `diverse_seeds`, and citations (NDA-filtered). |
| `dkb_compare` | `asset_ids` (2–10 asset ids) | Common vs varying parameters, recorded metrics, empirical deltas (`derived=true`), sensitivities, and citations. |
| `dkb_find_design` **`[compact]`** | `f0_ghz`, `band_ghz`, `s11_max_db`, `s21_min_db`, `n_ports`, `substrate`, `template_family`, `fidelity`, `allow_fake`, `kinds`, `limit` | Matching historical designs ranked by solver fidelity, band closeness, and spec margin, with citations. |
| `dkb_context` **`[compact]`** | `query`, `budget_chars` (default 6000), `max_items` (default 14), `allow_fake`, `max_tokens` | Budgeted material for one question: runs, best points, passages, and facets used, each with origin. |
| `dkb_graph` | `asset_id`, `hops` (1 or 2) | Direct links recorded for one asset (points, curves, family, document). |
| `dkb_graph_neighbors` | `asset_ids`, `hops` (1 to 3), `limit` (default 200) | Evidence-graph traversal: `nodes` (`why` path), `edges`, and approved `notes` (NDA-filtered). |
| `dkb_scan` | `root`, `dry_run` (default true) | Brings the library up to date with non-NDA roots on disk (write-guarded when not dry-run). |
| `dkb_diagnose` | `query`, `template_family`, `symptom`, `f0_ghz`, `band_ghz`, `substrate`, `top_k`, `fidelity`, `allow_fake`, `bounds_method` | Troubleshooting `rules`, `sensitivities`, IQR `recommended_bounds`, `top_points`, `passages`, `citations`, and `notes`. |
| `dkb_verify_citations` **`[compact]`** | `citations` (`[{asset_id, quote, claim?, expected_path?}]`) | Per-citation verbatim verification against text/fields and linked provenance. |
| `dkb_pareto_front` | `template_family`, `objectives`, `allow_fake`, `limit` | Pareto front (`front`, `ranks`, `summary`) over a family's recorded points (`derived: true`, `N-6` gated). |
| `dkb_transfer_prior` | `template_family`, `band_ghz`, `substrate`, `allow_fake` | First-order guided-wavelength scaling of a family's recorded lengths (`derived: true`, NDA-filtered, with warnings). |
| `dkb_record_note` | `claim`, `evidence`, `scope_template`, `scope_band`, `model` | Records an evidence-checked design note with status `pending_review` (writes only to the library). |
| `dkb_read_file` **`[compact]`** | `root`, `rel_path`, `force`, `allow_aedt` | Reads and ingests one file on demand inside a registered non-NDA root (static L1 by default; PyAEDT L2 opt-in). |
| `dkb_wave_search` **`[compact]`** | `f_min_ghz`, `f_max_ghz`, `s11_max_db`, `s21_min_db`, `s21_max_db`, `query_freqs_hz`, `s11_db`, `s21_db`, `phase_aware`, `channels`, `exact_rerank`, `normalized`, `scale_invariant`, `reactance_sign`, `gamma_target`, `gamma_radius`, `f0_ghz`, `bw_ghz`, `f_res_min_ghz`, `f_res_max_ghz`, `fbw_min_pct`, `q_min`, `q_max`, `amp_imbalance_max_db`, `phase_imbalance_max_deg`, `phase_diff_target_deg`, `isolation_max_db`, `iso_max_db`, `rli_max_db`, `rlo_max_db`, `excess_il_max_db`, `tx_phase_delta_max_deg`, `gd_ripple_max_ns`, `kind`, `n_ports`, `min_coverage`, `allow_out_of_band`, `limit` | Searches indexed S-parameter waveform signatures by mask, curve, normalized shape, Smith region, or derived features. |
| `dkb_waveform_features` | `asset_id` | Derived RF waveform features stored for an S-parameter `asset_id`. |
| `dkb_compare_curves` | `asset_id_a`, `asset_id_b`, `path_a`, `path_b`, `band_ghz`, `port_map`, `suggest_rules` | Compares two S-parameter curves on their overlapping frequency grid (with divider/coupler role detection). |
| `dkb_antenna_patterns` | `asset_id`, `limit` | Lists indexed `antenna_pattern` summaries or fetches one pattern with full cuts (NDA-filtered). |
| `dkb_convergence` | `solver`, `limit`, `max_tokens` | Summarizes recorded HFSS adaptive-pass and openEMS energy-decay convergence telemetry. |
| `dkb_hygiene_audit` | `check_physics`, `quarantine`, `contract_exe`, `limit`, `max_tokens` | Audits missing/corrupt files, convergence failures, coverage gaps, deterministic pagination, and optional physics checks (NDA-filtered). |
| `dkb_solver_hints` | `template`, `limit`, `max_tokens` | Exports neutral `solver_hints.json` (v1.0) strictly from recorded non-NDA assets. |
| `dkb_export_targets` | `template`, `limit`, `max_tokens` | Exports neutral `spec_targets.json` (v1.0) strictly from recorded non-NDA assets. |
| `dkb_inspect_rfpack` | `zip_path`, `max_tokens` | Validates and inspects a portable `.rfpack.zip` (v1.0) bundle without extracting it. |
| `dkb_analyze` | `analyzer_id`, `params`, `max_tokens` | Lists or runs a read-only `design_kb.analyzers` plugin (`out_path` writes disallowed, NDA-isolated). |

## Resources and prompts

Two resources expose the same reports as documents: `dkb://status` and
`dkb://coverage`. Four more are templates an agent reads lazily, so a big
library is fetched piece by piece instead of arriving as one huge tool
result:

| Resource | Content |
|---|---|
| `dkb://asset/{asset_id}` | One asset in full: text, fields, tags, evidence, files. |
| `dkb://template/{name}/summary` | The family's capability card: its template record, the sensitivity rankings recorded for it, recorded bounds and a prior summary, the rules that apply to it, and the design notes that take part for it. |
| `dkb://prior/{template}` | The prior pack of a family, as `dkb_prior_pack` returns it. |
| `dkb://rules/{topic}` | The rules on a topic (symptom words, category or family), each naming its asset id and source file. |

Three prompts state the workflows that recur in RF assistance, so every
client walks them the same way:

| Prompt | Arguments | Workflow |
|---|---|---|
| `rf-design-kickoff` | `template`, `band`, `substrate` | Starting a design: what to ask the library first, which tools in which order, what must be cited, how to record what was learned. |
| `rf-debug-s-param` | `symptom`, `template` | Diagnosing an S-parameter symptom with rules, sensitivity and bounds, verifying every quote before concluding. |
| `rf-post-run-review` | `asset_id` | What to record after a simulation, including how a design note must cite its evidence. |

Every tool carries annotations (`readOnlyHint`, `destructiveHint`,
`idempotentHint`): all read, `dkb_scan` writes into the library only and is
safe to repeat, `dkb_record_note` writes and is not idempotent. The four
tools an agent calls most (`dkb_search`, `dkb_get`, `dkb_context`,
`dkb_prior_pack`) also publish a JSON Schema for their result, so a client
can validate `structuredContent` on its side.

A malformed `where` condition is returned as an `error` in the answer, not as
a crashed tool. Every result names the file it came from; an agent should
quote that path when it cites.

## stdio

The usual wiring: the client starts `dkb mcp` as a subprocess and speaks
JSON-RPC over stdin/stdout. Nothing extra to configure beyond the snippet
above.

## Streamable HTTP, without a client library

A web front end can talk to the HTTP transport directly. The sequence, as an
end-to-end test drives it:

1. `POST http://localhost:8765/mcp` with an `initialize` request. The
   response carries a session id in the **`Mcp-Session-Id`** header; send
   that header on every request from now on.
2. `POST` a `notifications/initialized` notification.
3. `POST` `tools/list`, then `tools/call` requests, e.g.:

```json
{"jsonrpc": "2.0", "id": 3, "method": "tools/call",
 "params": {"name": "dkb_search", "arguments": {"query": "isolation resistor", "limit": 3}}}
```

Structured results are always JSON objects, never bare lists.

## What it deliberately does not do

No write access to anything but the library folder; no shell; no tool that
reads arbitrary paths. The scan and single-file read tools run guarded (the
process cannot write into the roots it reads) whenever not in dry-run mode. A
note a model records waits for a person's approval before it takes part in
anything.

## Profiles and timeouts (0.2.0)

- `dkb mcp --profile compact` exposes a lean **7-tool** surface tailored for
  local 7B–32B models: `dkb_search`, `dkb_get` (with optional `max_chars` /
  `offset` pagination), `dkb_context`, `dkb_find_design`, `dkb_wave_search`,
  `dkb_read_file`, and `dkb_verify_citations`.
- `dkb mcp --profile full` exposes all **29** tools (exact `TOOL_META` parity) including
  prior packs, diagnosis, spec finding, comparison, Pareto, transfer, graph
  walking, `dkb_scan`, `dkb_record_note`, and `dkb_analyze` (read-only dispatcher
  for `design_kb.analyzers` plugins, with `out_path` writes disallowed and file
  inputs constrained to registered non-NDA roots).
- `dkb_search` attaches lightweight `resource_links` pointing to
  `dkb://asset/{asset_id}`.
- When using `dkb_read_file` with PyAEDT L2 enabled, set your MCP client's
  `tool_timeout_sec` to at least **300** (solver startup can take minutes).
