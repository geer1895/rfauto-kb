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
  produces are similarities between text fingerprints and counts.

Method. Each text is reduced to a 64-bit SimHash signature (Manku, Jain and
Das Sarma, "Detecting Near-Duplicates for Web Crawling", WWW 2007) over the
normalised word tokens — the same normalisation the full-text index uses, so
case, punctuation and whitespace differences do not hide a copy. Exact copies
are grouped first by a stable hash of the whole normalised text. Near copies
are then found with banded candidate generation, as in that paper: the
signature is split into eight 8-bit bands. Within six differing bits at most
six bands carry a difference, so at least two bands stay whole, so any pair of
whole bands is a shared key: the anchors of clusters are indexed by their 28
band pairs, and a text is verified only against the anchors it shares a pair
with. At the default ``similarity`` of 0.9 that finds every eligible pair with
no exception at all, while meeting a handful of candidates instead of the
whole kind (thresholds below 0.875 fall back to single-band lookup, which is
probabilistic). A candidate joins the cluster whose anchor — its first text —
it is closest to, when it is at least ``similarity`` similar to that anchor.
Where no anchor is close enough but a text that already joined a cluster is,
it joins through that text: a copy of a copy is still a copy of what the
cluster holds. Versions of one passage drift apart, and without this step an
earlier, looser anchor split two texts that were near copies of each other
(measured on a real library: four versions of one passage, any two 0.97
alike, in two groups). So a cluster can hold two texts that are not near
copies of each other; every member is a near copy of some other member.

Texts shorter than ``min_chars`` (200 by default) are not fingerprinted: too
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

Every copy's stored ``similarity`` is measured against its cluster's anchor
fingerprint (the value the copy was verified against), not against the
canonical; ``method`` is ``exact`` when the copy's normalised text is
identical to its cluster anchor's, ``near`` otherwise.
"""

from __future__ import annotations

import hashlib
import struct
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .config import DedupSettings
from .store import Store
from .textutil import tokenize

# Config holds the defaults; the algorithm never invents its own numbers.
_DEFAULTS = DedupSettings()

_BITS = 64  # signature width; Hamming similarity of two texts is over these bits
_BAND_BITS = 8  # one band of the signature, for banded candidate generation
_N_BANDS = _BITS // _BAND_BITS
_BAND_KEYS = 1 << _BAND_BITS

# Fingerprints are accumulated bit-parallel: 64 fields of 16 bits inside one
# integer, one field per signature bit. A field holds a text's whole token
# weight, so a text of at least this many tokens falls back to the slow path.
_FIELD_BITS = 16
_FIELD_MASK = (1 << _FIELD_BITS) - 1
_PACKED_BYTES = _BITS * _FIELD_BITS // 8
_FIELD_GUARD = 1 << (_FIELD_BITS - 1)

# Token hash cache: the cost of fingerprinting is per vocabulary, not per
# token occurrence. Cleared wholesale when it grows past the cap, which keeps
# memory bounded and keeps the hits: common words stay cached across texts.
_TOKEN_CACHE_MAX = 200_000
_token_signs: dict[str, tuple[int, int]] = {}

Progress = Callable[[str, int, int], None]


def _token_sign(token: str) -> tuple[int, int]:
    """(64-bit hash of one token, its hash spread into 64 weight fields)."""
    got = _token_signs.get(token)
    if got is None:
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        one = int.from_bytes(digest, "little")
        spread = 0
        for bit in range(_BITS):
            if (one >> bit) & 1:
                spread |= 1 << (_FIELD_BITS * bit)
        got = (one, spread)
        if len(_token_signs) >= _TOKEN_CACHE_MAX:
            _token_signs.clear()
        _token_signs[token] = got
    return got


def _bit_sum(counts: dict[str, int]) -> int:
    """Per-bit token weights, packed 64 times 16 bits wide."""
    packed = 0
    for token, weight in counts.items():
        packed += weight * _token_sign(token)[1]
    return packed


def _sign_slow(counts: Counter) -> int:
    """The same fingerprint, one bit at a time, for texts too long to pack."""
    sums = [0] * _BITS
    for token, n in counts.items():
        one = _token_sign(token)[0]
        for bit in range(_BITS):
            sums[bit] += n if (one >> bit) & 1 else -n
    return sum(1 << bit for bit, total in enumerate(sums) if total > 0)


def fingerprint(text: str) -> int:
    """64-bit SimHash of a text, stable across processes and machines.

    Tokens are the full-text index's tokens: case-folded, punctuation and
    whitespace normalised (see textutil.tokenize). Each token occurrence
    votes on every bit; the bit is set when the votes for it win. Equal texts
    have equal fingerprints; texts a few words apart differ in few bits.
    An empty text fingerprints to 0.
    """
    return _sign(text)[0]


def exact_key(text: str) -> str:
    """Stable hash of the whole normalised text: the key of an exact copy.

    Normalised the same way the fingerprint is, so two texts are exact copies
    when, and only when, they differ in nothing but case, punctuation and
    whitespace.
    """
    return _sign(text)[1]


def _sign(text: str) -> tuple[int, str]:
    tokens = tokenize(text)
    key = hashlib.sha256(" ".join(tokens).encode("utf-8")).hexdigest()
    if not tokens:
        return 0, key
    counts = Counter(tokens)
    if len(tokens) >= _FIELD_GUARD:
        return _sign_slow(counts), key
    packed = _bit_sum(counts)
    fields = struct.unpack("<64H", packed.to_bytes(_PACKED_BYTES, "little"))
    weight = len(tokens)
    fp = 0
    for bit, votes in enumerate(fields):
        if votes * 2 > weight:
            fp |= 1 << bit
    return fp, key


def hamming_similarity(a: int, b: int) -> float:
    """Share of signature bits two fingerprints agree on (1.0 for equals)."""
    return 1.0 - (a ^ b).bit_count() / _BITS


# ------------------------------------------------------------------ location
CLASS_ESTABLISHED = 0  # an established place: shallow, nothing temporary in the path
CLASS_ORDINARY = 1
CLASS_GENERATED = 2  # a generated or temporary look: a snapshot, a rebuild, a capture
_CLASS_NAMES = {CLASS_ESTABLISHED: "established", CLASS_ORDINARY: "ordinary", CLASS_GENERATED: "generated"}

# Chosen on evidence from a real lake, not convention (module docstring has the
# numbers): these path component shapes marked a copy over the text it copies
# dozens to thousands of times, and the text it copied never or almost never.
_TEMPORARY_CONTAINS = ("snap", "docs_site", "delta", "rerun", "repro", "backup", "cache", "copy")
_TEMPORARY_PREFIX = ("_", "tmp", "temp")
_TEMPORARY_SUFFIX = ("_logs", ".log", ".bak", "_bak")
_TEMPORARY_EXACT = frozenset(("logs", "docs", "doc", "documents", "documentation"))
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


# Candidate index over cluster anchors. Within six differing bits at most six
# of the eight 8-bit bands carry a difference, so at least two bands stay
# whole, so any pair of whole bands is a shared key: indexed by band pairs, a
# query is guaranteed to meet every anchor within that distance — no misses at
# all — while meeting only a handful of unrelated candidates (28 entries per
# anchor; a query looks up 28 keys whose buckets are near-empty).
_BAND_PAIRS = tuple((i, j) for i in range(_N_BANDS) for j in range(i + 1, _N_BANDS))
_PAIR_MAX_DISTANCE = _N_BANDS - 2  # six bits: the distance two whole bands guarantee


class _pair_index:
    """Band-pair lookup of cluster anchors, used while ``max_distance <= 6``."""

    __slots__ = ("_pairs",)

    def __init__(self) -> None:
        self._pairs: dict[int, list[int]] = {}

    @staticmethod
    def _keys(fp: int) -> list[int]:
        values = [(fp >> (_BAND_BITS * band)) & (_BAND_KEYS - 1) for band in range(_N_BANDS)]
        return [
            ((i * _N_BANDS + j) << (2 * _BAND_BITS)) | (values[i] << _BAND_BITS) | values[j]
            for i, j in _BAND_PAIRS
        ]

    def add(self, position: int, fp: int) -> None:
        pairs = self._pairs
        setdefault = pairs.setdefault
        for key in self._keys(fp):
            setdefault(key, []).append(position)

    def query(self, fp: int) -> set[int]:
        pairs = self._pairs
        get = pairs.get
        found: set[int] = set()
        update = found.update
        for key in self._keys(fp):
            hit = get(key)
            if hit:
                update(hit)
        return found


class _band_index:
    """Single-band lookup of every unit of one kind, anchors and joined members alike.

    Two units within seven differing bits share at least one whole band, so a
    query here meets every unit that close. Its buckets are far larger than the
    pair index's (a family of near boilerplate lands in the same few buckets),
    so it is asked only where no anchor is close enough, which is rare.
    """

    __slots__ = ("_bands",)

    def __init__(self) -> None:
        self._bands: dict[int, list[int]] = {}

    @staticmethod
    def _keys(fp: int) -> list[int]:
        return [
            band * _BAND_KEYS | ((fp >> (_BAND_BITS * band)) & (_BAND_KEYS - 1))
            for band in range(_N_BANDS)
        ]

    def add(self, position: int, fp: int) -> None:
        bands = self._bands
        for key in self._keys(fp):
            bands.setdefault(key, []).append(position)

    def query(self, fp: int) -> set[int]:
        bands = self._bands
        get = bands.get
        found: set[int] = set()
        update = found.update
        for key in self._keys(fp):
            hit = get(key)
            if hit:
                update(hit)
        return found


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
    fingerprinted: int
    skipped_short: int
    seconds: float
    short_groups: int = 0  # clusters of exact copies among the texts too short to fingerprint
    clusters: list[DuplicateCluster] = field(default_factory=list)

    @property
    def copies(self) -> int:
        return sum(cluster.copies for cluster in self.clusters)


def find_duplicates(
    store: Store,
    *,
    similarity: float | None = None,
    min_chars: int | None = None,
    kinds: Sequence[str] | None = None,
    progress: Progress | None = None,
) -> DedupReport:
    """Find every copy among the library's long-enough texts, per asset kind.

    ``similarity`` is the fingerprint agreement from which two texts count as
    one (default from config, 0.9); ``min_chars`` is the text length under
    which a text is skipped as too short to judge (default 200); ``kinds``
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

    records: list[tuple[str, str, int, str]] = []  # (asset_id, kind, fingerprint, exact key)
    for asset_id, kind, text in store.conn.execute(
        f"SELECT asset_id, kind, text FROM assets WHERE {where}", params
    ):
        fp, key = _sign(text)
        records.append((str(asset_id), str(kind), fp, key))
        if progress and len(records) % 10_000 == 0:
            progress("read", len(records), total)
    if progress:
        progress("read", len(records), total)
    records.sort()

    clusters = _cluster(records, agree, progress)
    long_clusters = len(clusters)
    clusters.extend(_short_exact(store, short, kind_list))
    _elect(store, clusters)
    return DedupReport(
        similarity=agree,
        min_chars=short,
        kinds=kind_list or [],
        fingerprinted=len(records),
        skipped_short=int(skipped),
        seconds=round(time.monotonic() - started, 3),
        short_groups=len(clusters) - long_clusters,
        clusters=sorted(clusters, key=lambda c: (-len(c.members), c.canonical_id)),
    )


def _short_exact(store: Store, short: int, kind_list: list[str] | None) -> list[DuplicateCluster]:
    """Exact copies among the texts too short to fingerprint.

    A short text cannot be judged for nearness, but it needs no fingerprint to be an exact
    copy: same kind, same title, same words — a rule, a card's small table, a template's head
    line. Nothing finer is claimed for them.
    """
    groups: dict[tuple[str, str, str], list[str]] = {}
    for asset_id, kind, title, text in store.conn.execute(
        f"SELECT asset_id, kind, title, text FROM assets WHERE length(text) > 0 AND length(text) < ?"
        f"{_kind_sql(kind_list)}",
        [short, *kind_list] if kind_list else [short],
    ):
        key = (str(kind), " ".join((title or "").split()), " ".join((text or "").split()))
        groups.setdefault(key, []).append(str(asset_id))
    return [
        DuplicateCluster(
            kind=kind, canonical_id="", canonical_reason="",
            members=[{"asset_id": asset_id, "similarity": 1.0, "method": "exact"} for asset_id in sorted(ids)],
        )
        for (kind, _title, _text), ids in sorted(groups.items())
        if len(ids) > 1
    ]


def _kind_sql(kind_list: list[str] | None) -> str:
    return f" AND kind IN ({', '.join('?' * len(kind_list))})" if kind_list else ""


def _nearest(candidates: set[int], fingerprints: list[int], fp: int) -> tuple[int, int]:
    """The candidate closest to ``fp`` as ``(position, distance)``; ``(-1, 65)`` when there is none."""
    best, best_distance = -1, _BITS + 1
    for candidate in sorted(candidates):
        distance = (fp ^ fingerprints[candidate]).bit_count()
        if distance < best_distance:
            best, best_distance = candidate, distance
            if distance == 0:
                break  # identical fingerprints: no candidate can do better
    return best, best_distance


def _nearest_member(
    candidates: set[int], fingerprints: list[int], cluster_of: dict[int, int], fp: int, max_distance: int
) -> tuple[int, int]:
    """The cluster of the joined member closest to ``fp``: ``(anchor, distance to that member)``.

    Only units that already joined a cluster are looked at; the anchors were tried before.
    """
    best, best_distance = -1, max_distance + 1
    for candidate in sorted(candidates):
        anchor = cluster_of.get(candidate)
        if anchor is None:
            continue
        distance = (fp ^ fingerprints[candidate]).bit_count()
        if distance < best_distance:
            best, best_distance = anchor, distance
            if distance == 0:
                break
    return best, best_distance


def _cluster(
    records: list[tuple[str, str, int, str]], agree: float, progress: Progress | None
) -> list[DuplicateCluster]:
    """Exact copies first, then near copies verified against cluster anchors."""
    max_distance = int(_BITS * (1.0 - agree) + 1e-9)
    # Exact copies of one text become one unit before any near pass: one
    # fingerprint per distinct text, whatever folder it was found in.
    units: dict[tuple[str, str], list[str]] = {}  # (kind, exact key) -> asset ids
    fps: dict[tuple[str, str], int] = {}
    for asset_id, kind, fp, key in records:
        units.setdefault((kind, key), []).append(asset_id)
        fps.setdefault((kind, key), fp)
    order = sorted(units, key=lambda k: (k[0], units[k][0]))

    clusters: list[DuplicateCluster] = []
    kinds_in_order = sorted({k[0] for k in order})
    for kind_index, kind in enumerate(kinds_in_order):
        same_kind = [k for k in order if k[0] == kind]
        kind_fps = [fps[unit] for unit in same_kind]  # list, not dict: one lookup per candidate
        cluster_of: dict[int, int] = {}  # unit position -> the anchor of its cluster
        # Anchors are looked up by band pairs up to six differing bits (tight buckets); at a lower
        # threshold, where that guarantee ends, by single bands.
        index = _pair_index() if max_distance <= _PAIR_MAX_DISTANCE else _band_index()
        members = _band_index()  # every unit, asked only where no anchor is close enough
        for position, fp in enumerate(kind_fps):
            best_anchor, best_distance = _nearest(index.query(fp), kind_fps, fp)
            if best_distance > max_distance:
                # No anchor is close enough. A member of a cluster may still be: versions of one
                # passage drift apart, and a near copy of a copy is still a copy of what the cluster holds.
                best_anchor, best_distance = _nearest_member(
                    members.query(fp), kind_fps, cluster_of, fp, max_distance
                )
            if best_distance <= max_distance:
                cluster_of[position] = best_anchor
            else:
                index.add(position, fp)
            members.add(position, fp)
        groups: dict[int, list[int]] = {}  # anchor position -> member positions
        for position, anchor in cluster_of.items():
            groups.setdefault(anchor, []).append(position)
        # every unit that did not join is an anchor, the first text of its own cluster;
        # a unit of exact copies is a cluster even when nothing joined it
        anchors = [p for p in range(len(same_kind)) if p not in cluster_of]
        for anchor in anchors:
            member_positions = [anchor, *groups.get(anchor, ())]
            if len(member_positions) < 2 and len(units[same_kind[anchor]]) < 2:
                continue
            anchor_fp = fps[same_kind[anchor]]
            anchor_key = same_kind[anchor]
            members: list[dict[str, Any]] = []
            for position in member_positions:
                method = "exact" if same_kind[position] == anchor_key else "near"
                similarity = 1.0 if method == "exact" else hamming_similarity(fps[same_kind[position]], anchor_fp)
                for asset_id in units[same_kind[position]]:
                    members.append(
                        {"asset_id": asset_id, "similarity": round(similarity, 6), "method": method}
                    )
            clusters.append(
                DuplicateCluster(kind=kind, canonical_id="", canonical_reason="", members=members)
            )
        if progress:
            progress("cluster", kind_index + 1, len(kinds_in_order))
    return clusters


def _elect(store: Store, clusters: list[DuplicateCluster]) -> None:
    """Choose the asset that stands for each cluster, by where its file sits.

    Only members of clusters need paths; a library of distinct texts is never
    read for paths at all.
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
        for key, member in keyed:
            member["root"] = key[3]
            member["rel_path"] = key[2]
            member["location_class"] = key[0]
            if member is best:
                member["canonical"] = True
                member["reason"] = cluster.canonical_reason
            else:
                member["canonical"] = False
                member["reason"] = _decided_by(best_key, key)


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
        "fingerprinted": report.fingerprinted,
        "skipped_short": report.skipped_short,
        "short_groups": report.short_groups,
        "n_clusters": len(report.clusters),
        "copies": report.copies,
        "seconds": report.seconds,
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
        f"fingerprinted {report.fingerprinted:,}  too short to fingerprint {report.skipped_short:,} "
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
