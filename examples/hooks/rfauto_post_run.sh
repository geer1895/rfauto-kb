#!/usr/bin/env bash
# Example post-run hook for rfauto workflows: incrementally ingest new/changed files into design-kb.
# Usage:
#   DKB_HOME=/path/to/library DKB_ROOT=rfauto-runs DKB_EMBED=1 ./rfauto_post_run.sh
set -euo pipefail

DKB_EXE="${DKB_EXE:-dkb}"
DKB_HOME="${DKB_HOME:?Set DKB_HOME to your design-kb library folder}"

ARGS=(--home "$DKB_HOME" watch --once --json)
if [[ -n "${DKB_ROOT:-}" ]]; then
  ARGS+=(--root "$DKB_ROOT")
fi
if [[ "${DKB_EMBED:-0}" == "1" ]]; then
  ARGS+=(--embed)
fi

exec "$DKB_EXE" "${ARGS[@]}"
