"""Archives are not assets, they are containers: unpack into scratch and recurse.

Most members of a typical archive would get nothing but a catalog entry. Those
are hashed straight from the compressed stream and never touch the disk, which
matters for a source drop or a vendor bundle with ten thousand files. Only
members a connector would actually read are written to the scratch folder.
"""

from __future__ import annotations

import hashlib
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from ..contracts import ArchiveMember, ExtractContext

_BLOCK = 1 << 20
# A member that cannot be examined is skipped, not fatal: the reasons a stream
# can go wrong mid-read are the ones below.
_STREAM_TROUBLE = (OSError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError)


class ZipExpander:
    """Extracts ZIP containers (also ``.aedtz``, wheels, jars) into the work dir.

    Members are taken one at a time and never overwrite each other. A member
    whose path escapes the work directory is skipped, not sanitised. Nor is
    the archive's word about a member's size taken on faith: a stream that
    runs past the size the directory claims is cut off there, so a small
    archive cannot grow into gigabytes of scratch or of hashing.
    """

    id = "zip"
    version = "4"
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
                name = info.filename
                # Zip names are read as POSIX paths on every platform: a backslash is
                # a separator here even though Linux would treat it as a filename
                # character, and a drive letter is never a local folder (P-097).
                normalized = name.replace("\\", "/")
                if not normalized.strip("/"):  # a name that is nothing, or only separators
                    continue
                pure = PurePosixPath(normalized)
                if pure.is_absolute() or ".." in pure.parts or (
                    len(normalized) >= 2 and normalized[1] == ":"
                ):
                    ctx.logger.warning(
                        "skipping member %r of %s: its path escapes the scratch folder",
                        name, ctx.file.rel_path,
                    )
                    continue
                if count >= max_members or total + info.file_size > max_total:
                    ctx.logger.warning(
                        "archive limit reached, stopping at %d members: %s",
                        count, ctx.file.rel_path,
                    )
                    break
                count += 1
                total += info.file_size
                wanted = (
                    pure.suffix.lstrip(".").lower() in interesting
                    or pure.name.lower() in triggers
                )
                if not wanted:
                    digest = ""
                    if hashed + info.file_size <= max_hashed:
                        hashed += info.file_size
                        digest = _hash_member(
                            archive, info, info.file_size, max_hashed - hashed + info.file_size
                        )
                    yield ArchiveMember(normalized, info.file_size, digest)
                    continue
                try:
                    target = (base / normalized).resolve()
                    if target == base or base not in target.parents:
                        raise ValueError("its path escapes the scratch folder")
                    if target.exists():
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _copy_member(
                        archive, info, target,
                        min(info.file_size, max_total - total + info.file_size),
                    )
                except _STREAM_TROUBLE as exc:
                    ctx.logger.warning(
                        "skipping member %r of %s: %s", name, ctx.file.rel_path, exc
                    )
                    continue
                yield target, normalized


def _hash_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, claimed: int, budget: int) -> str:
    """Hash a member, but no further than the size the archive claims and the budget.

    A hostile directory can claim a tiny size for a member that decompresses
    to gigabytes. The stream is read to the smaller of the two numbers, and
    one byte past it ends the hash with an empty digest: neither number is
    trusted over what actually came out of the stream.
    """
    digest = hashlib.sha256()
    limit = max(0, min(claimed, budget))
    read = 0
    try:
        with archive.open(info) as stream:
            while True:
                block = stream.read(min(_BLOCK, limit - read + 1))
                if not block:
                    return digest.hexdigest()
                digest.update(block)
                read += len(block)
                if read > limit:
                    return ""  # the stream ran past the claimed size: hash nothing
    except _STREAM_TROUBLE:
        return ""


def _copy_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, limit: int) -> int:
    """Copy a member to ``target``, believing the directory only to ``limit`` bytes.

    Returns the bytes written. A stream longer than that is a lie: the partial
    file is removed and ``ValueError`` sends the member the caller's way to be
    skipped.
    """
    written = 0
    with archive.open(info) as source, open(target, "wb") as sink:
        while True:
            block = source.read(min(_BLOCK, limit - written + 1))
            if not block:
                return written
            sink.write(block)
            written += len(block)
            if written > limit:
                break
    target.unlink(missing_ok=True)
    raise ValueError(f"the member is larger than the {info.file_size} bytes the archive claims")
