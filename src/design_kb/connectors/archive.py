"""Archives are not assets, they are containers: unpack into scratch and recurse.

Most members of a typical archive would get nothing but a catalog entry. Those
are hashed straight from the compressed stream and never touch the disk, which
matters for a source drop or a vendor bundle with ten thousand files. Only
members a connector would actually read are written to the scratch folder.
"""

from __future__ import annotations

import hashlib
import shutil
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from ..contracts import ArchiveMember, ExtractContext


class ZipExpander:
    """Extracts ZIP containers (also ``.aedtz``, wheels, jars) into the work dir.

    Members are taken one at a time and never overwrite each other. A member
    whose path escapes the work directory is skipped, not sanitised.
    """

    id = "zip"
    version = "2"
    extensions = ("zip", "aedtz", "jar", "whl", "egg", "xpi", "vsix", "skprj")

    def expand(self, ctx: ExtractContext) -> Iterable[tuple[Path, str] | ArchiveMember]:
        max_members = int(ctx.settings.get("archive_max_members", 5000))
        max_total = int(ctx.settings.get("archive_max_total_mb", 4096)) << 20
        max_hashed = int(ctx.settings.get("archive_max_hash_mb", 2048)) << 20
        interesting = set(ctx.settings.get("interesting", ()))
        triggers = set(ctx.settings.get("triggers", ()))
        base = ctx.work_dir.resolve()
        count = total = hashed = 0
        with zipfile.ZipFile(ctx.file.path) as archive:
            for info in archive.infolist():
                if info.is_dir() or info.flag_bits & 0x1:  # directories, encrypted
                    continue
                if count >= max_members or total + info.file_size > max_total:
                    ctx.logger.warning(
                        "archive limit reached, stopping at %d members: %s",
                        count, ctx.file.rel_path,
                    )
                    break
                count += 1
                total += info.file_size
                name = info.filename
                pure = PurePosixPath(name.replace("\\", "/"))
                wanted = (
                    pure.suffix.lstrip(".").lower() in interesting
                    or pure.name.lower() in triggers
                )
                if not wanted:
                    digest = ""
                    if hashed + info.file_size <= max_hashed:
                        hashed += info.file_size
                        digest = _hash_member(archive, info)
                    yield ArchiveMember(name, info.file_size, digest)
                    continue
                target = (base / name).resolve()
                if target == base or base not in target.parents:
                    ctx.logger.warning(
                        "skipping unsafe member %r in %s", name, ctx.file.rel_path
                    )
                    continue
                if target.exists():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink)
                yield target, name


def _hash_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    digest = hashlib.sha256()
    with archive.open(info) as stream:
        while True:
            block = stream.read(1 << 20)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()
