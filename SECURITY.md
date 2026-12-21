# Security Policy

`rfauto-kb` (`design-kb`) is designed for **local-first** use with sensitive RF, EDA, and
hardware engineering files.

## Reporting a Vulnerability

Please report security issues privately through GitHub Security Advisories on the
repository rather than opening a public issue containing exploit details or private data.

Include:
- affected version (`dkb --version`) and Python / OS version
- minimal synthetic reproduction steps (never attach proprietary design files)
- impact assessment (e.g., write-guard bypass, path traversal, redaction leak, web CSP issue)

## Security Boundaries & Guarantees

- **Read-only source scanning**: `dkb scan` and `dkb read` install an audit-hook write guard
  (`design_kb.guard`) and subprocess guard (`design_kb.process_guard`) protecting source roots.
- **NDA & secret redaction**: `design_kb.export` and `design_kb.dataset_export` enforce
  `roots.nda` exclusions and run single-source redaction/scanning (`design_kb.security`).
- **Loopback-only defaults**: `dkb serve` and `dkb mcp --transport http` bind to loopback (`localhost`)
  by default with strict CSP (`default-src 'self'`), `X-Content-Type-Options: nosniff`, and
  `Cache-Control: no-store`.
- **Safe on-demand AEDT reads**: `dkb read` runs zero-AEDT static L1 parsing for `.aedt` files
  by default. Launching PyAEDT L2 requires both `[ingest] ansys_read = true` and either
  `[ingest] ansys_agent_read = true` or explicit `--allow-aedt` / `allow_aedt=true`.
- **No runtime downloads**: Embeddings, rerankers, and OCR models load strictly from local paths.
