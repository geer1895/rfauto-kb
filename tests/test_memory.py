"""Design notes held to their evidence: verification, approval, supersession, reading."""

from __future__ import annotations

import pytest

from design_kb.contracts import AssetDraft
from design_kb.memory import (
    NoteRejected,
    add_note,
    approve_note,
    notes_for,
    record_note_from_model,
    reject_note,
    supersede,
)
from design_kb.store import Store


def _seed(tmp_path) -> tuple[Store, list[str]]:
    store = Store.open(tmp_path / "lib.sqlite3")
    ids = store.replace_assets(
        "f1",
        [
            AssetDraft(
                kind="design_run", title="run", locator="run",
                text="2.4 GHz wilkinson run on FR-4",
                fields={"run_id": "r1", "template_family": "wilkinson_power_divider",
                        "band_ghz": [2.3, 2.5]},
            ),
            AssetDraft(
                kind="section", title="notes", locator="s1",
                text="The arm length sets the resonance.\n\narm_len_mm = 18.1 was measured.",
            ),
            AssetDraft(
                kind="table", title="values", locator="t1", text="the recorded values",
                fields={"arm_len_mm": 18.1},
            ),
        ],
        content_sha256="h", connector_id="c", connector_version="1",
    )
    return store, ids


def _edges_of(store: Store, note_id: str) -> list[str]:
    return [row["dst_id"] for row in store.edges_from([f"note:{note_id}"], rel="supported_by")]


def test_a_persons_note_is_verified_approved_and_linked(tmp_path) -> None:
    store, (_run, section, table) = _seed(tmp_path)
    note = add_note(
        store,
        "The arm length sets the resonance; 18.1 mm was the measured value.",
        [
            {"asset_id": section, "quote": "arm_len_mm = 18.1"},
            {"asset_id": table, "quote": "arm_len_mm=18.1"},
        ],
        scope_template="wilkinson_power_divider", scope_band="2.3-2.5",
    )
    assert note["status"] == "approved" and note["origin"] == "person"
    assert note["evidence_missing"] == []
    assert len(note["evidence"]) == 2
    # The links that say what supports the note are in the graph, not only on the note.
    assert sorted(_edges_of(store, note["note_id"])) == sorted([section, table])


def test_a_models_note_waits_for_a_person_and_carries_no_links(tmp_path) -> None:
    store, (_run, section, _table) = _seed(tmp_path)
    note = record_note_from_model(
        store, "Resonance follows the arm length.",
        [{"asset_id": section, "quote": "The arm length sets the resonance."}],
        model="assistant", scope_template="wilkinson_power_divider",
    )
    assert note["status"] == "pending_review" and note["model"] == "assistant"
    assert _edges_of(store, note["note_id"]) == []
    assert [item["note_id"] for item in notes_for(store, template="wilkinson_power_divider")] == []


def test_a_forged_quote_refuses_the_whole_note(tmp_path) -> None:
    store, (_run, section, table) = _seed(tmp_path)
    with pytest.raises(NoteRejected) as excinfo:
        add_note(store, "The datasheet says the gap is 999 mm.",
                 [{"asset_id": section, "quote": "gap is 999 mm"}])
    result = excinfo.value.verification
    assert result["failed"] == 1 and result["items"][0]["ok"] is False
    assert "999 mm" in result["items"][0]["quote"]
    assert store.list_notes() == []
    assert store.conn.execute("SELECT COUNT(*) FROM design_note_evidence").fetchone()[0] == 0
    assert store.edge_stats()["edges"] == 0
    # One bad item out of several still refuses everything, and says which item failed.
    with pytest.raises(NoteRejected) as excinfo:
        add_note(store, "mixed", [
            {"asset_id": section, "quote": "arm_len_mm = 18.1"},
            {"asset_id": table, "quote": "not written anywhere"},
        ])
    assert excinfo.value.verification["items"][0]["ok"] is True
    assert excinfo.value.verification["items"][1]["ok"] is False
    assert "2 of 2" in str(excinfo.value)
    assert store.list_notes() == []


def test_approving_writes_the_links_a_person_stood_behind(tmp_path) -> None:
    store, (_run, section, _table) = _seed(tmp_path)
    note = record_note_from_model(store, "Resonance follows the arm length.",
                                  [{"asset_id": section, "quote": "arm length sets the resonance"}])
    approved = approve_note(store, note["note_id"], reason="checked against the run")
    assert approved["status"] == "approved"
    assert _edges_of(store, note["note_id"]) == [section]
    assert [item["note_id"] for item in notes_for(store)] == [note["note_id"]]
    assert store.get_note(note["note_id"])["reason"] == "checked against the run"
    # A note whose evidence has left the library cannot be stood behind.
    other = record_note_from_model(store, "Another claim.",
                                   [{"asset_id": section, "quote": "arm length sets the resonance"}])
    store._delete_assets([section])
    with pytest.raises(ValueError, match="left the library"):
        approve_note(store, other["note_id"])
    assert store.get_note(other["note_id"])["status"] == "pending_review"
    assert _edges_of(store, other["note_id"]) == []


def test_rejection_takes_a_note_out_without_deleting_it(tmp_path) -> None:
    store, (_run, section, _table) = _seed(tmp_path)
    note = record_note_from_model(store, "A claim a person turned down.",
                                  [{"asset_id": section, "quote": "arm length sets the resonance"}])
    approve_note(store, note["note_id"])
    rejected = reject_note(store, note["note_id"], reason="the measurement says otherwise")
    assert rejected["status"] == "rejected"
    assert _edges_of(store, note["note_id"]) == []
    assert notes_for(store) == []  # it no longer takes part
    assert store.get_note(note["note_id"]) is not None  # but it stays on record


def test_superseding_retires_the_old_note_and_its_links(tmp_path) -> None:
    store, (_run, section, table) = _seed(tmp_path)
    old = add_note(store, "The arm length sets the resonance.",
                   [{"asset_id": section, "quote": "arm length sets the resonance"}],
                   scope_template="wilkinson_power_divider")
    result = supersede(
        store, old["note_id"], "18.1 mm arm puts the resonance at 2.4 GHz, measured.",
        [{"asset_id": table, "quote": "arm_len_mm=18.1"}],
        scope_template="wilkinson_power_divider", scope_band="2.3-2.5", reason="second prototype",
    )
    old_note, new_note = result["old"], result["new"]
    assert old_note["status"] == "superseded" and old_note["superseded_by"] == new_note["note_id"]
    assert old_note["invalid_at"] and old_note["reason"] == "second prototype"
    assert _edges_of(store, old_note["note_id"]) == []  # it no longer takes part in the graph
    assert new_note["status"] == "approved"
    assert _edges_of(store, new_note["note_id"]) == [table]
    assert [item["note_id"] for item in notes_for(store)] == [new_note["note_id"]]
    # Retiring an already retired note is refused, and the successor is verified like any other.
    with pytest.raises(ValueError, match="already superseded"):
        supersede(store, old_note["note_id"], "again", [{"asset_id": table, "quote": "arm_len_mm=18.1"}])
    with pytest.raises(NoteRejected):
        supersede(store, new_note["note_id"], "again", [{"asset_id": table, "quote": "not there"}])


def test_notes_for_scopes_by_template_and_band_and_ranks_by_query(tmp_path) -> None:
    store, (_run, section, _table) = _seed(tmp_path)
    wilkinson = add_note(store, "Wilkinson: widen the arm to pull the resonance down.",
                         [{"asset_id": section, "quote": "arm length sets the resonance"}],
                         scope_template="wilkinson_power_divider", scope_band="2.3-2.5")["note_id"]
    everywhere = add_note(store, "Isolation between the output ports improves with a longer gap.",
                          [{"asset_id": section, "quote": "arm_len_mm = 18.1 was measured"}])["note_id"]
    coupler = add_note(store, "Branchline coupler: even and odd mode velocities must agree.",
                       [{"asset_id": section, "quote": "arm_len_mm = 18.1 was measured"}],
                       scope_template="branchline_coupler")["note_id"]
    five_point = add_note(store, "Wilkinson on Rogers at 5.8 GHz needs a thinner line.",
                          [{"asset_id": section, "quote": "arm_len_mm = 18.1 was measured"}],
                          scope_template="wilkinson_power_divider", scope_band="5.7-5.9")["note_id"]

    # Template scope: matching is tolerant of case and hyphen/underscore spelling.
    asked = {item["note_id"] for item in notes_for(store, template="Wilkinson-Power-Divider")}
    assert asked == {wilkinson, everywhere, five_point}
    assert {item["note_id"] for item in notes_for(store, template="branchline_coupler")} == {coupler, everywhere}
    # No template: everything that takes part.
    assert len(notes_for(store)) == 4

    # Band: the note that names 2.3-2.5 stays, the one about 5.8 GHz goes, bandless notes stay.
    asked = {item["note_id"] for item in notes_for(store, template="wilkinson_power_divider", band=(2.4, 2.45))}
    assert asked == {wilkinson, everywhere}
    asked = {item["note_id"] for item in notes_for(store, template="wilkinson_power_divider", band=(5.8, 5.8))}
    assert asked == {everywhere, five_point}

    # A question is answered with the notes that share its words first, whatever their age.
    ranked = notes_for(store, query="isolation between output ports", limit=2)
    assert ranked[0]["note_id"] == everywhere
    assert len(ranked) == 2
    assert notes_for(store, query="resonance arm", limit=4)[0]["note_id"] == wilkinson
    # Notes that tie on the score keep the order they were learned in.
    assert [item["note_id"] for item in notes_for(store, limit=2)] == [wilkinson, everywhere]
    # limit holds.
    assert len(notes_for(store, limit=3)) == 3


def test_returned_notes_carry_provenance_a_reader_can_check(tmp_path) -> None:
    store, (_run, section, _table) = _seed(tmp_path)
    add_note(store, "The arm length sets the resonance.",
             [{"asset_id": section, "quote": "arm length sets the resonance"}],
             scope_template="wilkinson_power_divider")
    store.upsert_root("r", "lake", "/somewhere", False, {})
    store.conn.execute(
        "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES ('f1', 'r', 'board/notes.md', 'notes.md', 'md', 1, 1, 'ok', 'now') "
        "ON CONFLICT(file_id) DO UPDATE SET root_id = 'r'"
    )
    found = notes_for(store, template="wilkinson_power_divider")[0]
    item = found["evidence"][0]
    assert item["asset_id"] == section and item["quote"] == "arm length sets the resonance"
    assert item["asset"]["kind"] == "section" and item["asset"]["title"] == "notes"
    assert item["asset"]["files"] == [{"root": "lake", "rel_path": "board/notes.md", "name": "notes.md"}]
    # A note whose evidence left the library no longer takes part, so it is not returned.
    store._delete_assets([section])
    assert notes_for(store) == []
    store.close()


def test_parse_band_mixed_units() -> None:
    from design_kb.memory import _parse_band

    assert _parse_band("900 MHz - 2.4 GHz") == pytest.approx((0.9, 2.4))
    assert _parse_band("2.4 GHz to 900 MHz") == pytest.approx((0.9, 2.4))
    assert _parse_band("2300-2500 MHz") == pytest.approx((2.3, 2.5))
    assert _parse_band("500 kHz - 1 MHz") == pytest.approx((0.0005, 0.001))
