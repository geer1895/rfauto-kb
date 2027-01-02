"""Universal fallback: every file gets at least a catalog entry.

This is what makes "no file is rejected" true. A format with no connector is
still findable by name, folder, extension and neighbours, and the coverage
report lists it as waiting for a connector.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import PurePosixPath

from ..contracts import AssetDraft, ExtractContext, FileRecord, Level
from ..formats import family_of


def catalog_fields(rec: FileRecord) -> dict:
    """Facts available for any file without reading its contents."""
    fields: dict = {
        "ext": rec.ext,
        "family": family_of(rec.ext),
        "size": rec.size,
        # Folder names often carry context ("2G4_wilkinson_v3"), so keep them filterable.
        "folder": PurePosixPath(rec.rel_path).parent.as_posix(),
        "file": rec.name,
    }
    if rec.container:
        fields["container"] = rec.container
    if rec.siblings:
        fields["siblings"] = list(rec.siblings)
    return fields


def catalog_draft(rec: FileRecord) -> AssetDraft:
    # Folder names carry context ("2G4_wilkinson_v3"), so the path is searchable too.
    # Neighbor filenames stay in fields["siblings"] metadata so they never inflate FTS coverage.
    text = rec.rel_path.rsplit("#", 1)[-1]
    return AssetDraft(
        kind="file",
        title=rec.name,
        locator="root",
        text=text,
        fields=catalog_fields(rec),
        tags=[family_of(rec.ext)],
        level=Level.CATALOG,
    )


class CatalogConnector:
    id = "catalog"
    version = "1"
    extensions: tuple[str, ...] = ()  # never resolved by extension; used as fallback

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        yield catalog_draft(ctx.file)

    def extract_for(self, rec: FileRecord) -> Iterable[AssetDraft]:
        yield catalog_draft(rec)
