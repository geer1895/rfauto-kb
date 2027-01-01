"""Near-duplicate records: which assets hold one and the same text, and which of them stands for the rest.

The library is filled from an engineering data lake in which a document often
exists several times: mirrored folders, generated snapshots, regenerated
documentation, copies inside archives. On one real library 10,912 of the
89,111 assets with at least 200 characters of text were an exact copy of
another asset. Copies crowd distinct sources out of a search result, and every
copy was being embedded again, for hours of CPU. What this module produces is
bookkeeping about text identity: each copy is marked with the asset that
stands behind it, in ``asset_duplicates`` (see store.py). Nothing is deleted,
no text is changed, and the mapping is derived data — rebuilt from the assets
at any time.

What it refuses to do:

- It does not judge which copy is "true". A copy is the same text; which of
  several equal texts stands for the rest is decided by where its file sits,
  never by what it says.
- It does not cluster across asset kinds: a section is compared with
  sections, a table with tables. Two assets of different kinds are never
  copies of one another here, whatever their text.
- It computes no physics and derives no measurements. The only numbers it
  produces are shares of words held in common and counts.

Method. Each text is described over its normalised word tokens — the same
normalisation the full-text index uses, so case, punctuation and whitespace
differences do not hide a copy — by three things:

- its exact key, a stable hash of the whole normalised text;
- a sketch, its 64 smallest token hashes: the sketches of two texts give the
  share of distinct words they hold in common (counted exactly where a text
  has fewer words than that, estimated within a few percent otherwise);
- its smallest token hash in each of 32 partitions of the hash space: a
  MinHash signature. The minima of two texts in one partition agree with
  probability equal to the share of words they hold in common, so texts that
  agree in a whole band of four partitions — what makes them candidates —
  are near copies almost surely, and anything else by rare coincidence.

What admits a near copy is the share of words, never a fingerprint. An
earlier build verified candidates by the Hamming similarity of a 64-bit
SimHash; on a real library that agreed to 0.9 between texts sharing 58% of
their words (5% for scripts) and lumped the capability cards of twenty
templates, written from one template with different numbers, into one group.

A text joins the cluster of the anchor — its first text — with which it
agrees in the most partitions, when it shares at least ``similarity`` of its
words with that anchor. Where no anchor does but a text that already joined a
cluster does, it joins through that text: a copy of a copy is still a copy of
what the cluster holds. Versions of one passage drift apart, and without this
step an earlier, looser anchor split two texts that were near copies of each
other (measured on a real library: four versions of one passage, any two 99%
alike, in two groups). So a cluster can hold two texts that are not near
copies of each other; every member is a near copy of some other member.

Texts shorter than ``min_chars`` (200 by default) are not sketched: too
little to tell a copy from a passage on the same subject. They are grouped
only as exact copies — same kind, same title, same words — which is what a
rule, a card's small table or a template's head line needs.

Which copy stands for the others is a location choice, decided per cluster,
in order:

1. Location class. Class 0, an established place: a shallow path (two
   components or fewer) that carries no temporary marker. Class 2, a
   generated or temporary look: any path component that starts with ``_``,
   ``tmp`` or ``temp``, or contains ``snap``, ``docs_site``, ``delta``,
   ``rerun``, ``repro``, ``backup``, ``cache`` or ``copy``, or is called
   ``logs`` or ``docs`` (or its kin), or ends in ``_logs``, ``.log``,
   ``.bak`` or ``_bak``. Class 1, everything else. On the measured lake
   these markers singled a copy out over the text it copies from 30:1 up to
   never being wrong (benchmarks/dedup has the numbers); notably a plain
   ``docs`` component there marks a generated snapshot rather than an
   established home — a run rebuilds its own ``docs_site`` — so ``docs``
   sits in the temporary set.
2. Fewer path components.
3. The lexicographically smallest ``rel_path``, then the root name.
4. The asset id.

An asset held by several files is judged by its best file. Because the choice
depends only on paths and ids, a worse copy arriving later never moves the
choice; a better-placed copy arriving later does, deterministically, on the
next run.

Every copy's stored ``similarity`` is its share of words with its cluster's
canonical asset (recomputed after canonical election); ``method`` is ``exact``
when the copy's normalised text is identical to the canonical asset's, ``near``
otherwise.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from .config import DedupSettings
from .store import Store
from .textutil import tokenize

# Config holds the defaults; the algorithm never invents its own numbers.
_DEFAULTS = DedupSettings()

_K = 64  # a text's sketch: its _K smallest token hashes
# The token-hash space is cut into this many partitions by the top bits of the hash, and a text
# keeps its smallest hash in each: a MinHash signature. The minima of two texts in one partition
# agree with probability equal to the share of words they hold in common. The signature is cut
# into bands, and texts whose minima agree in a whole band are candidates for each other — an
# event of that share to the power of the band width, near certainty for near copies and a rare
# coincidence for everything else.
_PARTITIONS = 32
_PARTITION_SHIFT = 59  # the top five bits of a 64-bit hash
_NO_HASH = 1 << 64  # no token in this partition: larger than any hash
_BAND = 4  # partitions per band
# How many candidates a text is compared with word by word before it is left alone.
_MAX_VERIFIED = 256

# Token hash cache: the cost of describing a text is per vocabulary, not per token
# occurrence. Cleared wholesale when it grows past the cap, which keeps memory bounded
# and keeps the hits: common words stay cached across texts.
_TOKEN_CACHE_MAX = 200_000
_token_hashes: dict[str, int] = {}

Progress = Callable[[str, int, int], None]


def _token_hash(token: str) -> int:
    """A stable 64-bit hash of one token (blake2b), cached."""
    got = _token_hashes.get(token)
    if got is None:
        got = int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "little")
        if len(_token_hashes) >= _TOKEN_CACHE_MAX:
            _token_hashes.clear()
        _token_hashes[token] = got
    return got


def _describe(text: str) -> tuple[str, tuple[int, ...], tuple[int, ...]]:
    """``(exact key, sketch, partition minima)`` of a text, tokenising it once."""
    tokens = tokenize(text)
    key = hashlib.sha256(" ".join(tokens).encode("utf-8")).hexdigest()
    hashes = [_token_hash(token) for token in set(tokens)]
    if not hashes:
        return key, (), (_NO_HASH,) * _PARTITIONS
    minima = [_NO_HASH] * _PARTITIONS
    for one in hashes:
        slot = one >> _PARTITION_SHIFT
        if one < minima[slot]:
            minima[slot] = one
    return key, tuple(heapq.nsmallest(_K, hashes)), tuple(minima)


def exact_key(text: str) -> str:
    """Stable hash of the whole normalised text: the key of an exact copy.

    Normalised the same way the sketch is, so two texts are exact copies when,
    and only when, they differ in nothing but case, punctuation and whitespace.
    """
    return _describe(text)[0]


def sketch(text: str) -> tuple[int, ...]:
    """The ``_K`` smallest token hashes of a text, ascending (a bottom-k sketch).

    A text with fewer distinct words than that has all of them here, so its
    share of words with another text is counted, not estimated.
    """
    return _describe(text)[1]


def shared_words(first: Sequence[int], second: Sequence[int]) -> float:
    """The share of distinct words two texts hold in common, from their sketches.

    The ``_K`` smallest hashes of the two sketches together are a sample of the words of
    the texts' union, in hash order; the share of them that both sketches hold estimates the
    share of words held in common. Where the union has fewer than ``_K`` words it is
    counted, not estimated. 1.0 for two texts with no words at all, 0.0 where only one of
    them has none.
    """
    if not first or not second:
        return 1.0 if not first and not second else 0.0
    left, right = set(first), set(second)
    together = heapq.nsmallest(_K, left | right)
    return sum(1 for one in together if one in left and one in right) / len(together)


# ------------------------------------------------------------------ location
CLASS_ESTABLISHED = 0  # an established place: shallow, nothing temporary in the path
CLASS_ORDINARY = 1
CLASS_GENERATED = 2  # a generated or temporary look: a snapshot, a rebuild, a capture
_CLASS_NAMES = {CLASS_ESTABLISHED: "established", CLASS_ORDINARY: "ordinary", CLASS_GENERATED: "generated"}

# Chosen on evidence from a real lake, not convention (module docstring has the
# numbers): these path component shapes marked a copy over the text it copies
# dozens to thousands of times, and the text it copied never or almost never.
_TEMPORARY_CONTAINS = ("snap", "docs_site", "docs_regen", "rerun", "repro", "backup", "cache", "copy")
_TEMPORARY_PREFIX = ("_", "tmp", "temp")
_TEMPORARY_SUFFIX = ("_logs", ".log", ".bak", "_bak")
_TEMPORARY_EXACT = frozenset(("logs",))
_SHALLOW_COMPONENTS = 2


def _components(rel_path: str) -> list[str]:
    return [c.lower() for c in rel_path.replace("\\", "/").split("/") if c]


def _temporary_marker(component: str) -> str | None:
    """The first reason a path component looks generated or temporary, if it does."""
    if component.startswith(_TEMPORARY_PREFIX) or component.endswith(_TEMPORARY_SUFFIX):
        return component
    if component in _TEMPORARY_EXACT:
        return component
    for needle in _TEMPORARY_CONTAINS:
        if needle in component:
            return needle
    return None


def location_class(rel_path: str) -> tuple[int, str | None]:
    """(class, marker) of one file path: established, ordinary, or generated-looking.

    ``marker`` names the component that made the path look generated, when one did.
    """
    comps = _components(rel_path)
    for component in comps:
        marker = _temporary_marker(component)
        if marker is not None:
            return CLASS_GENERATED, marker
    if len(comps) <= _SHALLOW_COMPONENTS:
        return CLASS_ESTABLISHED, None
    return CLASS_ORDINARY, None


def _file_key(root: str, rel_path: str) -> tuple[int, int, str, str, str]:
    """Election key of one file: class number first, then shallower, then earlier path, then root."""
    klass, marker = location_class(rel_path)
    return (klass, len(_components(rel_path)), rel_path, root, marker or "")


_NO_PLACE = (CLASS_ORDINARY, 1_000, "", "", "")


def _asset_key(asset_id: str, files: Sequence[dict]) -> tuple:
    """Election key of an asset: its best file, then its id. An asset with no
    file record is ordinary and loses to any placed asset."""
    best = min((_file_key(str(entry["root"]), str(entry["rel_path"])) for entry in files), default=_NO_PLACE)
    return best + (asset_id,)


def _decided_by(winner: tuple, loser: tuple) -> str:
    """Why the winner's key beat the loser's, for people."""
    for index, (w, other) in enumerate(zip(winner, loser, strict=True)):
        if w != other:
            if index == 0:
                return (
                    f"its path looks generated ('{loser[4]}')"
                    if loser[4]
                    else f"its path is {_CLASS_NAMES[other]}, the canonical's is {_CLASS_NAMES[w]}"
                )
            if index == 1:
                return f"sits in fewer path components ({w} vs {other})"
            if index == 2:
                return "path sorts first"
            if index == 3:
                return "same path under an earlier root name"
            return "asset id sorts first"
    return "asset id sorts first"


# The candidate index. Two texts that share 90% of their words agree in any one partition
# with probability 0.9, so in a whole band of four with probability 0.66, and in at least one
# of eight bands with probability 0.9998; texts that share 30% of their words, in 6% of cases.
# Meeting in a band decides only who is compared word by word, never who is a copy.
class _band_index:
    """Which texts agree with a text in a whole band of their partition minima.

    A text is added under each of its bands; a band holding an empty partition
    is no key, since nothing can be said of it. A query yields the texts met,
    band by band, each once.
    """

    __slots__ = ("_buckets",)

    def __init__(self) -> None:
        self._buckets: dict[tuple[int, ...], list[int]] = {}

    @staticmethod
    def bands(minima: Sequence[int]) -> list[tuple[int, ...]]:
        out: list[tuple[int, ...]] = []
        for start in range(0, _PARTITIONS, _BAND):
            band = tuple(minima[start : start + _BAND])
            if _NO_HASH not in band:
                out.append(band)
        return out

    def add(self, position: int, minima: Sequence[int]) -> None:
        buckets = self._buckets
        for band in self.bands(minima):
            buckets.setdefault(band, []).append(position)

    def query(self, minima: Sequence[int]) -> Iterator[int]:
        """Every text met, band by band, each once."""
        buckets = self._buckets
        seen: set[int] = set()
        for band in self.bands(minima):
            for position in buckets.get(band, ()):
                if position not in seen:
                    seen.add(position)
                    yield position


# -------------------------------------------------------------------- report
@dataclass
class DuplicateCluster:
    """One group of copies behind one asset: members in election order."""

    kind: str
    canonical_id: str
    canonical_reason: str
    members: list[dict[str, Any]] = field(default_factory=list)

    @property
    def copies(self) -> int:
        return sum(1 for m in self.members if m["asset_id"] != self.canonical_id)

    @property
    def by_method(self) -> dict[str, int]:
        counts: Counter = Counter()
        for m in self.members:
            if m["asset_id"] != self.canonical_id:
                counts[str(m["method"])] += 1
        return dict(counts)


@dataclass
class DedupReport:
    """What one pass over the library found. Carries no text."""

    similarity: float
    min_chars: int
    kinds: list[str]
    described: int
    skipped_short: int
    seconds: float
    short_groups: int = 0  # clusters of exact copies among the texts too short to sketch
    clusters: list[DuplicateCluster] = field(default_factory=list)
    exact_file_duplicates: dict[str, Any] | None = None

    @property
    def copies(self) -> int:
        return sum(cluster.copies for cluster in self.clusters)


@lru_cache(maxsize=4)
def _densify_table(n: int) -> tuple[tuple[int, ...], ...]:
    """Precompute deterministic ``(slot, attempt) -> donor`` probe indices for length ``n``."""
    max_attempts = n * 4 + 1
    return tuple(
        tuple(
            int.from_bytes(
                hashlib.blake2b(f"{slot}:{attempt}".encode("ascii"), digest_size=4).digest(),
                "little",
            )
            % n
            for attempt in range(max_attempts)
        )
        for slot in range(n)
    )


def _densify_minima(minima: Sequence[int]) -> tuple[int, ...]:
    """Optimal densification for One-Permutation Hashing (empty slots borrow deterministically).

    Leaves all-empty signatures untouched so empty texts produce no candidate buckets.
    """
    n = len(minima)
    if not any(v != _NO_HASH for v in minima):
        return tuple(minima)
    table = _densify_table(n)
    out = list(minima)
    for slot in range(n):
        if out[slot] != _NO_HASH:
            continue
        found = False
        for donor in table[slot]:
            if minima[donor] != _NO_HASH:
                out[slot] = minima[donor]
                found = True
                break
        if not found:
            # Guaranteed fallback scan
            for offset in range(1, n):
                cand = (slot + offset) % n
                if minima[cand] != _NO_HASH:
                    out[slot] = minima[cand]
                    break
    return tuple(out)


def exact_file_duplicate_stats(
    store: Store,
    *,
    exclude_nda: bool = True,
    top_n: int = 10,
) -> dict[str, Any]:
    """Compute exact binary duplicate stats from ``files.content_sha256`` (fail-closed NDA)."""
    return store.exact_file_duplicate_stats(exclude_nda=exclude_nda, top_n=top_n)


def find_duplicates(
    store: Store,
    *,
    similarity: float | None = None,
    min_chars: int | None = None,
    kinds: Sequence[str] | None = None,
    progress: Progress | None = None,
    include_nda: bool = False,
) -> DedupReport:
    """Find every copy among the library's long-enough texts, per asset kind.

    ``similarity`` is the share of distinct words two texts must hold in
    common to count as copies (default from config, 0.9); ``min_chars`` is
    the text length under which a text is not compared for nearness and
    only groups as an exact copy (default 200); ``kinds``
    limits the pass to those asset kinds. ``progress`` may be
    ``(event, done, total)`` with events ``"read"`` and ``"cluster"``.

    Reads the assets and their file paths; writes nothing. Only a copy gets a
    cluster: a text equal to no other stands for itself and is not reported.
    """
    agree = float(_DEFAULTS.similarity if similarity is None else similarity)
    if not 0.5 <= agree <= 1.0:
        raise ValueError(f"similarity must be within 0.5 and 1.0, got {similarity}")
    short = int(_DEFAULTS.min_chars if min_chars is None else min_chars)
    if short < 0:
        raise ValueError(f"min_chars must not be negative, got {min_chars}")
    kind_list = [str(k) for k in kinds] if kinds else None
    started = time.monotonic()
    where, params = "length(text) >= ?", [short]
    if kind_list:
        where += f" AND kind IN ({', '.join('?' * len(kind_list))})"
        params.extend(kind_list)
    skipped = store.conn.execute(
        f"SELECT COUNT(*) FROM assets WHERE length(text) < ?{_kind_sql(kind_list)}",
        [short, *kind_list] if kind_list else [short],
    ).fetchone()[0]
    total = store.conn.execute(f"SELECT COUNT(*) FROM assets WHERE {where}", params).fetchone()[0]

    # (asset_id, kind, exact key, sketch, partition minima)
    records: list[tuple[str, str, str, tuple[int, ...], tuple[int, ...]]] = []
    for asset_id, kind, text in store.conn.execute(
        f"SELECT asset_id, kind, text FROM assets WHERE {where}", params
    ):
        key, words, least = _describe(text)
        records.append((str(asset_id), str(kind), key, words, least))
        if progress and len(records) % 10_000 == 0:
            progress("read", len(records), total)
    if progress:
        progress("read", len(records), total)
    records.sort()

    clusters = _cluster(records, agree, progress)
    short_clusters = _short_exact(store, short, kind_list)
    clusters.extend(short_clusters)
    # Include byte-identical file copies (files.content_sha256) even when content-keyed
    # ingestion collapsed them to a single asset_id or gave them distinct filenames.
    existing_sets = {
        frozenset(str(m["asset_id"]) for m in c.members)
        for c in clusters
        if c.members
    }
    sha_clusters = _file_sha256_clusters(store, kind_list, existing_sets)
    clusters.extend(sha_clusters)
    desc_by_id = {asset_id: (key, words) for asset_id, _kind, key, words, _least in records}
    _elect(store, clusters, desc_by_id)
    exact_dups = store.exact_file_duplicate_stats(exclude_nda=not include_nda)
    return DedupReport(
        similarity=agree,
        min_chars=short,
        kinds=kind_list or [],
        described=len(records),
        skipped_short=int(skipped),
        seconds=round(time.monotonic() - started, 3),
        short_groups=len(short_clusters) + len(sha_clusters),
        clusters=sorted(clusters, key=lambda c: (-len(c.members), c.canonical_id)),
        exact_file_duplicates=exact_dups,
    )


def _file_sha256_clusters(
    store: Store,
    kind_list: list[str] | None,
    existing_asset_sets: set[frozenset[str]],
) -> list[DuplicateCluster]:
    """Group duplicate files sharing identical ``files.content_sha256``."""
    try:
        rows = store.conn.execute(
            f"SELECT f.content_sha256, f.file_id, f.rel_path, fa.asset_id, a.kind "
            f"FROM files f "
            f"JOIN file_assets fa ON fa.file_id = f.file_id "
            f"JOIN assets a ON a.asset_id = fa.asset_id "
            f"WHERE f.content_sha256 IS NOT NULL AND f.content_sha256 != ''{_kind_sql(kind_list)} "
            f"ORDER BY f.content_sha256, a.kind, f.rel_path, fa.asset_id",
            kind_list if kind_list else [],
        ).fetchall()
    except Exception:
        return []
    groups: dict[tuple[str, str], dict[str, tuple[str, str]]] = {}
    for row in rows:
        sha = str(row[0])
        fid = str(row[1])
        rel = str(row[2] or "")
        aid = str(row[3])
        kind = str(row[4])
        groups.setdefault((sha, kind), {})[fid] = (aid, rel)
    out: list[DuplicateCluster] = []
    for (_sha, kind), by_fid in sorted(groups.items()):
        if len(by_fid) < 2:
            continue
        asset_ids = sorted({aid for aid, _rel in by_fid.values()})
        if len(asset_ids) > 1 and frozenset(asset_ids) in existing_asset_sets:
            continue
        members = [
            {
                "asset_id": aid,
                "file_id": fid,
                "rel_path": rel,
                "similarity": 1.0,
                "method": "file_sha256",
            }
            for fid, (aid, rel) in sorted(by_fid.items(), key=lambda item: item[1][1])
        ]
        out.append(
            DuplicateCluster(
                kind=kind,
                canonical_id=members[0]["asset_id"],
                canonical_reason="file_content_sha256",
                members=members,
            )
        )
        if len(asset_ids) > 1:
            existing_asset_sets.add(frozenset(asset_ids))
    return out


def _short_exact(store: Store, short: int, kind_list: list[str] | None) -> list[DuplicateCluster]:
    """Exact copies among the texts too short to sketch.

    A short text cannot be judged for nearness, but an exact copy needs no comparison to be an exact
    copy: same kind, same title, same words — a rule, a card's small table, a template's head
    line — plus embedded Touchstone SHA-256 and normalized short ``s_param`` body matches.
    """
    groups: dict[tuple[str, ...], list[str]] = {}
    seen_sets: set[frozenset[str]] = set()
    for asset_id, kind, title, text, fields_json in store.conn.execute(
        f"SELECT asset_id, kind, title, text, fields_json FROM assets WHERE length(text) > 0 AND length(text) < ?"
        f"{_kind_sql(kind_list)}",
        [short, *kind_list] if kind_list else [short],
    ):
        aid_s = str(asset_id)
        kind_s = str(kind)
        norm_title = " ".join((title or "").split())
        norm_text = " ".join((text or "").split())
        exact_key = ("exact", kind_s, norm_title, norm_text)
        groups.setdefault(exact_key, []).append(aid_s)

        # Match short Touchstone/rfpack re-exports sharing the same embedded SHA-256.
        ts_sha = ""
        if fields_json and "sha256" in str(fields_json):
            try:
                fields_obj = json.loads(fields_json)
            except (TypeError, ValueError):
                fields_obj = {}
            if isinstance(fields_obj, dict):
                for sha_k in ("embedded_touchstone_sha256", "actual_touchstone_sha256", "touchstone_sha256"):
                    raw_sha = fields_obj.get(sha_k)
                    if isinstance(raw_sha, str) and len(raw_sha.strip()) >= 16:
                        ts_sha = raw_sha.strip().lower()
                        break
        if ts_sha:
            groups.setdefault(("ts_sha256", kind_s, ts_sha), []).append(aid_s)

    out: list[DuplicateCluster] = []
    for key, ids in sorted(groups.items()):
        uniq = sorted(set(ids))
        if len(uniq) < 2:
            continue
        fset = frozenset(uniq)
        if fset in seen_sets:
            continue
        seen_sets.add(fset)
        kind_s = key[1]
        method = "exact" if key[0] == "exact" else key[0]
        out.append(
            DuplicateCluster(
                kind=kind_s,
                canonical_id="",
                canonical_reason="",
                members=[{"asset_id": asset_id, "similarity": 1.0, "method": method} for asset_id in uniq],
            )
        )
    return out


def _kind_sql(kind_list: list[str] | None) -> str:
    return f" AND kind IN ({', '.join('?' * len(kind_list))})" if kind_list else ""


def _admit(
    met: Iterable[int],
    same_kind: list[tuple[str, str]],
    sketches: dict[tuple[str, str], tuple[int, ...]],
    unit: tuple[str, str],
    agree: float,
    cluster_of: dict[int, int] | None,
) -> int:
    """The first text met that shares enough words with ``unit``.

    With ``cluster_of`` only texts that already joined a cluster are looked at,
    since the anchors were tried before. ``-1`` when none is admitted.
    """
    mine = sketches[unit]
    looked = 0
    for other in met:
        if cluster_of is not None and other not in cluster_of:
            continue
        if shared_words(mine, sketches[same_kind[other]]) >= agree:
            return other
        looked += 1
        if looked >= _MAX_VERIFIED:
            break
    return -1


def _cluster(
    records: list[tuple[str, str, str, tuple[int, ...], tuple[int, ...]]],
    agree: float,
    progress: Progress | None,
) -> list[DuplicateCluster]:
    """Exact copies first, then near copies, each admitted to a cluster by the words it shares."""
    # Exact copies of one text become one unit before any near pass: one
    # description per distinct text, whatever folder it was found in.
    units: dict[tuple[str, str], list[str]] = {}  # (kind, exact key) -> asset ids
    sketches: dict[tuple[str, str], tuple[int, ...]] = {}
    minima: dict[tuple[str, str], tuple[int, ...]] = {}
    for asset_id, kind, key, words, least in records:
        described = (kind, key)
        units.setdefault(described, []).append(asset_id)
        sketches.setdefault(described, words)
        minima.setdefault(described, least)
    order = sorted(units, key=lambda k: (k[0], units[k][0]))

    clusters: list[DuplicateCluster] = []
    kinds_in_order = sorted({k[0] for k in order})
    for kind_index, kind in enumerate(kinds_in_order):
        same_kind = [k for k in order if k[0] == kind]
        cluster_of: dict[int, int] = {}  # unit position -> the anchor of its cluster
        anchors = _band_index()
        joined = _band_index()  # every unit, asked only where no anchor shares enough words
        for position, unit in enumerate(same_kind):
            least = _densify_minima(minima[unit])
            anchor = _admit(anchors.query(least), same_kind, sketches, unit, agree, None)
            if anchor < 0:
                # No anchor shares enough words. A text that already joined a cluster may: versions
                # of one passage drift apart, and a copy of a copy is still a copy of what the
                # cluster holds. It then belongs to that text's cluster, whose anchor stays.
                through = _admit(joined.query(least), same_kind, sketches, unit, agree, cluster_of)
                anchor = cluster_of[through] if through >= 0 else -1
            if anchor >= 0:
                cluster_of[position] = anchor
            else:
                anchors.add(position, least)
            joined.add(position, least)
        groups: dict[int, list[int]] = {}  # anchor position -> member positions
        for position, anchor in cluster_of.items():
            groups.setdefault(anchor, []).append(position)
        # every unit that did not join is an anchor, the first text of its own cluster;
        # a unit of exact copies is a cluster even when nothing joined it
        for anchor in (p for p in range(len(same_kind)) if p not in cluster_of):
            member_positions = [anchor, *groups.get(anchor, ())]
            if len(member_positions) < 2 and len(units[same_kind[anchor]]) < 2:
                continue
            anchor_unit = same_kind[anchor]
            members: list[dict[str, Any]] = []
            for position in member_positions:
                unit = same_kind[position]
                method = "exact" if unit == anchor_unit else "near"
                similarity = 1.0 if method == "exact" else shared_words(sketches[unit], sketches[anchor_unit])
                for asset_id in units[unit]:
                    members.append(
                        {"asset_id": asset_id, "similarity": round(similarity, 6), "method": method}
                    )
            clusters.append(
                DuplicateCluster(kind=kind, canonical_id="", canonical_reason="", members=members)
            )
        if progress:
            progress("cluster", kind_index + 1, len(kinds_in_order))
    return clusters


def _elect(
    store: Store,
    clusters: list[DuplicateCluster],
    desc_by_id: dict[str, tuple[str, tuple[int, ...]]] | None = None,
) -> None:
    """Choose the asset that stands for each cluster, by where its file sits.

    After choosing ``canonical_id``, each member's ``method`` and ``similarity``
    are recomputed directly against the canonical asset so no stale anchor score
    or false ``1.0 exact`` label survives election.
    """
    member_ids = [m["asset_id"] for cluster in clusters for m in cluster.members]
    files: dict[str, list[dict]] = {}
    for start in range(0, len(member_ids), 500):
        files.update(store.asset_files(member_ids[start : start + 500]))
    for cluster in clusters:
        keyed = [
            (_asset_key(member["asset_id"], files.get(member["asset_id"], ())), member)
            for member in cluster.members
        ]
        keyed.sort(key=lambda pair: pair[0])  # full key: class, depth, path, root, marker, asset id
        cluster.members = [member for _key, member in keyed]  # the canonical first
        best_key, best = keyed[0]
        cluster.canonical_id = best["asset_id"]
        cluster.canonical_reason = (
            f"{_CLASS_NAMES[best_key[0]]} place" + (f" ('{best_key[4]}' in path)" if best_key[4] else "")
            if best_key[2]
            else "no file record"
        )
        canon_desc = desc_by_id.get(cluster.canonical_id) if desc_by_id else None
        for key, member in keyed:
            member["root"] = key[3]
            member["rel_path"] = key[2]
            member["location_class"] = key[0]
            if member is best:
                member["canonical"] = True
                member["similarity"] = 1.0
                member["method"] = "exact"
                member["reason"] = cluster.canonical_reason
            else:
                member["canonical"] = False
                member["reason"] = _decided_by(best_key, key)
                if canon_desc is not None and desc_by_id is not None:
                    mem_desc = desc_by_id.get(member["asset_id"])
                    if mem_desc is not None:
                        if mem_desc[0] == canon_desc[0]:
                            member["method"] = "exact"
                            member["similarity"] = 1.0
                        else:
                            member["method"] = "near"
                            member["similarity"] = round(shared_words(mem_desc[1], canon_desc[1]), 6)


def mark_duplicates(store: Store, report: DedupReport) -> dict[str, int]:
    """Write the report's mapping into the library and commit it.

    The mapping is replaced for the kinds the pass covered — all of them unless
    it was limited: copies found before that this pass no longer finds are
    unmarked. Returns ``{"copies", "clusters"}`` as the table holds afterwards.
    """
    rows = []
    for cluster in report.clusters:
        for member in cluster.members:
            if member["asset_id"] != cluster.canonical_id:
                rows.append(
                    (member["asset_id"], cluster.canonical_id, float(member["similarity"]), str(member["method"]))
                )
    written = store.replace_duplicates(rows, only_kinds=report.kinds or None)
    store.commit()
    return written


def canonical_asset_ids(store: Store, ids: Sequence[str]) -> dict[str, str]:
    """Each id to the asset that stands for it: itself when it is not a copy."""
    found = store.canonical_map(ids)
    return {str(asset_id): found.get(str(asset_id), str(asset_id)) for asset_id in ids}


def report_to_dict(report: DedupReport) -> dict[str, Any]:
    """The report as JSON-safe data: counts and cluster books, never texts."""
    return {
        "similarity": report.similarity,
        "min_chars": report.min_chars,
        "kinds": report.kinds,
        "described": report.described,
        "skipped_short": report.skipped_short,
        "short_groups": report.short_groups,
        "n_clusters": len(report.clusters),
        "copies": report.copies,
        "seconds": report.seconds,
        **({"exact_file_duplicates": report.exact_file_duplicates} if report.exact_file_duplicates is not None else {}),
        "clusters": [
            {
                "kind": cluster.kind,
                "canonical_id": cluster.canonical_id,
                "canonical_reason": cluster.canonical_reason,
                "copies": cluster.copies,
                "by_method": cluster.by_method,
                "members": [dict(member) for member in cluster.members],
            }
            for cluster in report.clusters
        ],
    }


def report_text(report: DedupReport, store: Store, *, limit: int = 20) -> str:
    """The report for people: the summary and the largest clusters, no texts."""
    shown = report.clusters[: max(int(limit), 0)]
    lines = [
        f"similarity {report.similarity:.2f}  min_chars {report.min_chars:,}  "
        f"kinds: {', '.join(report.kinds) if report.kinds else 'all'}",
        f"described {report.described:,}  too short to sketch {report.skipped_short:,} "
        f"(exact groups among them: {report.short_groups:,})  "
        f"clusters {len(report.clusters):,}  copies {report.copies:,}  in {report.seconds:.1f} s",
    ]
    if not report.clusters:
        lines.append("no copies found")
        return "\n".join(lines)
    if not shown:
        lines.append(f"showing 0 of {len(report.clusters):,} clusters")
        return "\n".join(lines)
    lines.append(f"largest clusters (of {len(report.clusters):,}):")
    for index, cluster in enumerate(shown, 1):
        methods = ", ".join(f"{method} {count}" for method, count in sorted(cluster.by_method.items()))
        lines.append(
            f" {index:2d}. [{cluster.kind}] {len(cluster.members):,} members"
            + (f"  ({methods})" if methods else "")
        )
        for member in cluster.members[:8]:
            where = _short_path(str(member.get("root") or ""), str(member.get("rel_path") or ""))
            role = "canonical" if member.get("canonical") else "copy"
            lines.append(
                f"     {role} {member['asset_id'][:12]}  {where}"
                if member.get("rel_path")
                else f"     {role} {member['asset_id'][:12]}  (no file record)"
            )
            if not member.get("canonical"):
                lines[-1] += f"  similarity {float(member['similarity']):.3f} {member['method']}"
            lines.append(f"       why: {member['reason']}")
        if len(cluster.members) > 8:
            lines.append(f"     ... and {len(cluster.members) - 8:,} more")
    return "\n".join(lines)


def _short_path(root: str, rel_path: str, width: int = 72) -> str:
    """One path for display: the tail of it when it is longer than ``width``."""
    full = f"{root}/{rel_path}" if root else rel_path
    if len(full) <= width:
        return full
    return "…" + full[-(width - 1) :]
