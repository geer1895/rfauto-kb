"""The docs tell the truth about the code.

Two checks:

1. The connector table in docs/connectors.md is exactly what
   docs/connector_table.py prints from the registry today, so a connector
   change without a regenerated table fails here.
2. Everything the release touches (README, docs, CHANGELOG) is free of the
   machine details the repository's own scanner looks for: user folders,
   addresses, mail addresses, secrets. The same scan() the export relies on.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOCS = REPO / "docs"
BEGIN = "<!-- BEGIN GENERATED CONNECTOR TABLE (docs/connector_table.py) -->"
END = "<!-- END GENERATED CONNECTOR TABLE -->"


def _script_table() -> str:
    completed = subprocess.run(
        [sys.executable, str(DOCS / "connector_table.py")],
        capture_output=True, text=True, check=True, cwd=REPO,
    )
    return completed.stdout.rstrip()


def test_connector_table_matches_registry() -> None:
    markdown = (DOCS / "connectors.md").read_text(encoding="utf-8")
    between = markdown.split(BEGIN, 1)[1].split(END, 1)[0].strip()
    assert between, "the generated connector table block is empty"
    assert between == _script_table(), (
        "docs/connectors.md is stale: run `python -m docs.connector_table` and "
        "paste its output between the markers"
    )


def test_release_documents_have_no_machine_details() -> None:
    from design_kb.security import scan

    files = [path for path in
             [REPO / "README.md", REPO / "README.zh-CN.md", REPO / "CHANGELOG.md",
              *sorted(DOCS.glob("*.md"))]
             if path.is_file()]
    assert (REPO / "README.md").is_file()
    assert (REPO / "README.zh-CN.md").is_file()
    for path in files:
        findings = scan(path.read_text(encoding="utf-8"))
        assert not findings, f"{path.name} carries machine details: {findings[:5]}"
