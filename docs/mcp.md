# MCP integration

The library can be served to MCP clients: IDEs, agents, a web front end. The
tools are thin — each opens the library and calls the same function the
command line calls, and hands back JSON. Names are prefixed `dkb_` so that
next to a design tool's other tools these stay tellable apart.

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
| `dkb_search` | `query` (free text; omit to filter only), `kinds` (list), `where` (list of field conditions), `root` (list of root names), `limit` (default 10), `offset`, `min_coverage` | `total` and ranked hits, each with `asset_id`, the file and root it came from, a snippet, its `coverage`, and its main fields. |
| `dkb_get` | `asset_id` | One asset in full: every field, the complete text, every file that holds it (paths relative to their root; the root's absolute folder is in `dkb_status`). |
| `dkb_stats` | `by` (field to group by), plus the filters of `dkb_search` | Counts per field value; assets lacking the field are counted under null. |
| `dkb_prior_pack` | `template_family`, `band_ghz` (`[low, high]`), `f0_ghz`, `substrate`, `top_k` (default 5), `fidelity`, `allow_fake` | Historical design points, ranked, with provenance: params, cost, solver tier, band, tool commit. Nothing rescaled; stand-in points excluded unless asked. |
| `dkb_prior_spec` | `template_family`, `target_bounds`, `band_ghz`, `f0_ghz`, `substrate`, `fidelity`, `allow_fake`, `include_outcomes`, `method`, `n_diverse_seeds` | PiBO/Optuna prior distributions, vintage `drift_guard`, farthest-point `diverse_seeds`, and citations. |
| `dkb_compare` | `asset_ids` (2–10 asset ids) | Common vs varying parameters, recorded metrics, empirical deltas (`derived=true`), sensitivities, and citations. |
| `dkb_find_design` | `f0_ghz`, `band_ghz`, `s11_max_db`, `s21_min_db`, `n_ports`, `substrate`, `template_family`, `fidelity`, `allow_fake`, `kinds`, `limit` | Matching historical designs ranked by solver fidelity, band closeness, and spec margin, with citations. |
| `dkb_context` | `query`, `budget_chars` (default 6000), `max_items` (default 14), `allow_fake` | The material for one question: runs, best points, passages; each with its origin; the pack says which facets it used. |
| `dkb_graph` | `asset_id`, `hops` (1 or 2) | What the asset states links to: points, curves, family, document. |
| `dkb_scan` | `root` (name; omit for all), `dry_run` (default true — reports and writes nothing) | Scan report(s). |
| `dkb_diagnose` | `query`, `template_family`, `symptom`, `f0_ghz`, `band_ghz`, `substrate`, `top_k`, `fidelity`, `allow_fake`, `bounds_method` | Troubleshooting `rules`, `sensitivities`, IQR `recommended_bounds`, `top_points`, `passages`, `citations`, and `notes`. |
| `dkb_verify_citations` | `citations` (list of `{asset_id, quote, claim?, expected_path?}`) | Per-citation verbatim verification against text/fields and linked provenance. |

Two resources expose the same reports as documents: `dkb://status` and
`dkb://coverage`.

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
reads arbitrary paths. The scan tool runs guarded (the process cannot write
into the roots it scans) whenever it is not a dry run.
