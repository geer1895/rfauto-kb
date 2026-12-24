"""A shareable export: what was selected, scrubbed, checked, and packed to carry.

    dkb export --out pack.zip --root samples
    dkb export --out pack.zip --query "wilkinson" --limit 500

The pack holds three things:

- ``assets.json``: the assets with their fields, text and evidence;
- ``assets.md``: the same, to read;
- ``library.sqlite3``: a small library with only these assets in it, so that
  someone else can ``dkb search`` it without having the original folders.

Three rules run through it. A root marked NDA never leaves. Everything that is
written is scrubbed (user folders, addresses, mail addresses, secrets, drive
paths) and then checked; while the check recognises anything left, the pack is
not written. The manifest says which patterns ran and what was dropped, so a
reader knows what the check was worth. The original files are not copied: a
pack carries what the library knows, not the folders.
"""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .contracts import AssetDraft, FileRecord
from .search import SearchQuery, run_search
from .security import clean_and_scan, patterns_run
from .store import Store

MAX_ASSETS = 200_000


class ExportRefused(RuntimeError):
    """The check found something in what was about to be written. The pack was not written."""


def select(store: Store, *, root: str | None = None, query: str | None = None, asset_ids: list[str] | None = None,
           limit: int = MAX_ASSETS) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The assets to export, whole, and what was passed over on the way."""
    skipped = {"nda_root": 0, "catalog_only": 0, "missing": 0}
    if asset_ids:
        chosen = [store.get_asset(asset_id) for asset_id in asset_ids]
    else:
        hits, _total = run_search(store, SearchQuery(text=query, roots=[root] if root else [], limit=limit,
                                                      min_coverage=1.0 if query else 0.0,
                                                      exclude_nda=False))  # Counted & dropped below via nda root set.
        chosen = [store.get_asset(hit["asset_id"]) for hit in hits]
    out = []
    nda = {row["name"] for row in store.list_roots() if row["nda"]}
    for asset in chosen:
        if asset is None:
            skipped["missing"] += 1
        elif any(item["root"] in nda for item in asset["files"]):
            skipped["nda_root"] += 1
        elif asset["kind"] == "file" and asset["level"] == 0:
            skipped["catalog_only"] += 1  # a name and a size: says nothing, and the name may say too much
        else:
            out.append(asset)
    return out, skipped


def export(store: Store, out: Path, *, root: str | None = None, query: str | None = None,
           asset_ids: list[str] | None = None, title: str = "design-kb export", limit: int = MAX_ASSETS,
           force: bool = False) -> dict[str, Any]:
    """Write the pack. Returns the manifest. Raises :class:`ExportRefused` when the check is not clean."""
    assets, skipped = select(store, root=root, query=query, asset_ids=asset_ids, limit=limit)
    for asset in assets:
        # The file list names folders; keep root names and paths inside them, never where the folders are.
        asset["files"] = [{"root": item["root"], "path": item["rel_path"]} for item in asset["files"]]
        asset.pop("text_sha256", None)
    payload, findings = clean_and_scan({"title": title, "assets": assets})
    clean_title = payload["title"]
    cleaned = payload["assets"]
    kinds: dict[str, int] = {}
    for asset in cleaned:
        kinds[asset["kind"]] = kinds.get(asset["kind"], 0) + 1
    manifest = {
        "title": clean_title, "made_by": f"design-kb {__version__}", "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "n_assets": len(cleaned), "kinds": dict(sorted(kinds.items())), "skipped": skipped,
        "selection": {"root": root, "query": query, "by_id": bool(asset_ids)},
        "check": {"patterns_run": patterns_run(), "findings": len(findings), "forced": bool(force) and bool(findings)},
    }
    if findings and not force:
        shown = [f"{item['where']} ({item['pattern']})" for item in findings[:10]]
        raise ExportRefused(f"{len(findings)} thing(s) the check recognises are still in the export: {shown}")
    manifest["check"]["findings_listed"] = findings[:50] if force else []
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_suffix(out.suffix + ".part")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as pack:
            pack.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            pack.writestr("assets.json", json.dumps(cleaned, ensure_ascii=False, indent=1))
            pack.writestr("assets.md", markdown(cleaned, manifest))
            pack.writestr("library.sqlite3", _portable(cleaned))
        temporary.replace(out)
    except BaseException:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
        raise
    return manifest


def _portable(assets: list[dict[str, Any]]) -> bytes:
    """A library that holds only these assets, keeping their scrubbed (root, rel_path) provenance."""
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as scratch:
        path = Path(scratch) / "library.sqlite3"
        store = Store.open(path)
        grouped: dict[tuple[str, str], list[AssetDraft]] = {}
        roots_seen: set[str] = set()
        for number, asset in enumerate(assets, start=1):
            draft = AssetDraft(
                kind=asset["kind"], title=asset["title"], locator=asset["locator"] or f"#{number}",
                text=asset.get("text", ""), fields=asset.get("fields") or {}, tags=list(asset.get("tags") or []),
                level=int(asset.get("level") or 0), method=asset.get("method") or "deterministic",
                evidence=dict(asset.get("evidence") or {}), asset_id=asset["asset_id"],
            )
            file_entries = asset.get("files") or [{"root": "export", "path": "pack.json"}]
            for item in file_entries:
                root_name = str(item.get("root") or "export")
                rel_path = str(item.get("path") or "pack.json")
                roots_seen.add(root_name)
                grouped.setdefault((root_name, rel_path), []).append(draft)
        for root_name in sorted(roots_seen):
            store.upsert_root(root_name, root_name, "", False, {"portable": True})
        for (root_name, rel_path), drafts in sorted(grouped.items()):
            name = rel_path.replace("\\", "/").rsplit("/", 1)[-1] or rel_path
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            file_id = store.upsert_file(FileRecord(
                path=Path(rel_path), rel_path=rel_path, name=name, ext=ext,
                size=0, mtime_ns=0, content_sha256="export", root_id=root_name,
                root_path=Path(""),
            ))
            store.replace_assets(
                file_id, drafts, content_sha256="export",
                connector_id="export", connector_version=__version__,
            )
        store.conn.execute("UPDATE roots SET path = ''")
        store.commit()
        store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        store.conn.execute("VACUUM")
        store.close()
        return path.read_bytes()


def markdown(assets: list[dict[str, Any]], manifest: dict[str, Any]) -> str:
    lines = [f"# {manifest['title']}", "", f"Made by {manifest['made_by']} on {manifest['at']}. "
             f"{manifest['n_assets']} assets. Checked for machine details: {manifest['check']['findings']} left.",
             ""]
    for asset in assets:
        lines.append(f"## [{asset['kind']}] {asset['title']}")
        where = "; ".join(f"{item['root']}:{item['path']}" for item in asset.get("files") or [])
        if where:
            lines.append(f"From: {where}" + (f", at {asset['locator']}" if asset.get("locator") else ""))
        if asset.get("fields"):
            lines.append("```json\n" + json.dumps(asset["fields"], ensure_ascii=False, indent=1)[:4000] + "\n```")
        if asset.get("text"):
            lines.append(asset["text"][:4000])
        lines.append("")
    return "\n".join(lines)
