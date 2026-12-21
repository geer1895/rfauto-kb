# Using design-kb from a coding agent

design-kb is an MCP server. Any harness that speaks MCP — OpenAI Codex CLI,
Claude Code, Cursor, Gemini CLI, or another client — can attach it and then
search your design files, open the hits, pull the priors and diagnostics your
library recorded, and have every quote checked. The agent writes the prose; the
knowledge base supplies the evidence and never invents a number.

This page covers installation for each harness, the rules to give the agent,
prompts that work, and what to do when a client does not see the server.

---

## 1. Prepare the library (once)

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e ".[mcp]"           # the CLI + the MCP server (source checkout only)
dkb init                          # ~/.design-kb, or pass --home
dkb root add designs <folder>     # a folder of your files; only ever read
dkb scan
dkb status                        # files, assets, roots
```

Optional, for semantic search: place a local ONNX embedding model on disk and
point `[models] vector_encoder` in `dkb.toml` at it, then `dkb embed`. Word
search works without any model.

Find the executable the harness will launch:

```bash
which dkb        # Linux / macOS
where dkb        # Windows (PowerShell: Get-Command dkb)
```

If `dkb` is not on the PATH the harness sees, use the absolute path to
`dkb.exe` (Windows) or the virtualenv's `bin/dkb`.

**The server command is always the same:**

```bash
dkb --home <path/to/library> mcp
```

It speaks MCP over stdio. The library path matters: without `--home` the server
opens `~/.design-kb`. An equivalent form, when only a Python interpreter is
known:

```bash
python -m design_kb --home <path/to/library> mcp
```

The 18 tools it exposes:

| Tool | What it does |
|---|---|
| `dkb_status` | files, assets, roots, model configuration |
| `dkb_search` | hybrid/word/vector search with coverage, filters and fold-copies |
| `dkb_get` | one asset in full: text, fields, files, locator |
| `dkb_context` | a context pack for a design question |
| `dkb_prior_pack` | recorded points of a template family, ranked, with bounds |
| `dkb_prior_spec` | the prior converted to a solver spec (derived, labelled) |
| `dkb_transfer_prior` | first-order transfer of a prior to another band/substrate |
| `dkb_diagnose` | rules + sensitivity + bounds for a symptom |
| `dkb_find_design` | designs matching target specs |
| `dkb_compare` | compare recorded designs or trials |
| `dkb_pareto_front` | Pareto front of recorded points |
| `dkb_verify_citations` | check quotes verbatim against an asset |
| `dkb_graph` / `dkb_graph_neighbors` | walk the relations from an asset |
| `dkb_stats` / `dkb_coverage` | group counts; what was understood |
| `dkb_record_note` | record a note with evidence (reviewed before searchable) |
| `dkb_scan` | incremental scan of registered roots |

`dkb_scan` and `dkb_record_note` change the library; everything else is
read-only. `dkb_verify_citations` is the one to call before an answer goes out.

---

## 2. Codex CLI

Register the server once:

```bash
codex mcp add design-kb -- dkb --home /path/to/library mcp
```

Or write it into `~/.codex/config.toml` (project-scoped `.codex/config.toml`
also works for trusted projects):

```toml
[mcp_servers.design-kb]
command = "dkb"
args = ["--home", "/path/to/library", "mcp"]
startup_timeout_sec = 20
tool_timeout_sec = 120
```

On Windows use the absolute path and double the backslashes in TOML:

```toml
[mcp_servers.design-kb]
command = 'dkb.exe'
args = ["--home", '<library>', "mcp"]
```

Verify with `codex mcp list`, or type `/mcp` inside the session.

## 3. Claude Code

```bash
claude mcp add --transport stdio design-kb -- dkb --home /path/to/library mcp
```

Project-scoped variant, committed with the repository as `.mcp.json`:

```json
{
  "mcpServers": {
    "design-kb": {
      "type": "stdio",
      "command": "dkb",
      "args": ["--home", "/path/to/library", "mcp"]
    }
  }
}
```

Verify with `claude mcp list` or `/mcp` in a session.

## 4. Cursor

Create `.cursor/mcp.json` in the project (or `~/.cursor/mcp.json` globally):

```json
{
  "mcpServers": {
    "design-kb": {
      "type": "stdio",
      "command": "dkb",
      "args": ["--home", "/path/to/library", "mcp"]
    }
  }
}
```

Restart Cursor; the server and its tools appear under Settings → MCP.

## 5. Gemini CLI

```bash
gemini mcp add design-kb dkb -- --home /path/to/library mcp
```

Or in `~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "design-kb": {
      "command": "dkb",
      "args": ["--home", "/path/to/library", "mcp"],
      "timeout": 120000
    }
  }
}
```

Verify inside a session with `/mcp`.

## 6. Any other MCP client

Use the stdio form with this JSON shape (field names vary slightly between
clients; `command` and `args` are the common ones):

```json
{
  "mcpServers": {
    "design-kb": {
      "command": "dkb",
      "args": ["--home", "/path/to/library", "mcp"]
    }
  }
}
```

A client that only speaks Streamable HTTP can run `dkb mcp --transport http
--port 8765` and connect to `http://localhost:8765/mcp`; the transport binds to
loopback unless you pass `--host`.

---

## 7. Give the agent the rules

MCP attaches the tools; a short project instruction makes the agent use them
consistently. Put this in `AGENTS.md` (Codex), `CLAUDE.md` (Claude Code) or the
project rules file of your editor:

```markdown
## Design knowledge base

- A design-kb MCP server named `design-kb` is attached. Use it before answering
  questions about parts, designs, rules, measurements or project history.
- Search with `dkb_search`, open candidates with `dkb_get`. Quote the source
  verbatim and cite its `asset_id`, file and locator.
- Never invent a parameter value, a file path or a citation. If the library has
  nothing, say so.
- Before finalising an answer that quotes the library, call
  `dkb_verify_citations`; if any quote fails, correct it or remove it.
- For parameter questions prefer `dkb_prior_pack` and `dkb_find_design`; for a
  symptom use `dkb_diagnose` and verify its citations.
```

---

## 8. Prompts that work

**Answer a question from the library, with checked citations**

> Use design-kb. Search for "isolation resistor placement 0.5 mm" and open the
> three best hits with dkb_get. Answer in two sentences, quoting the exact
> sentence that supports the answer and citing each asset id. Then run
> dkb_verify_citations on the quotes and report the result.

**Diagnose a tuning symptom**

> My 2.4 GHz Wilkinson divider has S11 resonance slightly high. Call
> dkb_diagnose with template wilkinson_power_divider and that symptom, then
> list each rule with its recorded hint and citation. Verify every citation
> with dkb_verify_citations before you answer.

**Design from history**

> Using design-kb, find recorded designs for 2.3–2.5 GHz with S11 ≤ −15 dB
> (dkb_find_design). Show the top three with their parameters and fidelity
> tier, and compare them with dkb_compare. Then give me the recorded parameter
> bounds from dkb_prior_pack and label anything derived.

**Audit a draft answer**

> Here is a draft paragraph about our divider. For every claim, find the
> supporting asset in design-kb and verify the quote with
> dkb_verify_citations. List unsupported sentences; do not rewrite them.

**Save a finding**

> Record a design note with dkb_record_note: the finding "the 100 ohm
> isolation resistor must sit within 0.5 mm of the output ports", citing
> asset <id> and quoting the source verbatim. Use only evidence from the
> library.

Prompt habits that matter: name the tool when you know it, ask for verbatim
quotes and ids, ask for verification as a separate step, and require the agent
to say when the library has nothing instead of filling the gap.

---

## 9. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Server listed but tools missing | Restart the harness after editing its MCP config; check the command runs by hand: `dkb --home <library> mcp` should print a banner and wait for JSON-RPC. |
| `command not found` | The harness does not inherit your shell PATH. Use the absolute path to `dkb.exe` / `bin/dkb`, or launch through the venv's Python: `python -m design_kb ...`. |
| Windows: config parsed but server exits | In JSON, backslashes must be doubled (`<drive>:\\kb`); in TOML, prefer literal strings (`'<drive>:\kb'`). |
| Search returns nothing | The root is not registered or not scanned (`dkb status`), the `--home` points at another library, or a `kind`/`root` filter is too narrow. |
| First call takes 20–60 s | A local encoder/reranker loads on first use. Raise `tool_timeout_sec` / `timeout`; later calls are fast. |
| Answers without citations | Add the rules block above; ask explicitly for `dkb_get` + verbatim quotes, and require `dkb_verify_citations` before the final answer. |
| A quote fails verification | Either the agent paraphrased (ask for verbatim) or the asset was re-scanned and changed; search again and re-open the hit. |
| Library is huge and slow | Use `--kind`/`--where` filters, `dkb_search` with a smaller `limit`, and keep the approximate vector index off at moderate sizes (the exact scan is faster there). |

Every tool returns JSON with its own schema; when in doubt, ask the agent to
show the raw tool result before summarising.
