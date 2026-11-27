"""Tests for near-duplicate records: exact and near copies, cluster anchors,
canonical election by location, marking, and the report views."""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from design_kb.cli_dedup import app as dedup_app
from design_kb.config import DedupSettings, LibraryConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.dedup import (
    CLASS_ESTABLISHED,
    CLASS_GENERATED,
    CLASS_ORDINARY,
    _sign_slow,
    canonical_asset_ids,
    exact_key,
    find_duplicates,
    fingerprint,
    hamming_similarity,
    location_class,
    mark_duplicates,
    report_text,
    report_to_dict,
)
from design_kb.store import Store
from design_kb.textutil import tokenize

runner = CliRunner()

# ----------------------------------------------------------------- text maker
# Calibrated for this build of the module: a few swapped words leave a text a
# near copy (fingerprint distance up to 6 of 64), many leave it far below the
# 0.9 threshold (distance 15 and more). Every word in a text is distinct, so no
# token dominates the vote, and each text carries its own all-letter prefix, so
# two texts from different seeds share no token at all (a prefix holding a
# digit would be split by the tokeniser into a dominant shared token). The
# texts are deterministic and so are the distances; the premises are asserted
# inside the tests that rely on them.
_CONS = "bcdfgklmnprstv"
_VOW = "aeiou"


def word(index: int) -> str:
    return (
        f"{_CONS[index % 14]}{_VOW[(index // 14) % 5]}{_CONS[(index // 70) % 14]}"
        f"{_VOW[(index // 980) % 5]}{_CONS[(index // 4900) % 14]}"
    )


def prefix_of(seed: int) -> str:
    return f"{_CONS[seed % 14]}{_VOW[(seed // 14) % 5]}{_CONS[(seed // 70) % 14]}"


def make_text(seed: int, n: int = 1600) -> str:
    prefix = prefix_of(seed)
    return " ".join(
        prefix + w + (", " if j % 13 == 12 else "")
        for j, w in enumerate(word((i * 13 + seed * 29) % 4900) for i in range(n))
    )


def swap_words(text: str, seed: int, start: int, count: int) -> str:
    prefix = prefix_of(seed)
    out = text
    for i in range(start, start + count):
        out = out.replace(prefix + word((i * 13 + seed * 29) % 4900), f"zzq{seed}{i}", 1)
    return out


def marker_of(seed: int) -> str:
    return prefix_of(seed) + word((5 * 13 + seed * 29) % 4900)


def distance(a: int, b: int) -> float:
    return 64 - hamming_similarity(a, b) * 64


# ---------------------------------------------------------------------- store
def make_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    store.upsert_root("docs", "docs", str(tmp_path / "docs"), False, {})
    store.upsert_root("runs", "runs", str(tmp_path / "runs"), False, {})
    return store


def put(store: Store, root: str, rel_path: str, drafts: list[AssetDraft], sha: str = "f0") -> str:
    record = FileRecord(
        path=None,
        rel_path=rel_path,
        name=rel_path.rsplit("/", 1)[-1],
        ext="md",
        size=100,
        mtime_ns=1,
        content_sha256=sha,
        root_id=root,
        root_path=Path("."),
    )
    file_id = store.upsert_file(record)
    return store.replace_assets(
        file_id, drafts, content_sha256=sha, connector_id="test", connector_version="1"
    )[0]


def draft(kind: str, text: str, asset_id: str) -> AssetDraft:
    return AssetDraft(kind=kind, title=asset_id, text=text, asset_id=asset_id)


def rows(store: Store) -> set[tuple[str, str, float, str]]:
    return {
        (r["asset_id"], r["canonical_id"], round(r["similarity"], 6), r["method"])
        for r in store.duplicate_rows()
    }


@pytest.fixture
def store(tmp_path: Path):
    got = make_store(tmp_path)
    yield got
    got.close()


# ---------------------------------------------------------------- fingerprints
def test_fingerprint_is_stable_and_normalisation_ignores_case_and_punctuation() -> None:
    from design_kb.dedup import _token_signs

    text = "The Wilkinson divider splits a 2.4 GHz signal; arm width 1.2 mm."
    same = "  THE WILKINSON DIVIDER, SPLITS: A 2.4 GHZ SIGNAL... ARM WIDTH 1.2 MM!! "
    a = fingerprint(text)
    assert 0 <= a < 2**64
    assert a == fingerprint(same)
    assert exact_key(text) == exact_key(same)
    assert exact_key(text) != exact_key(text + " and one more word")
    _token_signs.clear()
    assert fingerprint(text) == a  # the token cache must not change an answer


def test_packed_accumulation_matches_the_slow_path() -> None:
    text = make_text(5, 400)
    counts = Counter(tokenize(text))
    assert fingerprint(text) == _sign_slow(counts)


def test_hamming_similarity_bounds() -> None:
    assert hamming_similarity(0, 0) == 1.0
    assert hamming_similarity(0, 2**64 - 1) == 0.0


def test_similarity_and_min_chars_are_validated(store: Store) -> None:
    with pytest.raises(ValueError):
        find_duplicates(store, similarity=1.2)
    with pytest.raises(ValueError):
        find_duplicates(store, similarity=0.3)
    with pytest.raises(ValueError):
        find_duplicates(store, min_chars=-1)


def test_location_class_helpers() -> None:
    assert location_class("kb.md")[0] == CLASS_ESTABLISHED
    assert location_class("a/b.md")[0] == CLASS_ESTABLISHED
    assert location_class("deep/normal/dir/x.md")[0] == CLASS_ORDINARY
    kind, why = location_class("runs/_snap_final/report.md")
    assert kind == CLASS_GENERATED and why == "_snap_final"
    assert location_class("runs/logs/x.md")[0] == CLASS_GENERATED
    assert location_class("runs/keep/copy.txt")[0] == CLASS_GENERATED
    # 'preview' alone is not a marker: it marked copies and originals alike in the measured lake
    assert location_class("runs/site/preview.md") == (CLASS_ORDINARY, None)


# ------------------------------------------------------------------ clustering
def test_exact_copies_across_folders_cluster_behind_the_established_copy(store: Store) -> None:
    text = make_text(1)
    put(store, "docs", "kb.md", [draft("section", text, "s-docs")], sha="f1")
    put(store, "runs", "20260101_snap/notes.md", [draft("section", text, "s-snap")], sha="f2")
    put(store, "runs", "regen_logs/copy.md", [draft("section", text, "s-logs")], sha="f3")
    put(store, "runs", "archive/t.md", [draft("table", text, "t-x")], sha="f4")
    store.commit()
    report = find_duplicates(store)
    assert report.fingerprinted == 4 and report.skipped_short == 0
    assert len(report.clusters) == 1
    cluster = report.clusters[0]
    assert cluster.kind == "section" and cluster.canonical_id == "s-docs"
    assert cluster.copies == 2 and cluster.by_method == {"exact": 2}
    assert all(m["method"] == "exact" and m["similarity"] == 1.0 for m in cluster.members[1:])
    assert {m["asset_id"] for m in cluster.members} == {"s-docs", "s-snap", "s-logs"}
    assert cluster.canonical_reason.startswith("established")
    assert store.duplicate_rows() == []  # find never writes


def test_near_copy_joins_and_far_copy_does_not(store: Store) -> None:
    base = make_text(36)
    near = swap_words(base, 36, 100, 3)
    far = swap_words(base, 36, 100, 30)
    fp = fingerprint(base)
    assert distance(fp, fingerprint(near)) <= 5  # premise: near, above 0.9
    assert distance(fp, fingerprint(far)) >= 15  # premise: far, below 0.9
    put(store, "docs", "base.md", [draft("section", base, "s-base")], sha="f1")
    put(store, "runs", "tmp/near.md", [draft("section", near, "s-near")], sha="f2")
    put(store, "runs", "tmp/far.md", [draft("section", far, "s-far")], sha="f3")
    store.commit()
    report = find_duplicates(store)
    assert len(report.clusters) == 1
    cluster = report.clusters[0]
    assert {m["asset_id"] for m in cluster.members} == {"s-base", "s-near"}
    copy = cluster.members[1]
    assert copy["asset_id"] == "s-near"
    assert copy["method"] == "near" and copy["similarity"] >= 0.9
    assert cluster.members[0]["rel_path"] == "base.md"


def test_a_copy_of_a_copy_joins_through_the_copy(store: Store) -> None:
    a = make_text(36)
    b = swap_words(a, 36, 100, 6)
    c = swap_words(b, 36, 400, 6)
    fa, fb, fc = fingerprint(a), fingerprint(b), fingerprint(c)
    assert distance(fa, fb) <= 6 and distance(fb, fc) <= 6  # premises: each step is near
    assert distance(fa, fc) >= 9  # premise: the ends are not near each other
    put(store, "docs", "a.md", [draft("section", a, "s-a")], sha="f1")
    put(store, "runs", "tmp/b.md", [draft("section", b, "s-b")], sha="f2")
    put(store, "runs", "tmp2/c.md", [draft("section", c, "s-c")], sha="f3")
    store.commit()
    report = find_duplicates(store)
    # One cluster: c is a near copy of b, which stands behind a. The cluster then holds a and c, which
    # are not near copies of each other; what it claims is that every member is a near copy of another.
    assert len(report.clusters) == 1 and report.copies == 2
    cluster = report.clusters[0]
    assert cluster.canonical_id == "s-a"
    assert [(m["asset_id"], m["method"]) for m in cluster.members[1:]] == [("s-b", "near"), ("s-c", "near")]
    assert cluster.members[1]["similarity"] >= 0.9 and cluster.members[2]["similarity"] < 0.9  # to the anchor


def test_a_near_copy_of_a_member_joins_however_far_the_anchor_is(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shape a real library showed: four versions of one passage, any two 0.97 alike, in two groups,
    because an earlier text had taken one of them and the others were too far from that anchor."""
    from design_kb import dedup

    fingerprints = {"anchor": 0x00, "member": 0x3F, "late": 0xFF}  # member is 6 bits from the anchor, late 2 from member, 8 from anchor
    texts = {name: f"{name} " + "word " * 60 for name in fingerprints}
    monkeypatch.setattr(dedup, "_sign", lambda text: (fingerprints[text.split()[0]], text))
    # Read in this order: the anchor, then the text that joins it, then the one that is near only the second.
    for number, name in enumerate(fingerprints):
        put(store, "runs", f"{name}.md", [draft("section", texts[name], f"s-{number}-{name}")], sha=name)
    store.commit()
    report = dedup.find_duplicates(store)
    assert len(report.clusters) == 1  # and not two, as an anchor-only pass made of it
    members = {m["asset_id"]: m for m in report.clusters[0].members}
    assert set(members) == {"s-0-anchor", "s-1-member", "s-2-late"}
    # The similarity on a copy is the one to the anchor, which for the late text is below the threshold.
    assert members["s-1-member"]["similarity"] == pytest.approx(1 - 6 / 64)
    assert members["s-2-late"]["similarity"] == pytest.approx(1 - 8 / 64)


def test_kinds_never_cluster_together(store: Store) -> None:
    text = make_text(2)
    put(store, "docs", "s.md", [draft("section", text, "s-one")], sha="f1")
    put(store, "runs", "tmp/t.md", [draft("table", text, "t-one")], sha="f2")
    put(store, "runs", "tmp/d.md", [draft("document", text, "d-one")], sha="f3")
    store.commit()
    report = find_duplicates(store)
    assert report.clusters == [] and report.copies == 0


def test_short_texts_are_skipped(store: Store) -> None:
    put(store, "runs", "tiny.md", [draft("section", "too short to judge " * 3, "s-tiny")], sha="f1")
    put(store, "runs", "tiny2.md", [draft("section", "also short " * 5, "s-tiny2")], sha="f2")
    store.commit()
    report = find_duplicates(store)
    assert report.fingerprinted == 0 and report.skipped_short == 2 and report.clusters == []
    assert find_duplicates(store, min_chars=10).fingerprinted == 2


def test_short_texts_group_only_as_exact_copies(store: Store) -> None:
    """A rule or a card's small table is too short to judge for nearness, but an exact copy needs no fingerprint."""
    rule = "R001 · Wilkinson arm: lambda/4, er_eff from the substrate record"

    def rule_asset(asset_id: str, title: str, text: str) -> AssetDraft:
        return AssetDraft(kind="rule", title=title, text=text, asset_id=asset_id)

    put(store, "docs", "knowledge/rules.yaml", [rule_asset("r-docs", "rule R001", rule)], sha="f1")
    put(store, "runs", "_snap/knowledge/rules.yaml", [rule_asset("r-snap", "rule R001", rule)], sha="f2")
    # The same words under another name, or a near text under the same name: nothing is claimed.
    put(store, "runs", "tmp/x.yaml", [rule_asset("r-elsewhere", "rule R777", rule)], sha="f3")
    put(store, "runs", "tmp/y.yaml", [rule_asset("r-near", "rule R001", rule.replace("lambda/4", "lambda/2"))], sha="f4")
    store.commit()
    report = find_duplicates(store)
    assert report.fingerprinted == 0 and report.skipped_short == 4 and report.short_groups == 1
    cluster = report.clusters[0]
    assert cluster.canonical_id == "r-docs" and [m["asset_id"] for m in cluster.members] == ["r-docs", "r-snap"]
    assert cluster.members[1]["method"] == "exact" and cluster.members[1]["similarity"] == 1.0
    assert "exact groups among them: 1" in report_text(report, store)
    marked = mark_duplicates(store, report)
    assert marked == {"copies": 1, "clusters": 1} and store.canonical_map(["r-snap"]) == {"r-snap": "r-docs"}


def test_progress_callback_reports_events(store: Store) -> None:
    put(store, "runs", "a.md", [draft("section", make_text(7), "s-a")], sha="f1")
    store.commit()
    seen: list[tuple[str, int, int]] = []
    find_duplicates(store, progress=lambda event, done, total: seen.append((event, done, total)))
    assert ("read", 1, 1) in seen
    assert any(event == "cluster" for event, _done, _total in seen)


def test_empty_library_gives_an_empty_report(store: Store) -> None:
    report = find_duplicates(store)
    assert report.clusters == [] and report.fingerprinted == 0 and report.copies == 0
    assert report.similarity == 0.9 and report.min_chars == 200


# -------------------------------------------------------------------- election
def test_election_ignores_insertion_order_and_prefers_the_better_place(store: Store) -> None:
    text = make_text(3)
    put(store, "runs", "20260101_snap/a.md", [draft("section", text, "s-snap")], sha="f1")
    put(store, "runs", "logs/b/c.md", [draft("section", text, "s-logs")], sha="f2")
    put(store, "docs", "kb/notes.md", [draft("section", text, "s-docs")], sha="f3")
    store.commit()
    report = find_duplicates(store)
    assert len(report.clusters) == 1
    cluster = report.clusters[0]
    assert cluster.canonical_id == "s-docs"  # ordinary place beats generated looks
    assert cluster.canonical_reason.startswith("established")
    assert cluster.members[1]["reason"].startswith("its path looks generated")
    # with only generated-looking copies, the shallower one wins, not the newest
    other = make_text(4)
    put(store, "runs", "deep/normal/dir/x.md", [draft("section", other, "s-plain")], sha="f4")
    put(store, "runs", "_tmp/y.md", [draft("section", other, "s-tmp")], sha="f5")
    store.commit()
    by_canonical = {c.canonical_id: c for c in find_duplicates(store).clusters}
    assert by_canonical["s-plain"].members[1]["asset_id"] == "s-tmp"
    assert by_canonical["s-plain"].canonical_reason.startswith("ordinary")
    assert by_canonical["s-plain"].members[1]["reason"].startswith("its path looks generated")


def test_canonical_does_not_flip_when_a_worse_copy_arrives_later(store: Store) -> None:
    text = make_text(8)
    put(store, "docs", "kb.md", [draft("section", text, "s-docs")], sha="f1")
    store.commit()
    assert find_duplicates(store).clusters == []
    put(store, "runs", "_snap2/copy.md", [draft("section", text, "s-snap")], sha="f2")
    store.commit()
    assert find_duplicates(store).clusters[0].canonical_id == "s-docs"
    put(store, "runs", "_snap3/deeper/again.md", [draft("section", text, "s-snap2")], sha="f3")
    store.commit()
    cluster = find_duplicates(store).clusters[0]
    assert cluster.canonical_id == "s-docs" and cluster.copies == 2


def test_a_better_placed_copy_takes_over_deterministically(store: Store) -> None:
    text = make_text(9)
    put(store, "runs", "_snap/a.md", [draft("section", text, "s-snap")], sha="f1")
    put(store, "runs", "tmp2/b.md", [draft("section", text, "s-tmp")], sha="f2")
    store.commit()
    first = find_duplicates(store).clusters[0]
    assert first.canonical_id == "s-snap"  # the shallower temporary path
    assert first.canonical_reason.startswith("generated")
    put(store, "docs", "real.md", [draft("section", text, "s-docs")], sha="f3")
    store.commit()
    second = find_duplicates(store).clusters[0]
    assert second.canonical_id == "s-docs"
    assert second.canonical_reason.startswith("established")


def test_asset_held_by_several_files_is_judged_by_its_best_file(store: Store) -> None:
    text = make_text(10)
    shared = draft("section", text, "s-shared")
    put(store, "docs", "x.md", [shared], sha="f1")
    put(store, "runs", "_mirror/copy.md", [shared], sha="f2")
    put(store, "runs", "_mirror/elsewhere.md", [draft("section", text, "s-copy")], sha="f3")
    store.commit()
    assert len(store.asset_files(["s-shared"])["s-shared"]) == 2
    cluster = find_duplicates(store).clusters[0]
    assert cluster.canonical_id == "s-shared"
    best = cluster.members[0]
    assert best["rel_path"] == "x.md" and best["root"] == "docs"
    assert cluster.canonical_reason.startswith("established")


# --------------------------------------------------------------------- marking
def test_two_runs_give_identical_rows(store: Store) -> None:
    base = make_text(36)
    put(store, "docs", "base.md", [draft("section", base, "s-a")], sha="f1")
    put(store, "runs", "tmp/b.md", [draft("section", swap_words(base, 36, 100, 3), "s-b")], sha="f2")
    put(store, "runs", "20260101_snap/base.md", [draft("section", base, "s-a2")], sha="f3")
    store.commit()
    one = find_duplicates(store)
    two = find_duplicates(store)
    assert one.clusters == two.clusters
    assert rows(store) == set()
    written = mark_duplicates(store, one)
    assert written == {"copies": 2, "clusters": 1}  # an exact copy and a near copy
    first = rows(store)
    assert len(first) == 2
    mark_duplicates(store, find_duplicates(store))
    assert rows(store) == first


def test_mark_replaces_earlier_marks_and_leaves_unmarked_assets_alone(store: Store) -> None:
    base = make_text(36)
    put(store, "docs", "base.md", [draft("section", base, "s-a")], sha="f1")
    put(store, "runs", "tmp/b.md", [draft("section", swap_words(base, 36, 100, 3), "s-b")], sha="f2")
    put(store, "runs", "tmp2/c.md", [draft("section", swap_words(base, 36, 400, 6), "s-c")], sha="f3")
    store.commit()
    written = mark_duplicates(store, find_duplicates(store))
    assert written["copies"] == 2
    assert set(store.canonical_map(["s-a", "s-b", "s-c"])) == {"s-b", "s-c"}
    assert canonical_asset_ids(store, ["s-a", "s-b", "s-c"]) == {
        "s-a": "s-a",
        "s-b": "s-a",
        "s-c": "s-a",
    }
    # a stricter threshold drops the weaker near copy: the mapping is replaced whole
    stricter = mark_duplicates(store, find_duplicates(store, similarity=0.99))
    assert stricter["copies"] == 0
    assert rows(store) == set()
    assert canonical_asset_ids(store, ["s-b"]) == {"s-b": "s-b"}


def test_deleting_an_asset_removes_its_rows(store: Store) -> None:
    base = make_text(36)
    put(store, "docs", "base.md", [draft("section", base, "s-a")], sha="f1")
    put(store, "runs", "tmp/b.md", [draft("section", swap_words(base, 36, 100, 3), "s-b")], sha="f2")
    put(store, "runs", "20260101_snap/base.md", [draft("section", base, "s-a2")], sha="f3")
    store.commit()
    mark_duplicates(store, find_duplicates(store))
    assert len(rows(store)) == 2
    store.forget_file(store.get_file("runs", "tmp/b.md")["file_id"])
    store.commit()
    left = rows(store)
    assert left == {("s-a2", "s-a", 1.0, "exact")}
    assert store.duplicates_of(["s-a"]) == {"s-a": ["s-a2"]}


# ----------------------------------------------------------------------- views
def test_report_is_json_safe_and_carries_no_text(store: Store) -> None:
    text = make_text(11)
    marker = marker_of(11)
    put(store, "docs", "base.md", [draft("section", text, "s-a")], sha="f1")
    put(store, "runs", "_snap/deep/b.md", [draft("section", text, "s-b")], sha="f2")
    store.commit()
    data = report_to_dict(find_duplicates(store))
    flat = json.dumps(data)  # must not raise
    assert marker not in flat and text[:50] not in flat
    cluster = data["clusters"][0]
    assert cluster["kind"] == "section" and cluster["copies"] == 1
    member = cluster["members"][1]
    assert member["method"] == "exact" and member["canonical"] is False
    assert member["location_class"] == CLASS_GENERATED


def test_report_text_shows_counts_and_paths_not_texts(store: Store) -> None:
    text = make_text(11)
    marker = marker_of(11)
    put(store, "docs", "base.md", [draft("section", text, "s-a")], sha="f1")
    put(store, "runs", "_snap/deep/b.md", [draft("section", text, "s-b")], sha="f2")
    store.commit()
    report = find_duplicates(store)
    shown = report_text(report, store, limit=5)
    assert "fingerprinted 2" in shown
    assert "base.md" in shown and "_snap" in shown
    assert marker not in shown and text[:40] not in shown
    assert "why:" in shown
    assert "no copies" in report_text(find_duplicates(store, kinds=["table"]), store)


# ------------------------------------------------------------------------- CLI
class _Session:
    """Stand-in for cli.Session: the dedup commands use config() and store()."""

    def __init__(self, store: Store, settings: DedupSettings) -> None:
        self._store = store
        self._settings = settings

    def config(self) -> LibraryConfig:
        config = LibraryConfig(home=Path("."))
        config.dedup = self._settings
        return config

    def store(self) -> Store:
        return self._store


@pytest.fixture
def cli_store(tmp_path: Path):
    got = make_store(tmp_path)
    base = make_text(36)
    put(got, "docs", "base.md", [draft("section", base, "s-a")], sha="f1")
    put(got, "runs", "_snap/b.md", [draft("section", base, "s-b")], sha="f2")
    got.commit()
    yield got
    got.close()


def _invoke(store: Store, settings: DedupSettings, *args: str):
    mini = typer.Typer()

    @mini.callback()
    def session(ctx: typer.Context) -> None:
        ctx.obj = _Session(store, settings)

    mini.add_typer(dedup_app, name="dedup")
    return runner.invoke(mini, ["dedup", *args], catch_exceptions=False)


def test_cli_report_is_read_only_and_understands_json(cli_store: Store) -> None:
    settings = DedupSettings()
    before = cli_store.duplicate_stats()
    result = _invoke(cli_store, settings, "report")
    assert result.exit_code == 0
    assert "copies 1" in result.output and "s-a" in result.output
    assert cli_store.duplicate_stats() == before  # the report never writes
    data = json.loads(_invoke(cli_store, settings, "report", "--json").output)
    assert data["copies"] == 1 and data["n_clusters"] == 1
    assert data["similarity"] == 0.9 and data["min_chars"] == 200
    assert "s-a" not in _invoke(cli_store, settings, "report", "--limit", "0").output


def test_cli_report_uses_config_defaults_and_takes_overrides(cli_store: Store) -> None:
    settings = DedupSettings(similarity=0.99, min_chars=25_000)
    text = _invoke(cli_store, settings, "report").output
    assert "similarity 0.99" in text and "min_chars 25,000" in text and "copies 0" in text
    assert "copies 1" in _invoke(cli_store, settings, "report", "--min-chars", "200").output
    assert "no copies" in _invoke(cli_store, DedupSettings(), "report", "--kind", "table").output


def test_cli_mark_writes_and_reports(cli_store: Store) -> None:
    settings = DedupSettings()
    data = json.loads(_invoke(cli_store, settings, "mark", "--json").output)
    assert data["copies"] == 1 and data["clusters"] == 1 and "seconds" in data
    assert cli_store.canonical_map(["s-b"]) == {"s-b": "s-a"}
    assert "marked 1" in _invoke(cli_store, settings, "mark").output


def test_marking_some_kinds_keeps_the_marks_of_other_kinds_and_redraws_the_relations(cli_store: Store) -> None:
    from design_kb.graph import REL_NEAR_DUPLICATE

    settings = DedupSettings()
    put(cli_store, "docs", "t.md", [draft("table", make_text(77), "t-a")], sha="f3")
    put(cli_store, "runs", "_snap/t.md", [draft("table", make_text(77), "t-b")], sha="f4")
    cli_store.commit()
    marked = json.loads(_invoke(cli_store, settings, "mark", "--json").output)
    assert marked["copies"] == 2 and marked["clusters"] == 2 and marked["relations"] == 4  # both ways, each copy
    assert cli_store.edge_stats()["by_rel"][REL_NEAR_DUPLICATE] == 4

    # A pass limited to one kind replaces that kind's marks and leaves the other kind's alone.
    again = json.loads(_invoke(cli_store, settings, "mark", "--kind", "section", "--json").output)
    assert again["copies"] == 2 and again["kinds"] == ["section"] and again["relations"] == 4
    assert cli_store.canonical_map(["s-b", "t-b"]) == {"s-b": "s-a", "t-b": "t-a"}


# ----------------------------------------------------------------- performance
def test_performance_smoke_on_a_few_thousand_texts(store: Store) -> None:
    """Synthetic scale: distinct texts, each with an exact copy, some with a near variant."""
    items, with_near = 800, 400
    for i in range(items):
        text = make_text(i + 1, n=600)
        put(store, "docs", f"item{i}/main.md", [draft("section", text, f"it{i:04d}-a")], sha=f"h{i}a")
        put(store, "runs", f"_snap/item{i}/copy.md", [draft("section", text, f"it{i:04d}-b")], sha=f"h{i}b")
        if i < with_near:
            near = swap_words(text, i + 1, 100, 3)
            put(store, "runs", f"_logs/item{i}/near.md", [draft("section", near, f"it{i:04d}-n")], sha=f"h{i}n")
    store.commit()
    started = time.monotonic()
    report = find_duplicates(store)
    elapsed = time.monotonic() - started
    assert elapsed < 120  # loose bound; this build runs this in a few seconds
    assert report.fingerprinted == 2 * items + with_near
    assert report.copies >= items  # every exact pair is found
    assert report.copies <= items + with_near  # a near variant joins or stays out
    assert len(report.clusters) == items  # nothing ever joins across items
    assert all(cluster.canonical_id.endswith("-a") for cluster in report.clusters)
    for cluster in report.clusters:
        assert len(cluster.members) <= 3
        for member in cluster.members[1:]:
            assert member["similarity"] >= 0.9
            assert member["method"] in ("exact", "near")
