# Contributing to `rfauto-kb` (`design-kb`)

Thank you for contributing to `rfauto-kb`!

## Local Setup (Source Checkout Only)

`design-kb` is installed from source (not published to PyPI):

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

## Core Guardrails

1. **Standalone & Zero Coupling**: Never add `import rfauto` or runtime dependencies on host tools. Integrate optionally via `rfauto.hooks` / `rfauto.candidate_gates` entry points or `MCP / JSON`.
2. **Local-First & Zero Network Defaults**: Never download models at runtime, never load external CDNs in the web UI, and keep source engineering directories read-only during ingestion.
3. **Honest Physics & Provenance**: Record only what files actually contain. Any derived metric, bound, scaling, or interpolation must carry `derived=True` and source `asset_id` citations. Never fabricate solver verdicts.
4. **Permissive Licenses Only**: Dependencies must use permissive licenses (MIT, BSD, Apache-2.0, BSL-1.0, etc.). No GPL/AGPL/LGPL code may be copied or required.
5. **Public Hygiene**: Never commit local absolute paths, usernames, hostnames, secrets, private IPs, or real proprietary engineering datasets. Use synthetic or sanitized fixtures only.
6. **Encoding Hygiene**: All text files must use UTF-8 without BOM, LF line endings, a single trailing LF, and zero trailing whitespace.

## Checks Before Submitting a PR

```bash
ruff check --no-cache src tests docs benchmarks examples
pytest -p no:cacheprovider
```

When adding or modifying connectors, regenerate the connector table:

```bash
python -m docs.connector_table
```

When updating `skills/rfauto-kb/`, keep `.agents/skills/rfauto-kb/` synchronized identically.
