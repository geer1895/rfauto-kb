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

## The tools

| Tool | Arguments | Returns |
|---|---|---|
| `dkb_status` | — | Files and assets by kind, level, status; which roots exist. |
| `dkb_coverage` | — | Per family: how far files were understood; extensions with no connector. |
| `dkb_search` | `query` (free text; omit to filter only), `kinds` (list), `where` (list of field conditions), `root` (list of root names), `limit` (default 10), `offset`, `min_coverage`, `mode`, `expand`, `graph_expand` | `total` and ranked hits, each with `asset_id`, the file and root it came from, a snippet, its `coverage`, and its main fields. With `graph_expand` the relations are walked from the best hits and what they lead to comes back as `linked`, besides the hits and never in their place, each with its path under `graph`. |
| `dkb_get` | `asset_id` | One asset in full: every field, the complete text, every file that holds it (paths relative to their root; the root's absolute folder is in `dkb_status`). A design note (`note:...`) comes back in the same shape with its claim, status and evidence. |
| `dkb_stats` | `by` (field to group by), plus the filters of `dkb_search` | Counts per field value; assets lacking the field are counted under null. |
| `dkb_prior_pack` | `template_family`, `band_ghz` (`[low, high]`), `f0_ghz`, `substrate`, `top_k` (default 5), `fidelity`, `allow_fake` | Historical design points, ranked, with provenance: params, cost, solver tier, band, tool commit. Nothing rescaled; stand-in points excluded unless asked. |
| `dkb_prior_spec` | `template_family`, `target_bounds`, `band_ghz`, `f0_ghz`, `substrate`, `fidelity`, `allow_fake`, `include_outcomes`, `method`, `n_diverse_seeds` | PiBO/Optuna prior distributions, vintage `drift_guard`, farthest-point `diverse_seeds`, and citations. |
| `dkb_compare` | `asset_ids` (2–10 asset ids) | Common vs varying parameters, recorded metrics, empirical deltas (`derived=true`), sensitivities, and citations. |
| `dkb_find_design` | `f0_ghz`, `band_ghz`, `s11_max_db`, `s21_min_db`, `n_ports`, `substrate`, `template_family`, `fidelity`, `allow_fake`, `kinds`, `limit` | Matching historical designs ranked by solver fidelity, band closeness, and spec margin, with citations. |
| `dkb_context` | `query`, `budget_chars` (default 6000), `max_items` (default 14), `allow_fake` | The material for one question: runs, best points, passages; each with its origin; the pack says which facets it used. |
| `dkb_graph` | `asset_id`, `hops` (1 or 2) | What the asset states links to, from its own record: points, curves, family, document. |
| `dkb_graph_neighbors` | `asset_ids` (list), `hops` (1 to 3), `limit` (default 200) | What the relations lead to: `nodes` (kind, title, hops, and `why`: the relation and the id it came from), `edges`, and `notes` (design notes reached, in full). |
| `dkb_scan` | `root` (name; omit for all), `dry_run` (default true — reports and writes nothing) | Scan report(s). |
| `dkb_diagnose` | `query`, `template_family`, `symptom`, `f0_ghz`, `band_ghz`, `substrate`, `top_k`, `fidelity`, `allow_fake`, `bounds_method` | Troubleshooting `rules`, `sensitivities`, IQR `recommended_bounds`, `top_points`, `passages`, `citations`, and `notes`. |
| `dkb_verify_citations` | `citations` (list of `{asset_id, quote, claim?, expected_path?}`) | Per-citation verbatim verification against text/fields and linked provenance. |
| `dkb_pareto_front` | `template_family`, `objectives` (at least two `{metric, direction}`), `allow_fake`, `limit` | The Pareto front of a family's recorded points (`front`, `ranks`, `summary`), every point with its `asset_id`; `derived: true`. |
| `dkb_transfer_prior` | `template_family`, `band_ghz`, `substrate` (name or `{er, h_mm}`), `target_trials` (optional), `top_k` | For a band or substrate with no exact match: `sources` (nearest recorded tasks with distances), optional `weights` (ranking consistency), `scaled_bounds` (first-order wavelength scaling); `derived: true`, with its warnings. |
| `dkb_record_note` | `claim`, `evidence` (list of `{asset_id, quote}`), `scope_template`, `scope_band`, `model` | Records what was learned and returns the note with status `pending_review`, or `{error, verification}` when a quote does not check out (then nothing is written). The only tool besides `dkb_scan` that writes. |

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
