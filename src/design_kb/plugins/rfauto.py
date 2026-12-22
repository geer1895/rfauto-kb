"""Zero-coupling RFAuto family SPI plugin adapters (pure duck typing, zero rfauto imports).

Entry points exported via ``pyproject.toml``:
- ``rfauto.hooks``           -> ``rfauto_kb_hook`` (pre-instantiated stateless singleton)
- ``rfauto.candidate_gates`` -> ``rfauto_kb_gate`` (pre-instantiated stateless singleton)
- ``rfauto.priors``          -> ``rfauto_kb_prior`` (pre-instantiated stateless singleton)

Never silently creates ``~/.design-kb``; operates only when an existing library is
explicitly configured via ``payload["dkb_home"]`` or the ``DKB_HOME`` environment variable.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import HOME_ENV, LibraryConfig
from ..contracts import AssetDraft, Level
from ..store import Store

_RECEIPT_REL_VALID = "validated_by"
_RECEIPT_REL_REFUTED = "refuted_by"


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, (bool, str, bytes)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _resolve_template(data: Mapping[str, Any], *, include_family: bool = False) -> str:
    raw = data.get("template") or data.get("template_family")
    if not raw and include_family:
        raw = data.get("family")
    if not raw:
        raw = data.get("model_type")
    return str(raw or "").strip()


def _resolve_library_home(payload: Mapping[str, Any] | None = None) -> Path | None:
    raw = None
    if payload is not None:
        raw = payload.get("dkb_home") or payload.get("library_home")
    if not raw:
        raw = os.environ.get(HOME_ENV)
    if not raw:
        return None
    home = Path(str(raw)).expanduser()
    if not (home / "dkb.sqlite3").is_file():
        return None
    return home


def _open_readonly_store(db_path: Path) -> Store:
    """Open an existing SQLite library strictly read-only without WAL pragma or migration."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level="DEFERRED", timeout=30)
    return Store(conn)


def _record_outcome_receipt(store: Store, receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Attach a prior validation/refutation receipt edge to ``asset_edges``."""
    prior_id = str(receipt.get("prior_asset_id") or receipt.get("source_asset_id") or "").strip()
    outcome_id = str(receipt.get("outcome_asset_id") or receipt.get("run_id") or "").strip()
    if not prior_id or not outcome_id:
        return {"recorded": False, "reason": "missing_ids"}
    raw_verdict = receipt.get("validated")
    if isinstance(raw_verdict, bool):
        rel = _RECEIPT_REL_VALID if raw_verdict else _RECEIPT_REL_REFUTED
    else:
        status = str(receipt.get("verdict") or receipt.get("status") or "").strip().lower()
        if status in ("pass", "validated", "confirmed", "ok"):
            rel = _RECEIPT_REL_VALID
        elif status in ("fail", "refuted", "rejected"):
            rel = _RECEIPT_REL_REFUTED
        else:
            return {"recorded": False, "reason": "ambiguous_verdict"}
    method = str(receipt.get("method") or "rfauto_outcome_receipt")
    weight = float(receipt.get("weight", 1.0))
    run_id = str(receipt.get("run_id") or "")
    notes = str(receipt.get("notes") or "")
    receipt_id = store.record_outcome_receipt(
        prior_id, outcome_id, rel, run_id=run_id, notes=notes
    )
    store.set_edges([(prior_id, outcome_id, rel, weight, method)])
    store.commit()
    return {
        "recorded": True,
        "receipt_id": receipt_id,
        "src_id": prior_id,
        "dst_id": outcome_id,
        "rel": rel,
    }


class RfAutoKbHook:
    """Stateless ``rfauto.hooks`` plugin implementing ``on_event(event, payload)``."""

    name: str = "kb"

    def on_event(self, event: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        ev = str(event or "")
        data: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
        home = _resolve_library_home(data)
        if home is None:
            return {"event": ev, "ok": True, "skipped": True, "reason": "no_library_configured"}

        if ev in ("pre_solve", "spec_preflight"):
            return self._handle_pre_solve(home, ev, data)
        if ev in ("post_solve", "run_completed", "touchstone_exported"):
            return self._handle_post_solve(home, ev, data)
        if ev == "calibration_profile_recorded":
            return self._handle_calibration_profile(home, ev, data)
        return {"event": ev, "ok": True, "skipped": True, "reason": "unhandled_event"}

    def _handle_calibration_profile(
        self, home: Path, event: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        profile = payload.get("calibration_profile")
        if not isinstance(profile, Mapping):
            return {"event": event, "ok": True, "skipped": True, "reason": "missing_calibration_profile"}
        profile_id = str(profile.get("profile_id") or "").strip() or "cal_profile"
        profile_version = str(profile.get("profile_version") or "1.0.0").strip()
        substrate_name = str(profile.get("substrate_name") or "").strip()
        fields: dict[str, Any] = dict(profile)
        fields.update({
            "profile_id": profile_id,
            "profile_version": profile_version,
            "substrate_name": substrate_name,
            "er_nominal": profile.get("er_nominal"),
            "tan_delta_nominal": profile.get("tan_delta_nominal"),
            "roughness_rq_um": profile.get("roughness_rq_um"),
            "etch_bias_um": profile.get("etch_bias_um"),
            "derived": True,
            "not_a_solver_result": True,
        })
        canonical = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", profile_id).strip("_") or "cal_profile"
        safe_ver = re.sub(r"[^A-Za-z0-9._-]+", "_", profile_version).strip("_") or "1.0.0"
        rel_path = f"calibration_profiles/{safe_id}_v{safe_ver}.json"
        file_key = f"calprof:{safe_id}:{safe_ver}"
        now = datetime.now(UTC).isoformat()

        store = Store.open(home / "dkb.sqlite3")
        try:
            store.conn.execute(
                "INSERT OR IGNORE INTO roots (id, name, path, nda, options_json, added_at) "
                "VALUES ('__calibration__', '__calibration__', 'virtual://calibration', 0, '{}', ?)",
                (now,),
            )
            store.conn.execute(
                """
                INSERT INTO files (
                    file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256,
                    container, depth, connector_id, connector_version, level, status, n_assets,
                    scanned_at, extracted_at
                ) VALUES (?, '__calibration__', ?, ?, 'json', ?, 0, ?, NULL, 0, 'rfauto_spi', '1', 1, 'ok', 1, ?, ?)
                ON CONFLICT(root_id, rel_path) DO UPDATE SET
                    content_sha256 = excluded.content_sha256,
                    size = excluded.size,
                    extracted_at = excluded.extracted_at
                """,
                (file_key, rel_path, Path(rel_path).name, len(canonical.encode("utf-8")), sha, now, now),
            )
            draft = AssetDraft(
                kind="calibration_profile",
                title=f"Calibration profile {profile_id} v{profile_version}" + (f" ({substrate_name})" if substrate_name else ""),
                locator=f"{profile_id}@{profile_version}",
                text=f"calibration_profile {profile_id} v{profile_version} {substrate_name}".strip(),
                fields=fields,
                tags=["calibration_profile", *(t for t in (substrate_name.lower(),) if t)],
                level=Level.PARSED,
                method="rfauto_spi",
            )
            aid = store.add_asset(
                file_key,
                draft,
                connector_id="rfauto_spi",
                connector_version="1",
                content_sha256=sha,
            )
            store.commit()
            return {
                "event": event,
                "ok": True,
                "skipped": False,
                "stored": True,
                "asset_id": aid,
                "profile_id": profile_id,
                "profile_version": profile_version,
            }
        finally:
            store.close()

    def _handle_pre_solve(
        self, home: Path, event: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        template = _resolve_template(payload)
        band = str(payload.get("band") or "").strip()
        substrate = str(payload.get("substrate") or "").strip()
        limit = int(payload.get("limit") or 10)
        store = _open_readonly_store(home / "dkb.sqlite3")
        try:
            facets = store.query_facets(
                template=template or None,
                band=band or None,
                substrate=substrate or None,
                feasible=True,
                exclude_unverified=True,
                limit=max(1, min(limit, 50)),
            )
            notes = store.list_notes(
                status="approved",
                scope_template=template or None,
                limit=max(1, min(limit, 20)),
            )
            return {
                "event": event,
                "ok": True,
                "skipped": False,
                "template": template,
                "band": band,
                "substrate": substrate,
                "n_feasible_facets": len(facets),
                "feasible_samples": [
                    {
                        "asset_id": f["asset_id"],
                        "kind": f["kind"],
                        "cost": f["cost"],
                        "s11_max_db": f["s11_max_db"],
                        "s21_min_db": f["s21_min_db"],
                        "fidelity_tier": f["fidelity_tier"],
                    }
                    for f in facets
                ],
                "approved_notes": [
                    {"note_id": n["note_id"], "claim": n["claim"], "scope_band": n["scope_band"]}
                    for n in notes
                ],
            }
        finally:
            store.close()

    def _handle_post_solve(
        self, home: Path, event: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"event": event, "ok": True, "skipped": False}
        store = Store.open(home / "dkb.sqlite3")
        try:
            receipt = payload.get("outcome_receipt") or payload.get("prior_outcome")
            if isinstance(receipt, Mapping):
                enriched_receipt: Mapping[str, Any] = receipt
                causal_receipt = payload.get("causal_receipt")
                if isinstance(causal_receipt, Mapping) and not str(receipt.get("notes") or "").strip():
                    causal_blob = dict(causal_receipt)
                    if (
                        not causal_blob.get("template")
                        and not causal_blob.get("template_family")
                        and payload.get("template")
                    ):
                        causal_blob["template"] = payload["template"]
                    enriched_dict = dict(receipt)
                    enriched_dict["notes"] = json.dumps(causal_blob, ensure_ascii=False)
                    enriched_receipt = enriched_dict
                result["outcome_receipt"] = _record_outcome_receipt(store, enriched_receipt)

            if payload.get("ingest") is True:
                root_name = str(payload.get("root") or "").strip()
                rel_path = str(payload.get("rel_path") or "").strip()
                if root_name and rel_path:
                    from ..on_demand import read_file

                    config = LibraryConfig.load(home)
                    result["ingested"] = read_file(
                        store,
                        config,
                        root_name,
                        rel_path,
                        force=bool(payload.get("force", False)),
                        allow_aedt=False,
                        guard=False,
                    )
                else:
                    result["ingested"] = {"skipped": True, "reason": "missing_root_or_rel_path"}
            elif "outcome_receipt" not in result:
                result["skipped"] = True
                result["reason"] = "no_action_requested"
            return result
        finally:
            store.close()


class RfAutoKbGate:
    """Stateless ``rfauto.candidate_gates`` plugin returning strictly ``bool`` values."""

    name: str = "rfauto_kb"

    def check(self, candidate: Mapping[str, Any] | None = None) -> dict[str, bool]:
        data: Mapping[str, Any] = candidate if isinstance(candidate, Mapping) else {}
        home = _resolve_library_home(data)
        if home is None:
            return {"rfauto_kb_applicable": True}

        contract_flag = data.get("physics_verified")
        if contract_flag is None:
            audit = data.get("contract_audit")
            if isinstance(audit, Mapping):
                contract_flag = audit.get("physics_verified")
        is_bool_like = isinstance(contract_flag, bool) or type(contract_flag).__name__ == "bool_"
        if is_bool_like and not bool(contract_flag):
            return {
                "rfauto_kb_applicable": True,
                "rfauto_kb_physics_verified": False,
            }

        template = _resolve_template(data)
        if not template:
            return {"rfauto_kb_applicable": True}

        store = _open_readonly_store(home / "dkb.sqlite3")
        try:
            known_good = store.query_facets(
                template=template,
                feasible=True,
                exclude_unverified=True,
                limit=1,
            )
            if known_good:
                return {
                    "rfauto_kb_applicable": True,
                    "rfauto_kb_has_prior": True,
                }
            if bool(data.get("require_kb_prior", False)):
                return {
                    "rfauto_kb_applicable": True,
                    "rfauto_kb_has_prior": False,
                }
            return {
                "rfauto_kb_applicable": True,
                "rfauto_kb_cold_start_allowed": True,
            }
        finally:
            store.close()

    __call__ = check


class RfAutoKbPrior:
    """Stateless ``rfauto.priors`` plugin backed strictly by read-only ``build_prior_spec``."""

    name: str = "rfauto-kb"

    def query_priors(self, query: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data: Mapping[str, Any] = query if isinstance(query, Mapping) else {}
        home = _resolve_library_home(data)
        if home is None:
            return {
                "recorded_bounds": {},
                "diverse_seeds": [],
                "pibo_prior_density": None,
                "derived": True,
                "not_a_solver_result": True,
                "skipped": True,
                "reason": "no_library_configured",
            }
        template = _resolve_template(data, include_family=True)
        if not template:
            return {
                "recorded_bounds": {},
                "diverse_seeds": [],
                "pibo_prior_density": None,
                "derived": True,
                "not_a_solver_result": True,
                "skipped": True,
                "reason": "missing_template",
            }

        kwargs: dict[str, Any] = {
            "include_unverified": bool(data.get("include_unverified", False)),
        }
        target_bounds = data.get("target_bounds")
        if isinstance(target_bounds, Mapping) and target_bounds:
            kwargs["target_bounds"] = dict(target_bounds)
        band_ghz = data.get("band_ghz")
        if (
            isinstance(band_ghz, (list, tuple))
            and len(band_ghz) == 2
            and _is_finite_number(band_ghz[0])
            and _is_finite_number(band_ghz[1])
        ):
            kwargs["band_ghz"] = [float(band_ghz[0]), float(band_ghz[1])]
        f0_ghz = data.get("f0_ghz")
        if _is_finite_number(f0_ghz):
            kwargs["f0_ghz"] = float(f0_ghz)
        substrate = data.get("substrate")
        if isinstance(substrate, str) and substrate.strip():
            kwargs["substrate"] = substrate.strip()
        fidelity = data.get("fidelity")
        if isinstance(fidelity, str) and fidelity.strip():
            kwargs["fidelity"] = fidelity.strip()
        if "allow_fake" in data:
            kwargs["allow_fake"] = bool(data.get("allow_fake"))
        top_k = data.get("top_k")
        if _is_finite_number(top_k) and int(top_k) >= 1:
            kwargs["top_k"] = int(top_k)
        n_seeds = data.get("n_diverse_seeds")
        if _is_finite_number(n_seeds) and int(n_seeds) >= 0:
            kwargs["n_diverse_seeds"] = int(n_seeds)

        from ..prior_export import build_prior_spec

        store = _open_readonly_store(home / "dkb.sqlite3")
        try:
            spec = build_prior_spec(store, template, **kwargs)
            recorded_bounds: dict[str, dict[str, Any]] = {}
            raw_space = spec.get("optuna_search_space")
            if isinstance(raw_space, Mapping):
                for name, span in raw_space.items():
                    if not isinstance(span, Mapping):
                        continue
                    lo_raw, hi_raw = span.get("low"), span.get("high")
                    if not (_is_finite_number(lo_raw) and _is_finite_number(hi_raw)):
                        continue
                    lo, hi = float(lo_raw), float(hi_raw)
                    if lo < hi:
                        recorded_bounds[str(name)] = {"low": lo, "high": hi, "log": False}

            diverse_seeds: list[dict[str, float]] = []
            for item in spec.get("diverse_seeds") or ():
                params = item.get("params") if isinstance(item, Mapping) else None
                if not isinstance(params, Mapping):
                    continue
                flat: dict[str, float] = {
                    str(k): float(v) for k, v in params.items() if _is_finite_number(v)
                }
                if flat:
                    diverse_seeds.append(flat)

            cross_band_projected = False
            pi_summary: dict[str, Any] | None = None
            citations = list(spec.get("citations") or [])
            fallback_flag = bool(spec.get("fallback", False))

            # Cold-start fallback: when exact band/substrate has no recorded bounds,
            # project isomorphic analogs via dispersive Buckingham-Pi (Hammerstad-Jensen + Kirschning-Jansen).
            if not recorded_bounds and (
                "f0_ghz" in kwargs or "band_ghz" in kwargs
            ):
                from ..dimensionless import (
                    resolve_substrate_constants,
                    search_buckingham_pi_analogs,
                )

                target_f0 = kwargs.get("f0_ghz")
                if target_f0 is None and "band_ghz" in kwargs:
                    bg = kwargs["band_ghz"]
                    target_f0 = 0.5 * (bg[0] + bg[1])
                raw_er = data.get("er") if _is_finite_number(data.get("er")) else None
                raw_h = data.get("h_mm") if _is_finite_number(data.get("h_mm")) else None
                target_er, target_h, _sub_src = resolve_substrate_constants(
                    kwargs.get("substrate"),
                    er=float(raw_er) if raw_er is not None else None,
                    h_mm=float(raw_h) if raw_h is not None else None,
                )
                if target_f0 is not None and target_er is not None:
                    pi_res = search_buckingham_pi_analogs(
                        store,
                        template=template,
                        target_f0_ghz=float(target_f0),
                        target_er=float(target_er),
                        target_h_mm=target_h,
                        top_k=int(kwargs.get("top_k", 10)),
                        allow_fake=bool(kwargs.get("allow_fake", False)),
                    )
                    if pi_res["projected_starting_ranges"]:
                        cross_band_projected = True
                        fallback_flag = True
                        citations = list(pi_res["citations"])
                        pi_summary = {
                            "derived_method": pi_res["derived_method"],
                            "query": pi_res["query"],
                            "returned_count": pi_res["returned_count"],
                        }
                        for pname, span in pi_res["projected_starting_ranges"].items():
                            lo = float(span["min_mm"])
                            hi = float(span["max_mm"])
                            if lo >= hi:
                                mid = float(span["median_mm"])
                                lo, hi = mid * 0.85, mid * 1.15
                            if lo < hi:
                                recorded_bounds[pname] = {
                                    "low": round(lo, 6),
                                    "high": round(hi, 6),
                                    "log": False,
                                    "cross_band_projected": True,
                                }
                        for analog in pi_res["analogs"][: max(1, int(kwargs.get("n_diverse_seeds", 3)))]:
                            proj_seed = {
                                pk: float(pinfo["value_mm"])
                                for pk, pinfo in (analog.get("projected_params") or {}).items()
                                if _is_finite_number(pinfo.get("value_mm"))
                            }
                            if proj_seed:
                                diverse_seeds.append(proj_seed)
        finally:
            store.close()

        raw_pibo = spec.get("pibo_priors")
        pibo_prior_density: dict[str, Any] | None
        if isinstance(raw_pibo, Mapping) and raw_pibo:
            pibo_prior_density = {
                "distribution": "truncnorm",
                "params": dict(raw_pibo),
                "derived": True,
                "not_a_solver_result": True,
            }
        else:
            pibo_prior_density = None

        out: dict[str, Any] = {
            "recorded_bounds": recorded_bounds,
            "diverse_seeds": diverse_seeds,
            "pibo_prior_density": pibo_prior_density,
            "derived": True,
            "not_a_solver_result": True,
            "cross_band_projected": cross_band_projected,
            "fallback": fallback_flag,
            "citations": citations,
            "skipped": False,
        }
        if pi_summary is not None:
            out["pi_projection"] = pi_summary
        return out


def query_root_cause_notes(
    kb_home: str | Path | None,
    root_causes: list[str] | tuple[str, ...] | set[str],
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Read-only lookup of approved notes matching ``rfauto-contract`` root causes.

    Never creates ``~/.design-kb`` and returns ``[]`` when no library exists or nothing matches.
    """
    if not kb_home or not root_causes:
        return []
    home = Path(str(kb_home)).expanduser()
    db_path = home / "dkb.sqlite3"
    if not db_path.is_file():
        return []
    terms = [str(rc).strip().lower() for rc in root_causes if str(rc).strip()]
    if not terms:
        return []
    cap = max(1, min(int(limit), 20))
    store = _open_readonly_store(db_path)
    try:
        notes = store.list_notes(status="approved", limit=100)
        matched: list[dict[str, Any]] = []
        for note in notes:
            blob = " ".join(
                str(note.get(key) or "")
                for key in ("claim", "scope_template", "scope_band", "scope_substrate")
            ).lower()
            if any(term in blob for term in terms):
                matched.append(
                    {
                        "note_id": note.get("note_id"),
                        "claim": note.get("claim"),
                        "scope_template": note.get("scope_template"),
                        "scope_band": note.get("scope_band"),
                    }
                )
                if len(matched) >= cap:
                    break
        return matched
    finally:
        store.close()


# Pre-instantiated stateless singletons exported via entry points.
rfauto_kb_hook = RfAutoKbHook()
rfauto_kb_gate = RfAutoKbGate()
rfauto_kb_prior = RfAutoKbPrior()
