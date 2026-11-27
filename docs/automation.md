# Automation hooks and optional model endpoints

## Post-run incremental ingestion (`dkb watch --once`)

Simulation tools should keep producing runs without coupling to `design-kb` internals.
After a sweep or optimization finishes, trigger a single write-guarded incremental ingest:

```bash
dkb --home /path/to/library watch --once --root runs --embed --json
```

Ready-to-adapt hook scripts live under `examples/hooks/`:

- POSIX shell: [examples/hooks/rfauto_post_run.sh](../examples/hooks/rfauto_post_run.sh)
  ```bash
  DKB_HOME=/path/to/library DKB_ROOT=runs DKB_EMBED=1 ./examples/hooks/rfauto_post_run.sh
  ```
- PowerShell (Windows): [examples/hooks/rfauto_post_run.ps1](../examples/hooks/rfauto_post_run.ps1)
  ```powershell
  powershell -ExecutionPolicy Bypass -File examples/hooks/rfauto_post_run.ps1 -HomeDir /path/to/library -Root runs -Embed
  ```

`dkb watch --once` scans with write protection enabled so roots stay read-only to the process.

## Optional OpenAI-compatible chat & vision endpoints

By default `design-kb` works fully offline without calling any LLM. When you want to run
`dkb caption <image_asset_id>` or `dkb extract <asset_id> --field ...`:

1. Copy the `[models]` section from [examples/models_openai.toml](../examples/models_openai.toml) into `<library>/dkb.toml`.
2. Export your API key in the environment variable named by `chat_api_key_env` (for example `OPENAI_API_KEY`), or leave `chat_api_key_env = ""` for a keyless local server such as Ollama on `http://localhost:11434/v1`.
3. Verify configuration and reachability without leaking secrets:
   ```bash
   dkb --home /path/to/library models check --ping --json
   ```
4. Request model outputs (queued as pending reviews until approved):
   ```bash
   dkb --home /path/to/library caption <image_asset_id>
   dkb --home /path/to/library extract <section_asset_id> --field "substrate: substrate material"
   dkb --home /path/to/library review list --status pending
   ```
