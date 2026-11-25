"""Archives are not assets, they are containers: unpack into scratch and recurse."""

from __future__ import annotations

import shutil
import zipfile
from collections.abc import Iterable
from pathlib import Path

from ..contracts import ExtractContext


class ZipExpander:
    """Extracts ZIP containers (also ``.aedtz``, wheels, jars) into the work dir.

    Members are unpacked one at a time and never overwrite each other. A member
    whose path escapes the work directory is skipped, not sanitised.
    """

    id = "zip"
    version = "1"
    extensions = ("zip", "aedtz", "jar", "whl", "egg", "xpi", "vsix", "skprj")

    def expand(self, ctx: ExtractContext) -> Iterable[tuple[Path, str]]:
        max_members = int(ctx.settings.get("archive_max_members", 5000))
        max_total = int(ctx.settings.get("archive_max_total_mb", 4096)) << 20
        base = ctx.work_dir.resolve()
        base.mkdir(parents=True, exist_ok=True)
        count = 0
        total = 0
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
                total += info.file_size
                target = (base / info.filename).resolve()
                if target == base or base not in target.parents:
                    ctx.logger.warning(
                        "skipping unsafe member %r in %s", info.filename, ctx.file.rel_path
                    )
                    continue
                if target.exists():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, open(target, "wb") as sink:
                    shutil.copyfileobj(source, sink)
                count += 1
                yield target, info.filename
