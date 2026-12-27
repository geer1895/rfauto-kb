"""Archives are not assets, they are containers: unpack into scratch and recurse.

Most members of a typical archive would get nothing but a catalog entry. Those
are hashed straight from the compressed stream and never touch the disk, which
matters for a source drop or a vendor bundle with ten thousand files. Only
members a connector would actually read are written to the scratch folder.
"""

from __future__ import annotations

import hashlib
import tarfile
import zipfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from ..contracts import ArchiveMember, ExtractContext

_BLOCK = 1 << 20
_STREAM_TROUBLE = (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError, RuntimeError, EOFError)


def _decode_zip_member_name(info: zipfile.ZipInfo) -> str:
    """Decode legacy Windows ZIP member names (GB18030/UTF-8) when flag bit 0x800 is unset."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    try:
        raw.decode("ascii")
        return name
    except UnicodeDecodeError:
        pass
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return name


def _is_safe_member_name(raw_name: str) -> str | None:
    """Normalize an archive member name to POSIX and reject escaping paths."""
    normalized = raw_name.replace("\\", "/")
    if not normalized.strip("/"):
        return None
    pure = PurePosixPath(normalized)
    if (
        pure.is_absolute()
        or ".." in pure.parts
        or (len(normalized) >= 2 and normalized[1] == ":")
    ):
        return None
    return normalized


class ZipExpander:
    """Extracts ZIP containers (wheels, jars, generic zips) into the work dir.

    Note: ``.aedtz`` is owned by :class:`AnsysConnector` so it can be parsed
    statically (L1) or opened as a project bundle via PyAEDT (L2).
    """

    id = "zip"
    version = "5"
    extensions = ("zip", "jar", "whl", "egg", "xpi", "vsix", "skprj", "zap")

    def accepts(self, path: Path) -> bool:
        """Let ``RfautoHelmConnector`` own portable ``.rfpack.zip`` bundles."""
        return not Path(path).name.lower().endswith(".rfpack.zip")

    def expand(self, ctx: ExtractContext) -> Iterable[tuple[Path, str] | ArchiveMember]:
        max_members = int(ctx.settings.get("archive_max_members", 5000))
        max_total = int(ctx.settings.get("archive_max_total_mb", 512)) << 20
        max_hashed = int(ctx.settings.get("archive_max_hash_mb", 2048)) << 20
        if "archive_max_ratio" in ctx.settings:
            max_ratio = float(ctx.settings["archive_max_ratio"])
        elif "archive_max_total_mb" in ctx.settings:
            max_ratio = 0.0  # honor explicit caller total-size cap
        else:
            max_ratio = 100.0
        interesting = set(ctx.settings.get("interesting", ()))
        triggers = set(ctx.settings.get("triggers", ()))
        base = ctx.work_dir.resolve()
        count = total = hashed = 0
        with zipfile.ZipFile(ctx.file.path) as archive:
            for info in archive.infolist():
                if info.is_dir() or info.flag_bits & 0x1:  # directories, encrypted
                    continue
                name = _decode_zip_member_name(info)
                normalized = _is_safe_member_name(name)
                if normalized is None:
                    if name.replace("\\", "/").strip("/"):
                        ctx.logger.warning(
                            "skipping member %r of %s: its path escapes the scratch folder",
                            name, ctx.file.rel_path,
                        )
                    continue
                if count >= max_members:
                    ctx.logger.warning(
                        "archive limit reached, stopping at %d members: %s",
                        count, ctx.file.rel_path,
                    )
                    break
                count += 1
                pure = PurePosixPath(normalized)
                wanted = (
                    pure.suffix.lstrip(".").lower() in interesting
                    or pure.name.lower() in triggers
                )
                if not wanted:
                    # Virtual member: never written to disk, so do not count against `total`.
                    digest = ""
                    if hashed + info.file_size <= max_hashed:
                        budget = max_hashed - hashed
                        hashed += info.file_size
                        digest = _hash_zip_member(archive, info, info.file_size, budget)
                    yield ArchiveMember(normalized, info.file_size, digest)
                    continue
                if (
                    max_ratio > 0.0
                    and info.file_size >= (1 << 20)
                    and info.file_size > max_ratio * max(info.compress_size, 1)
                ):
                    ctx.logger.warning(
                        "skipping member %r of %s: compression ratio %.0fx exceeds limit %.0fx",
                        name,
                        ctx.file.rel_path,
                        info.file_size / max(info.compress_size, 1),
                        max_ratio,
                    )
                    continue
                if total + info.file_size > max_total:
                    ctx.logger.warning(
                        "archive extract size limit reached, stopping at %d members: %s",
                        count - 1, ctx.file.rel_path,
                    )
                    break
                budget = max_total - total
                try:
                    target = (base / normalized).resolve()
                    if target == base or base not in target.parents:
                        raise ValueError("its path escapes the scratch folder")
                    if target.exists():
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    written = _copy_zip_member(archive, info, target, min(info.file_size, budget))
                except _STREAM_TROUBLE as exc:
                    ctx.logger.warning(
                        "skipping member %r of %s: %s", name, ctx.file.rel_path, exc
                    )
                    continue
                total += written
                yield target, normalized


class TarExpander:
    """Extracts TAR containers (``.tar``, ``.tgz``, ``.tar.gz``, ``.tar.bz2``, ``.tar.xz``).

    Rejects symlinks, hardlinks, device nodes and escaping paths. Only regular
    files matching ``interesting`` or ``triggers`` are written to scratch; other
    regular files are hashed in memory as virtual :class:`ArchiveMember` records.
    """

    id = "tar"
    version = "1"
    extensions = ("tar", "tgz", "gz", "bz2", "xz")

    def accepts(self, path: Path) -> bool:
        lower = Path(path).name.lower()
        return lower.endswith((".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz"))

    def expand(self, ctx: ExtractContext) -> Iterable[tuple[Path, str] | ArchiveMember]:
        max_members = int(ctx.settings.get("archive_max_members", 5000))
        max_total = int(ctx.settings.get("archive_max_total_mb", 512)) << 20
        max_hashed = int(ctx.settings.get("archive_max_hash_mb", 2048)) << 20
        if "archive_max_ratio" in ctx.settings:
            max_ratio = float(ctx.settings["archive_max_ratio"])
        elif "archive_max_total_mb" in ctx.settings:
            max_ratio = 0.0
        else:
            max_ratio = 100.0
        archive_size = max(int(ctx.file.size or 0), 1)
        interesting = set(ctx.settings.get("interesting", ()))
        triggers = set(ctx.settings.get("triggers", ()))
        base = ctx.work_dir.resolve()
        count = total = hashed = 0
        with tarfile.open(ctx.file.path, mode="r:*") as archive:
            for member in archive:
                if not member.isfile():
                    # Skip directories, symlinks, hardlinks, FIFOs and device nodes.
                    continue
                normalized = _is_safe_member_name(member.name)
                if normalized is None:
                    if member.name.replace("\\", "/").strip("/"):
                        ctx.logger.warning(
                            "skipping member %r of %s: its path escapes the scratch folder",
                            member.name, ctx.file.rel_path,
                        )
                    continue
                if count >= max_members:
                    ctx.logger.warning(
                        "archive limit reached, stopping at %d members: %s",
                        count, ctx.file.rel_path,
                    )
                    break
                count += 1
                pure = PurePosixPath(normalized)
                wanted = (
                    pure.suffix.lstrip(".").lower() in interesting
                    or pure.name.lower() in triggers
                )
                if not wanted:
                    digest = ""
                    if hashed + member.size <= max_hashed:
                        budget = max_hashed - hashed
                        hashed += member.size
                        digest = _hash_tar_member(archive, member, member.size, budget)
                    yield ArchiveMember(normalized, member.size, digest)
                    continue
                if (
                    max_ratio > 0.0
                    and (total + member.size) >= (1 << 20)
                    and (total + member.size) > max_ratio * archive_size
                ):
                    ctx.logger.warning(
                        "stopping tar extraction of %s: expansion ratio %.0fx exceeds limit %.0fx",
                        ctx.file.rel_path,
                        (total + member.size) / archive_size,
                        max_ratio,
                    )
                    break
                if total + member.size > max_total:
                    ctx.logger.warning(
                        "archive extract size limit reached, stopping at %d members: %s",
                        count - 1, ctx.file.rel_path,
                    )
                    break
                budget = max_total - total
                try:
                    target = (base / normalized).resolve()
                    if target == base or base not in target.parents:
                        raise ValueError("its path escapes the scratch folder")
                    if target.exists():
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    written = _copy_tar_member(archive, member, target, min(member.size, budget))
                except _STREAM_TROUBLE as exc:
                    ctx.logger.warning(
                        "skipping member %r of %s: %s", member.name, ctx.file.rel_path, exc
                    )
                    continue
                total += written
                yield target, normalized


def _hash_stream(stream, claimed: int, budget: int) -> str:
    digest = hashlib.sha256()
    limit = max(0, min(claimed, budget))
    read = 0
    while True:
        block = stream.read(min(_BLOCK, limit - read + 1))
        if not block:
            return digest.hexdigest()
        digest.update(block)
        read += len(block)
        if read > limit:
            return ""


def _copy_stream(source, target: Path, claimed: int, limit: int) -> int:
    written = 0
    with open(target, "wb") as sink:
        while True:
            block = source.read(min(_BLOCK, limit - written + 1))
            if not block:
                return written
            sink.write(block)
            written += len(block)
            if written > limit:
                break
    target.unlink(missing_ok=True)
    raise ValueError(f"the member is larger than the {claimed} bytes the archive claims")


def _hash_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, claimed: int, budget: int) -> str:
    try:
        with archive.open(info) as stream:
            return _hash_stream(stream, claimed, budget)
    except _STREAM_TROUBLE:
        return ""


def _copy_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, limit: int) -> int:
    with archive.open(info) as source:
        return _copy_stream(source, target, info.file_size, limit)


def _hash_tar_member(archive: tarfile.TarFile, member: tarfile.TarInfo, claimed: int, budget: int) -> str:
    try:
        stream = archive.extractfile(member)
        if stream is None:
            return ""
        with stream:
            return _hash_stream(stream, claimed, budget)
    except _STREAM_TROUBLE:
        return ""


def _copy_tar_member(archive: tarfile.TarFile, member: tarfile.TarInfo, target: Path, limit: int) -> int:
    source = archive.extractfile(member)
    if source is None:
        raise ValueError("tar member has no readable file stream")
    with source:
        return _copy_stream(source, target, member.size, limit)
