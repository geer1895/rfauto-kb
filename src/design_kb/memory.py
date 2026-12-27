"""Design notes held to their evidence: what was learned, and where it was written.

A design note is a claim about how a design behaves, with the evidence for it:
``(asset_id, quote)`` pairs that must quote the recorded assets word for word.
The store keeps the rows; this module is the door in front of them:

1. **Nothing is written that the evidence does not support.** Every quote is
   looked up verbatim in the asset's text or fields (through
   :func:`design_kb.citations.verify_citations`). One quote that does not
   check out and the whole note is refused, with the verification result on
   the exception. A hallucinated rule therefore costs an exception, never a
   search result.
2. **A note takes part only while a person stands behind it and its evidence
   is still there.** A person's note is ``approved`` and takes part at once;
   a model's waits as ``pending_review`` with no links. Approving writes the
   links; approving a note whose evidence has left the library is refused.
   A note a later finding overturns is superseded, not deleted: it stays on
   record and its links are cut.
3. **Readers get the notes that still take part**, scoped to a template and a
   frequency band, ranked against a question, each with its evidence and
   where that evidence sits on disk, so a reader can check it.

The notes never enter the ``assets`` table and are not full-text indexed;
whoever assembles a context pack or a diagnosis asks here.
"""

from __future__ import annotations

import re
from typing import Any

from .citations import verify_citations
from .ids import short_id
from .store import Store, utcnow, utcnow_precise
from .textutil import meaningful, tokenize

EDGE_REL = "supported_by"
EDGE_METHOD = "design note evidence"
_PENDING_SUPERSEDE_PREFIX = "pending_supersede:"


def _note_columns(store: Store) -> set[str]:
    """Return column names present on ``design_notes`` (handles older test schemas gracefully)."""
    return {row[1] for row in store.conn.execute("PRAGMA table_info(design_notes)")}


def _has_table(store: Store, name: str) -> bool:
    return (
        store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _enrich_confidence(note: dict[str, Any]) -> dict[str, Any]:
    """Attach derived ``confidence_state`` and normalized outcome counters to a note dict."""
    out = dict(note)
    validated_count = int(out.get("validated_count") or 0)
    refuted_count = int(out.get("refuted_count") or 0)
    out["validated_count"] = validated_count
    out["refuted_count"] = refuted_count
    if out.get("superseded_by") or out.get("valid_until") or out.get("status") == "superseded":
        state = "superseded"
    elif refuted_count > 0 and refuted_count >= validated_count:
        state = "contested"
    elif validated_count > refuted_count:
        state = "validated"
    else:
        state = "active"
    out["confidence_state"] = state
    return out


def _atomic(store: Store):
    """Context manager ensuring multi-step note/edge updates succeed or roll back atomically."""
    from contextlib import contextmanager

    @contextmanager
    def _guard():
        conn = store.conn
        joined = conn.in_transaction
        if joined:
            conn.execute("SAVEPOINT dkb_memory")
        try:
            yield
            if joined:
                conn.execute("RELEASE SAVEPOINT dkb_memory")
            else:
                conn.commit()
        except BaseException:
            if joined:
                conn.execute("ROLLBACK TO SAVEPOINT dkb_memory")
                conn.execute("RELEASE SAVEPOINT dkb_memory")
            else:
                conn.rollback()
            raise

    return _guard()


class NoteRejected(ValueError):
    """A note was refused: at least one piece of evidence did not check out.

    ``verification`` carries the full result of
    :func:`design_kb.citations.verify_citations`; every item with ``ok``
    false is one reason the note was not written.
    """

    def __init__(self, message: str, *, verification: dict[str, Any]) -> None:
        super().__init__(message)
        self.verification = verification


def _pairs(evidence: list[dict[str, Any]], expected_path: str | None) -> list[dict[str, Any]]:
    """The evidence list as citation claims: one per item, verbatim quotes."""
    claims: list[dict[str, Any]] = []
    for index, item in enumerate(evidence, start=1):
        if not isinstance(item, dict) or not str(item.get("asset_id") or "").strip():
            raise ValueError(f"evidence item {index} needs an asset_id")
        claims.append({
            "asset_id": item["asset_id"],
            "quote": item.get("quote"),
            "expected_path": item.get("expected_path") or expected_path,
        })
    return claims


def _refused(verification: dict[str, Any]) -> NoteRejected:
    """The exception for a failed verification, saying which item failed and why."""
    failed = [item for item in verification["items"] if not item["ok"]]
    first = failed[0]
    where = f" (asset {first['asset_id']})" if first["asset_id"] else ""
    return NoteRejected(
        f"the note was refused: evidence item {first['index']} of "
        f"{verification['total']} failed verification{where}: {first['reason']}",
        verification=verification,
    )


def _edge_rows(note_id: str, asset_ids: list[str]) -> list[tuple[str, str, str, float, str]]:
    return [(f"note:{note_id}", asset_id, EDGE_REL, 1.0, EDGE_METHOD) for asset_id in asset_ids]


_FIDELITY_RANK: dict[str, int] = {
    "fake": 0,
    "surrogate": 1,
    "openems": 2,
    "fem": 3,
    "hfss": 3,
    "cst": 3,
    "ads": 3,
    "sonnet": 3,
    "em": 3,
    "measured": 4,
    "vna": 4,
}
_TIER_ALIASES: dict[str, str] = {
    "measurement": "measured",
    "bench": "measured",
    "lab": "measured",
    "vna_measurement": "vna",
    "open_ems": "openems",
    "synthetic": "fake",
    "mock": "fake",
    "dummy": "fake",
}


def _normalize_fidelity_tier(tier: str | None) -> str:
    raw = str(tier or "").strip().lower()
    if not raw:
        return ""
    if raw in _FIDELITY_RANK:
        return raw
    if raw in _TIER_ALIASES:
        return _TIER_ALIASES[raw]
    best_tier = ""
    best_rank = -1
    for tok in re.split(r"[^a-z0-9]+", raw):
        if not tok:
            continue
        cand = _TIER_ALIASES.get(tok, tok)
        if cand in _FIDELITY_RANK and _FIDELITY_RANK[cand] > best_rank:
            best_tier = cand
            best_rank = _FIDELITY_RANK[cand]
    return best_tier


def _infer_fidelity_tier(store: Store, asset_ids: list[str]) -> str:
    """Infer the highest fidelity tier supported by linked evidence assets."""
    best_tier = ""
    best_rank = -1

    def _consider(raw: Any) -> None:
        nonlocal best_tier, best_rank
        tier = _normalize_fidelity_tier(str(raw or ""))
        rank = _FIDELITY_RANK.get(tier, -1)
        if tier and rank > best_rank:
            best_tier = tier
            best_rank = rank

    for asset_id in asset_ids:
        asset = store.get_asset(asset_id)
        if asset is None:
            continue
        fields = asset.get("fields") if isinstance(asset.get("fields"), dict) else {}
        for key in ("fidelity_tier", "solver", "channel"):
            if fields.get(key):
                _consider(fields.get(key))
        kind = str(asset.get("kind") or "").strip().lower()
        if kind in ("measurement", "vna_measurement", "measured"):
            _consider("measured")
        for fmeta in asset.get("files") or []:
            if isinstance(fmeta, dict) and fmeta.get("rel_path"):
                _consider(fmeta["rel_path"])
    return best_tier


def add_note(
    store: Store,
    claim: str,
    evidence: list[dict[str, Any]],
    *,
    scope_template: str = "",
    scope_band: str = "",
    origin: str = "person",
    model: str = "",
    expected_path: str | None = None,
    valid_from: str | None = None,
    event_time: str | None = None,
    fidelity_tier: str = "",
) -> dict[str, Any]:
    """Verify the evidence, then record the note and, for a person's note, its links.

    ``evidence`` is a list of ``{"asset_id", "quote"}`` items; every quote is
    checked verbatim against its asset's text or structured fields, and every
    item may carry its own ``expected_path``. If any item fails, nothing is
    written and :class:`NoteRejected` is raised with the verification result.

    A person's note (``origin="person"``) stands as approved and takes part at
    once: its ``supported_by`` edges are written. A model's note waits as
    ``pending_review`` with no edges until :func:`approve_note` is called on it.

    Returns the note as the store records it (with its ``evidence`` list and
    derived ``confidence_state``).
    """
    claims = _pairs(evidence, expected_path)
    if not claims:
        raise ValueError("a note needs evidence")
    verification = verify_citations(store, claims)
    if verification["failed"]:
        raise _refused(verification)
    pairs = [(str(item["asset_id"]), str(item.get("quote") or "")) for item in evidence]
    asset_ids = [asset_id for asset_id, _quote in pairs]
    resolved_tier = str(fidelity_tier or "").strip().lower()
    if not resolved_tier:
        resolved_tier = _infer_fidelity_tier(store, asset_ids)
    cols = _note_columns(store)
    with _atomic(store):
        note_id = store.add_note(
            claim, pairs, scope_template=scope_template, scope_band=scope_band,
            origin=origin, model=model,
        )
        updates: list[str] = []
        params: list[Any] = []
        if "valid_from" in cols:
            updates.append("valid_from = COALESCE(?, valid_at)")
            params.append(valid_from)
        if "event_time" in cols:
            if event_time is not None:
                updates.append("event_time = ?")
                params.append(event_time)
            else:
                fallback_col = "valid_from" if "valid_from" in cols else "created_at"
                updates.append(f"event_time = COALESCE(?, {fallback_col}, created_at)")
                params.append(valid_from)
        if "fidelity_tier" in cols:
            updates.append("fidelity_tier = ?")
            params.append(resolved_tier)
        if updates:
            params.append(note_id)
            store.conn.execute(
                f"UPDATE design_notes SET {', '.join(updates)} WHERE note_id = ?",
                params,
            )
        if origin == "person":
            store.set_edges(_edge_rows(note_id, asset_ids))
    return _enrich_confidence(store.get_note(note_id))  # type: ignore[arg-type]


def _extract_pending_supersede(reason: str) -> str | None:
    if not reason or not reason.startswith(_PENDING_SUPERSEDE_PREFIX):
        return None
    tail = reason[len(_PENDING_SUPERSEDE_PREFIX):]
    return tail.split("|", 1)[0].strip() or None


def approve_note(store: Store, note_id: str, *, reason: str = "") -> dict[str, Any]:
    """Let a note take part: mark it approved and write its evidence links.

    Refused when the note is unknown, already retired, or when any asset it
    cites has left the library: an approval is a person standing behind the
    evidence, and that evidence has to be there to stand behind. If this note
    was queued by a model to supersede an approved human note, the old note is
    retired atomically here upon human approval.
    """
    note = _note(store, note_id)
    if note["status"] == "superseded":
        raise ValueError(
            f"note {note_id} was superseded by {note['superseded_by']} and cannot be approved again"
        )
    if note["status"] == "approved":
        return note  # already taking part; the edges are already written
    if note["evidence_missing"]:
        raise ValueError(
            f"cannot approve note {note_id}: its evidence has left the library: "
            f"{', '.join(note['evidence_missing'])}"
        )
    replaces_id = _extract_pending_supersede(str(note.get("reason") or ""))
    with _atomic(store):
        store.set_note_status(note_id, "approved", reason)
        store.set_edges(_edge_rows(note_id, [item["asset_id"] for item in note["evidence"]]))
        if replaces_id:
            old = store.get_note(replaces_id)
            if old is not None and old["status"] != "superseded":
                store.supersede_note(replaces_id, note_id, reason or f"superseded by approved note {note_id}")
                if "valid_until" in _note_columns(store):
                    store.conn.execute(
                        "UPDATE design_notes SET valid_until = COALESCE(valid_until, invalid_at) WHERE note_id = ?",
                        (replaces_id,),
                    )
                store.clear_edges([f"note:{replaces_id}"])
    return _enrich_confidence(store.get_note(note_id))  # type: ignore[arg-type]


def reject_note(store: Store, note_id: str, *, reason: str = "") -> dict[str, Any]:
    """Turn a note down: it stays on record but takes no part, and keeps no links."""
    note = _note(store, note_id)
    if note["status"] == "superseded":
        raise ValueError(f"note {note_id} was superseded by {note['superseded_by']} and cannot be rejected")
    with _atomic(store):
        store.set_note_status(note_id, "rejected", reason)
        store.clear_edges([f"note:{note_id}"])
    return _enrich_confidence(store.get_note(note_id))  # type: ignore[arg-type]


def supersede(
    store: Store,
    old_note_id: str,
    claim: str,
    evidence: list[dict[str, Any]],
    **scope: Any,
) -> dict[str, Any]:
    """Record what replaced a note, and retire the old one.

    The successor goes through the same verification as :func:`add_note`. If a
    model proposes superseding an approved human note, the successor is queued
    as ``pending_review`` and the old note stays active until a person calls
    :func:`approve_note`. Otherwise the old note is marked superseded and its
    edges are cut atomically.
    """
    old = _note(store, old_note_id)
    if old["status"] == "superseded":
        raise ValueError(
            f"note {old_note_id} is already superseded by {old['superseded_by']}"
        )
    reason = str(scope.pop("reason", "") or "")
    origin = str(scope.get("origin") or "person")
    defer_retire = origin == "model" and old["status"] == "approved" and old["origin"] == "person"
    if defer_retire:
        claims = _pairs(evidence, scope.get("expected_path"))
        if not claims:
            raise ValueError("a note needs evidence")
        verification = verify_citations(store, claims)
        if verification["failed"]:
            raise _refused(verification)
        pairs = [(str(item["asset_id"]), str(item.get("quote") or "")) for item in evidence]
        pending_reason = f"{_PENDING_SUPERSEDE_PREFIX}{old_note_id}" + (f" | {reason}" if reason else "")
        asset_ids = [asset_id for asset_id, _quote in pairs]
        resolved_tier = str(scope.get("fidelity_tier") or "").strip().lower()
        if not resolved_tier:
            resolved_tier = _infer_fidelity_tier(store, asset_ids)
        cols = _note_columns(store)
        with _atomic(store):
            new_id = store.add_note(
                claim,
                pairs,
                scope_template=str(scope.get("scope_template") or ""),
                scope_band=str(scope.get("scope_band") or ""),
                origin="model",
                model=str(scope.get("model") or ""),
                reason=pending_reason,
            )
            updates: list[str] = []
            params: list[Any] = []
            if "valid_from" in cols and scope.get("valid_from") is not None:
                updates.append("valid_from = ?")
                params.append(scope.get("valid_from"))
            if "event_time" in cols:
                ev_time = scope.get("event_time")
                if ev_time is not None:
                    updates.append("event_time = ?")
                    params.append(ev_time)
                else:
                    fallback_col = "valid_from" if "valid_from" in cols else "created_at"
                    updates.append(f"event_time = COALESCE(?, {fallback_col}, created_at)")
                    params.append(scope.get("valid_from"))
            if "fidelity_tier" in cols:
                updates.append("fidelity_tier = ?")
                params.append(resolved_tier)
            if updates:
                params.append(new_id)
                store.conn.execute(
                    f"UPDATE design_notes SET {', '.join(updates)} WHERE note_id = ?",
                    params,
                )
        return {
            "old": _enrich_confidence(store.get_note(old_note_id)),  # type: ignore[arg-type]
            "new": _enrich_confidence(store.get_note(new_id)),  # type: ignore[arg-type]
            "pending_supersede": True,
        }
    with _atomic(store):
        new = add_note(store, claim, evidence, **scope)
        if not store.supersede_note(old_note_id, new["note_id"], reason):
            raise ValueError(f"could not retire note {old_note_id}")
        if "valid_until" in _note_columns(store):
            store.conn.execute(
                "UPDATE design_notes SET valid_until = COALESCE(valid_until, invalid_at) WHERE note_id = ?",
                (old_note_id,),
            )
        store.clear_edges([f"note:{old_note_id}"])
    return {
        "old": _enrich_confidence(store.get_note(old_note_id)),  # type: ignore[arg-type]
        "new": _enrich_confidence(store.get_note(new["note_id"])),  # type: ignore[arg-type]
    }


def supersede_note(
    store: Store,
    old_note_id: str,
    new_note_id: str,
    *,
    reason: str = "",
) -> dict[str, Any]:
    """Retire ``old_note_id`` in favour of an existing ``new_note_id``.

    Sets ``superseded_by`` and ``valid_until`` (plus ``invalid_at`` and
    ``status='superseded'``) on the old note and cuts its graph edges.
    """
    if old_note_id == new_note_id:
        raise ValueError("a note cannot supersede itself")
    old = _note(store, old_note_id)
    _note(store, new_note_id)
    if old["status"] == "superseded":
        raise ValueError(
            f"note {old_note_id} is already superseded by {old['superseded_by']}"
        )
    now = utcnow()
    cols = _note_columns(store)
    with _atomic(store):
        if not store.supersede_note(old_note_id, new_note_id, reason):
            raise ValueError(f"could not retire note {old_note_id}")
        updates: list[str] = []
        params: list[Any] = []
        if "valid_until" in cols:
            updates.append("valid_until = ?")
            params.append(now)
        if "superseded_by" in cols:
            updates.append("superseded_by = ?")
            params.append(new_note_id)
        if updates:
            params.append(old_note_id)
            store.conn.execute(
                f"UPDATE design_notes SET {', '.join(updates)} WHERE note_id = ?",
                params,
            )
        store.clear_edges([f"note:{old_note_id}"])
    return _enrich_confidence(store.get_note(old_note_id))  # type: ignore[arg-type]


def record_note_outcome(
    store: Store,
    note_id: str,
    *,
    validated: bool,
    run_id: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """Record a validation or refutation outcome against a design note.

    Updates ``validated_count`` / ``refuted_count`` on ``design_notes`` (when
    present on the schema) and writes a durable ``outcome_receipts`` row so
    evidence history survives full graph rebuilds.
    """
    note = _note(store, note_id)
    cols = _note_columns(store)
    outcome = "validated_by" if validated else "refuted_by"
    src_id = f"note:{note_id}"
    dst_id = f"run:{run_id}" if run_id else src_id
    if run_id:
        row = store.conn.execute(
            "SELECT asset_id FROM assets WHERE kind = 'design_run' "
            "AND json_extract(fields_json, '$.run_id') = ? LIMIT 1",
            (run_id,),
        ).fetchone()
        if row is not None:
            dst_id = str(row[0])
    new_count = (
        int(note.get("validated_count") or 0) + 1
        if validated
        else int(note.get("refuted_count") or 0) + 1
    )
    receipt_id: str | None = None
    with _atomic(store):
        col = "validated_count" if validated else "refuted_count"
        if col in cols:
            store.conn.execute(
                f"UPDATE design_notes SET {col} = COALESCE({col}, 0) + 1, updated_at = ? WHERE note_id = ?",
                (utcnow(), note_id),
            )
        if _has_table(store, "outcome_receipts"):
            rid = (
                short_id("receipt", src_id, dst_id, outcome, run_id)
                if run_id
                else short_id("receipt", src_id, dst_id, outcome, utcnow_precise(), str(new_count))
            )
            receipt_id = store.record_outcome_receipt(
                src_id,
                dst_id,
                outcome,
                run_id=run_id,
                notes=notes,
                receipt_id=rid,
            )
            store.set_edges([(src_id, dst_id, outcome, 1.0, "outcome_receipts")])
    refreshed = _enrich_confidence(store.get_note(note_id))  # type: ignore[arg-type]
    if receipt_id is not None:
        refreshed["receipt_id"] = receipt_id
    return refreshed


def record_note_from_model(
    store: Store,
    claim: str,
    evidence: list[dict[str, Any]],
    *,
    scope_template: str = "",
    scope_band: str = "",
    model: str = "",
    expected_path: str | None = None,
) -> dict[str, Any]:
    """Record a note a model stated: verified, then held for a person to approve."""
    return add_note(
        store, claim, evidence,
        scope_template=scope_template, scope_band=scope_band,
        origin="model", model=model, expected_path=expected_path,
    )


def notes_for(
    store: Store,
    *,
    template: str | None = None,
    band: tuple[float, float] | None = None,
    query: str | None = None,
    limit: int = 6,
    include_nda: bool = False,
) -> list[dict[str, Any]]:
    """The approved notes that still take part, scoped and ranked for one question.

    Only approved, non-superseded notes whose evidence is all still in the
    library are returned. ``template`` keeps the notes that apply to it: a
    note without a scope applies everywhere, a note with a scope applies when
    its template name matches after lowering and reducing every run of
    non-alphanumeric characters to nothing (``Wilkinson-Power`` and
    ``wilkinson_power_divider`` then match), or when one reduced name starts
    the other. ``band`` is a ``(low, high)`` GHz range; a note whose
    ``scope_band`` overlaps it is kept, and a note without a band is always
    kept. ``scope_band`` is read as ``low-high`` with an optional ``GHz``
    suffix (``"2.3-2.5"``, ``"2.3-2.5 GHz"``, ``"2.4"`` for a single point);
    anything else is treated as no band. With ``query``, notes are ranked by
    the words the query shares with the claim, best first; without it, oldest
    first. Every returned note carries its evidence with provenance (asset
    kind, title, files) so a reader can check it.
    """
    blocked_notes: set[str] = set()
    if not include_nda:
        from .nda import nda_asset_ids, nda_note_ids

        blocked_notes = nda_note_ids(store, nda_asset_ids(store))
    kept: list[tuple[float, dict[str, Any]]] = []
    wanted = _normalize_tpl(template) if template else None
    words = _words(query)
    for note in store.list_notes(status="approved", retired=False, limit=100_000):
        if note["evidence_missing"]:
            continue
        if str(note.get("note_id") or "") in blocked_notes:
            continue
        if wanted and not _scope_matches(note["scope_template"], wanted):
            continue
        if band is not None:
            note_band = _parse_band(note["scope_band"])
            if note_band is not None and not _bands_overlap(note_band, band):
                continue
        score = _word_overlap(words, note["claim"]) if words else 0.0
        kept.append((score, _with_provenance(store, note)))
    # A stable sort on the score only: notes that tie keep the order the store
    # gave them (oldest first), so equal scores read in the order they were learned.
    kept.sort(key=lambda item: -item[0])
    return [note for _score, note in kept[: max(1, int(limit))]]


# --------------------------------------------------------------------- helpers
def _note(store: Store, note_id: str) -> dict[str, Any]:
    note = store.get_note(note_id)
    if note is None:
        raise ValueError(f"no such note: {note_id}")
    return note


def _normalize_tpl(name: str) -> str:
    """Template names to one form: lower case, every run of non-word characters gone."""
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _scope_matches(scope_template: str, wanted: str) -> bool:
    """A note with no scope applies everywhere; otherwise the names must agree."""
    scope = _normalize_tpl(scope_template)
    if not scope:
        return True
    return scope == wanted or scope.startswith(wanted) or wanted.startswith(scope)


_BAND_UNIT_SCALE = {"khz": 1e-6, "mhz": 1e-3, "ghz": 1.0}
_BAND_ITEM = re.compile(r"(\d+(?:\.\d+)?)\s*(khz|mhz|ghz)?", re.IGNORECASE)


def _parse_band(text: str) -> tuple[float, float] | None:
    """``"2.3-2.5 GHz"`` -> ``(2.3, 2.5)``; handles mixed units like ``"900 MHz - 2.4 GHz"``."""
    cleaned = str(text or "").lower().replace("–", "-").replace("—", "-").strip()
    if not cleaned:
        return None
    parts = re.split(r"\s*(?:-|to)\s*", cleaned)
    parsed: list[tuple[float, str | None]] = []
    for part in parts:
        match = _BAND_ITEM.search(part.strip())
        if match:
            parsed.append((float(match.group(1)), match.group(2).lower() if match.group(2) else None))
    if not parsed:
        return None
    if len(parsed) == 1:
        val, unit = parsed[0]
        scale = _BAND_UNIT_SCALE.get(unit or "ghz", 1.0)
        ghz = val * scale
        return ghz, ghz
    (v1, u1), (v2, u2) = parsed[0], parsed[1]
    fallback_unit = u2 or u1 or "ghz"
    g1 = v1 * _BAND_UNIT_SCALE.get(u1 or fallback_unit, 1.0)
    g2 = v2 * _BAND_UNIT_SCALE.get(u2 or fallback_unit, 1.0)
    return (g1, g2) if g1 <= g2 else (g2, g1)


def _bands_overlap(one: tuple[float, float], other: tuple[float, float]) -> bool:
    return one[0] <= other[1] and one[1] >= other[0]


def _words(text: str | None) -> set[str]:
    if not text:
        return set()
    toks = tokenize(str(text))
    return set(meaningful(toks) or toks)


def _word_overlap(query_words: set[str], claim: str) -> int:
    return len(query_words & _words(claim))


def _with_provenance(store: Store, note: dict[str, Any]) -> dict[str, Any]:
    """Attach to each evidence item the asset it quotes, so a reader can check it."""
    out = _enrich_confidence(note)
    out["evidence"] = []
    for item in note["evidence"]:
        enriched = dict(item)
        asset = store.get_asset(item["asset_id"])
        if asset is not None:
            enriched["asset"] = {
                "kind": asset["kind"],
                "title": asset["title"],
                "files": asset.get("files") or [],
            }
        out["evidence"].append(enriched)
    return out
