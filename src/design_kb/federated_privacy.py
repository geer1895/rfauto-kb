"""Federated privacy-preserving and tamper-proof `.rfkb-pack v4` protocol.

Pure standard library (zero new mandatory dependencies). Implements:
1. ``k_min >= 5`` k-anonymity grouping over ``(template, band_bucket, substrate_family)``
   suppressing small buckets completely without leaking suppressed records.
2. ``(epsilon, delta)``-DP privacy budget accounting (:class:`PrivacyBudgetLedger`)
   with calibrated Laplace / Gaussian noise injection and hard 0-byte write
   refusal (:class:`PrivacyBudgetExceededError`) when a spend exceeds budget.
3. ``dimensionless_only=True`` cross-organization sharing stripping all
   dimensional keys/suffixes and file path / raw ID fields.
4. RFC 8032 Ed25519 signing and strict verification (:mod:`design_kb.ed25519_pure`)
   rejecting any tampered archive byte, forged signature, wrong public key, or
   missing ``signature.json``.

All outputs explicitly mark ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import json
import math
import os
import random
import secrets
import statistics
import zipfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import ed25519_pure
from .causal_graph import nda_asset_ids
from .connectors.rfauto_helm import is_safe_rfpack_path
from .ids import sha256_bytes
from .security import clean_and_scan
from .store import Store, utcnow

SCHEMA_V4 = "rfkb.pack.v4"
MIN_K_ANONYMITY = 5
MANIFEST_MEMBER = "manifest.json"
AGGREGATES_MEMBER = "aggregates.json"
SIGNATURE_MEMBER = "signature.json"

_DIMENSIONAL_SUFFIXES: tuple[str, ...] = (
    "_mm",
    "_um",
    "_nm",
    "_cm",
    "_m",
    "_mil",
    "_in",
    "_ft",
    "_ghz",
    "_mhz",
    "_khz",
    "_hz",
    "_ohm",
    "_ohms",
    "_ns",
    "_ps",
    "_w",
    "_mw",
    "_v",
    "_a",
)
_DROP_IDENTITY_KEYS: frozenset[str] = frozenset({
    "path",
    "abs_path",
    "absolute_path",
    "file_path",
    "filepath",
    "rel_path",
    "local_path",
    "root_path",
    "source_file",
    "source_path",
    "filename",
    "file_name",
    "asset_id",
    "file_id",
    "root_id",
    "run_id",
})
_DEFAULT_NUMERIC_METRICS: tuple[str, ...] = (
    "fbw_pct",
    "fbw",
    "q_loaded",
    "s11_min_db",
    "s11_max_db",
    "s21_min_db",
    "s21_max_db",
    "aspect_ratio",
    "normalized_margin",
    "er_ratio",
    "er",
    "tan_delta",
    "h_over_lambda_g",
    "theta_elec_rad",
    "gd_ripple_norm",
    "margin_db",
    "width_mm",
    "length_mm",
    "f_min_ghz",
    "f_max_ghz",
    "z0_ohm",
)


class PrivacyBudgetExceededError(RuntimeError):
    """Raised when an export would exceed the configured (epsilon, delta) DP budget."""


class PackVerificationError(ValueError):
    """Raised when a `.rfkb-pack v4` archive fails hash or Ed25519 verification."""


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v if math.isfinite(v) else None
    try:
        v = float(str(val).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _laplace_noise(scale: float, rng: random.Random) -> float:
    if scale <= 0.0:
        return 0.0
    u = rng.random() - 0.5
    u = max(-0.499999999999, min(0.499999999999, u))
    return -scale * math.copysign(1.0, u) * math.log(1.0 - 2.0 * abs(u))


def _dp_noise(
    *,
    sensitivity: float,
    epsilon: float,
    delta: float,
    rng: random.Random,
) -> float:
    if epsilon <= 0.0 or not math.isfinite(epsilon):
        raise ValueError(f"epsilon must be finite and > 0, got {epsilon!r}")
    if delta < 0.0 or not math.isfinite(delta):
        raise ValueError(f"delta must be finite and >= 0, got {delta!r}")
    sens = max(0.0, float(sensitivity))
    if sens == 0.0:
        return 0.0
    if delta == 0.0:
        return _laplace_noise(sens / epsilon, rng)
    # Classic Gaussian mechanism sigma for (epsilon, delta)-DP.
    sigma = sens * math.sqrt(2.0 * math.log(1.25 / delta)) / epsilon
    return rng.gauss(0.0, sigma)


def _is_dimensional_or_id_key(key: str) -> bool:
    lk = key.strip().lower()
    if lk in _DROP_IDENTITY_KEYS:
        return True
    return any(lk.endswith(sfx) for sfx in _DIMENSIONAL_SUFFIXES)


def strip_dimensional_fields(obj: Any) -> Any:
    """Recursively strip dimensional physical keys and path/identifier keys."""
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_dimensional_or_id_key(ks):
                continue
            out[ks] = strip_dimensional_fields(v)
        return out
    if isinstance(obj, list):
        return [strip_dimensional_fields(item) for item in obj]
    return obj


@dataclass(slots=True)
class PrivacyBudgetLedger:
    """Persistent `(epsilon, delta)` differential-privacy budget ledger."""

    epsilon_max: float
    delta_max: float = 1e-4
    epsilon_used: float = 0.0
    delta_used: float = 0.0
    ledger_path: Path | None = None
    entries: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not math.isfinite(self.epsilon_max) or self.epsilon_max <= 0.0:
            raise ValueError(f"epsilon_max must be finite and > 0, got {self.epsilon_max!r}")
        if not math.isfinite(self.delta_max) or self.delta_max < 0.0:
            raise ValueError(f"delta_max must be finite and >= 0, got {self.delta_max!r}")
        if self.ledger_path is not None:
            p = Path(self.ledger_path)
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                self.epsilon_used = float(data.get("epsilon_used", self.epsilon_used))
                self.delta_used = float(data.get("delta_used", self.delta_used))
                raw_entries = data.get("entries")
                if isinstance(raw_entries, list):
                    self.entries = list(raw_entries)

    @property
    def remaining_epsilon(self) -> float:
        return max(0.0, self.epsilon_max - self.epsilon_used)

    @property
    def remaining_delta(self) -> float:
        return max(0.0, self.delta_max - self.delta_used)

    def check_can_spend(self, epsilon: float, delta: float) -> None:
        eps = float(epsilon)
        dlt = float(delta)
        if not math.isfinite(eps) or eps <= 0.0:
            raise ValueError(f"epsilon spend must be finite and > 0, got {epsilon!r}")
        if not math.isfinite(dlt) or dlt < 0.0:
            raise ValueError(f"delta spend must be finite and >= 0, got {delta!r}")
        if self.epsilon_used + eps > self.epsilon_max + 1e-12:
            raise PrivacyBudgetExceededError(
                f"privacy budget exceeded: epsilon {self.epsilon_used + eps:.6g} > {self.epsilon_max:.6g}"
            )
        if self.delta_used + dlt > self.delta_max + 1e-12:
            raise PrivacyBudgetExceededError(
                f"privacy budget exceeded: delta {self.delta_used + dlt:.6g} > {self.delta_max:.6g}"
            )

    def spend(
        self,
        epsilon: float,
        delta: float,
        *,
        purpose: str = "rfkb_pack_v4_export",
        pack_sha256: str = "",
    ) -> dict[str, Any]:
        self.check_can_spend(epsilon, delta)
        eps = float(epsilon)
        dlt = float(delta)
        self.epsilon_used = round(self.epsilon_used + eps, 12)
        self.delta_used = round(self.delta_used + dlt, 12)
        entry = {
            "at": utcnow(),
            "purpose": str(purpose),
            "epsilon": eps,
            "delta": dlt,
            "epsilon_used_total": self.epsilon_used,
            "delta_used_total": self.delta_used,
            "pack_sha256": str(pack_sha256),
        }
        self.entries.append(entry)
        self.save()
        return entry

    def save(self) -> None:
        if self.ledger_path is None:
            return
        p = Path(self.ledger_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "rfkb.dp_ledger.v1",
            "epsilon_max": self.epsilon_max,
            "delta_max": self.delta_max,
            "epsilon_used": self.epsilon_used,
            "delta_used": self.delta_used,
            "entries": self.entries,
        }
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(tmp, p)


def _substrate_family(raw: str) -> str:
    txt = str(raw or "").strip().lower()
    if not txt:
        return "unknown"
    if "ro4" in txt or "ro3" in txt or "rogers" in txt:
        return "rogers_ptfe"
    if "fr4" in txt or "fr-4" in txt:
        return "fr4_epoxy"
    if "si" in txt and "sio2" in txt:
        return "silicon"
    if "alumina" in txt or "al2o3" in txt:
        return "ceramic"
    if "air" in txt or "vacuum" in txt:
        return "air_cavity"
    return txt.split()[0].split("_")[0][:16]


def _band_bucket(raw: Mapping[str, Any]) -> str:
    existing = str(raw.get("band_bucket") or "").strip()
    if existing:
        return existing
    band = str(raw.get("band") or "").strip()
    if band:
        return band
    fmin = _finite_float(raw.get("f_min_ghz"))
    fmax = _finite_float(raw.get("f_max_ghz"))
    if fmin is not None and fmax is not None:
        fc = 0.5 * (fmin + fmax)
        if fc < 1.0:
            return "sub_1ghz"
        if fc < 4.0:
            return "l_s_band"
        if fc < 8.0:
            return "c_band"
        if fc < 12.0:
            return "x_band"
        if fc < 18.0:
            return "ku_band"
        if fc < 40.0:
            return "k_ka_band"
        return "mmwave_gt40"
    return "unspecified"


def k_anonymize_groups(
    records: Sequence[Mapping[str, Any]],
    *,
    k_min: int = MIN_K_ANONYMITY,
    quasi_ids: tuple[str, ...] = ("template", "band_bucket", "substrate_family"),
) -> tuple[dict[tuple[str, ...], list[Mapping[str, Any]]], int, int]:
    """Group records by quasi-identifiers and strictly suppress buckets ``< k_min``."""
    if isinstance(k_min, bool) or int(k_min) < MIN_K_ANONYMITY:
        raise ValueError(f"k_min must be >= {MIN_K_ANONYMITY}, got {k_min!r}")
    k_req = int(k_min)

    grouped: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for rec in records:
        key = tuple(str(rec.get(q) or "unknown").strip().lower() for q in quasi_ids)
        grouped[key].append(rec)

    kept: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    suppressed_groups = 0
    suppressed_records = 0
    for key in sorted(grouped):
        bucket = grouped[key]
        if len(bucket) < k_req:
            suppressed_groups += 1
            suppressed_records += len(bucket)
        else:
            kept[key] = bucket
    return kept, suppressed_groups, suppressed_records


def _collect_store_records(store: Store, nda_set: set[str]) -> tuple[list[dict[str, Any]], int]:
    rows = store.conn.execute(
        """
        SELECT asset_id, template, band, substrate, er, f_min_ghz, f_max_ghz,
               bw_pct, s11_min_db, s11_max_db, s21_min_db, s21_max_db,
               params_json, dimensionless_json
        FROM design_facets
        ORDER BY asset_id
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    n_nda_excluded = 0
    for r in rows:
        aid = str(r[0])
        if aid in nda_set:
            n_nda_excluded += 1
            continue
        rec: dict[str, Any] = {
            "template": str(r[1] or "unknown").strip().lower() or "unknown",
            "band": str(r[2] or "").strip(),
            "substrate_family": _substrate_family(str(r[3] or "")),
            "er": _finite_float(r[4]),
            "f_min_ghz": _finite_float(r[5]),
            "f_max_ghz": _finite_float(r[6]),
            "fbw_pct": _finite_float(r[7]),
            "s11_min_db": _finite_float(r[8]),
            "s11_max_db": _finite_float(r[9]),
            "s21_min_db": _finite_float(r[10]),
            "s21_max_db": _finite_float(r[11]),
        }
        rec["band_bucket"] = _band_bucket(rec)
        for jcol in (r[12], r[13]):
            if not jcol:
                continue
            try:
                parsed = json.loads(str(jcol))
            except ValueError:
                continue
            if isinstance(parsed, Mapping):
                for k, v in parsed.items():
                    fv = _finite_float(v)
                    if fv is not None and k not in rec:
                        rec[str(k)] = fv
        out.append(rec)
    return out, n_nda_excluded


def _build_manifest_digest(manifest_bytes: bytes) -> str:
    return sha256_bytes(manifest_bytes)


def export_rfkb_pack_v4(
    store: Store,
    out_path: str | Path,
    *,
    signing_seed: bytes,
    ledger: PrivacyBudgetLedger | None = None,
    epsilon: float = 0.5,
    delta: float = 1e-5,
    k_min: int = MIN_K_ANONYMITY,
    dimensionless_only: bool = True,
    records: Sequence[Mapping[str, Any]] | None = None,
    sensitivity: float = 1.0,
    rng_seed: int | None = None,
) -> dict[str, Any]:
    """Export a k-anonymous, DP-noised, optionally dimensionless, Ed25519-signed `.rfkb-pack v4`."""
    if isinstance(k_min, bool) or int(k_min) < MIN_K_ANONYMITY:
        raise ValueError(f"k_min must be >= {MIN_K_ANONYMITY}, got {k_min!r}")
    if len(bytes(signing_seed)) != 32:
        raise ValueError("signing_seed must be exactly 32 bytes for Ed25519")
    if not math.isfinite(epsilon) or float(epsilon) <= 0.0:
        raise ValueError(f"epsilon must be finite and > 0, got {epsilon!r}")
    if not math.isfinite(delta) or float(delta) < 0.0:
        raise ValueError(f"delta must be finite and >= 0, got {delta!r}")

    # Hard check DP budget BEFORE doing any write (0 bytes on refusal).
    if ledger is not None:
        ledger.check_can_spend(epsilon, delta)

    nda_set = nda_asset_ids(store)
    n_nda_excluded = 0
    clean_records: list[dict[str, Any]] = []

    if records is not None:
        for raw in records:
            aid = str(raw.get("asset_id") or "").strip()
            if bool(raw.get("nda", False)) or (aid and aid in nda_set):
                n_nda_excluded += 1
                continue
            item = dict(raw)
            item.setdefault("template", "unknown")
            item["substrate_family"] = _substrate_family(
                str(item.get("substrate_family") or item.get("substrate") or "")
            )
            item["band_bucket"] = _band_bucket(item)
            clean_records.append(item)
    else:
        clean_records, n_nda_excluded = _collect_store_records(store, nda_set)

    kept_groups, n_suppressed_groups, n_suppressed_records = k_anonymize_groups(
        clean_records, k_min=int(k_min)
    )

    rng = random.Random(rng_seed) if rng_seed is not None else random.Random(secrets.randbits(64))
    aggregates: list[dict[str, Any]] = []

    for (tpl, band_bkt, sub_fam), bucket in sorted(kept_groups.items()):
        metrics_out: dict[str, dict[str, float]] = {}
        candidate_keys = sorted({
            k
            for rec in bucket
            for k, v in rec.items()
            if k not in {"template", "band_bucket", "substrate_family", "band"}
            and _finite_float(v) is not None
        })
        for mk in candidate_keys:
            if dimensionless_only and _is_dimensional_or_id_key(mk):
                continue
            vals = [v for rec in bucket if (v := _finite_float(rec.get(mk))) is not None]
            if not vals:
                continue
            raw_mean = statistics.fmean(vals)
            raw_med = statistics.median(vals)
            noisy_mean = raw_mean + _dp_noise(
                sensitivity=sensitivity / len(vals),
                epsilon=epsilon,
                delta=delta,
                rng=rng,
            )
            noisy_med = raw_med + _dp_noise(
                sensitivity=sensitivity / len(vals),
                epsilon=epsilon,
                delta=delta,
                rng=rng,
            )
            metrics_out[mk] = {
                "mean_noisy": round(noisy_mean, 6),
                "median_noisy": round(noisy_med, 6),
                "count": len(vals),
            }

        entry: dict[str, Any] = {
            "template": tpl,
            "band_bucket": band_bkt,
            "substrate_family": sub_fam,
            "sample_count": len(bucket),
            "dp_noise_applied": True,
            "metrics": metrics_out,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
        if dimensionless_only:
            entry = strip_dimensional_fields(entry)
        aggregates.append(entry)

    aggregates_payload = {
        "schema": SCHEMA_V4,
        "groups": aggregates,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    cleaned_agg, findings = clean_and_scan(aggregates_payload)
    if findings:
        raise RuntimeError(
            f"rfkb-pack v4 export refused: {len(findings)} sanitization finding(s); zero bytes written"
        )

    agg_bytes = (
        json.dumps(cleaned_agg, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")

    manifest: dict[str, Any] = {
        "schema": SCHEMA_V4,
        "created_at": utcnow(),
        "k_min": int(k_min),
        "n_groups_emitted": len(aggregates),
        "n_groups_suppressed": n_suppressed_groups,
        "n_records_suppressed": n_suppressed_records,
        "n_nda_excluded": n_nda_excluded,
        "dp_epsilon": float(epsilon),
        "dp_delta": float(delta),
        "dimensionless_only": bool(dimensionless_only),
        "files": {
            AGGREGATES_MEMBER: {
                "sha256": sha256_bytes(agg_bytes),
                "bytes": len(agg_bytes),
            }
        },
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    manifest_bytes = (
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")

    pub_key = ed25519_pure.public_key_from_seed(bytes(signing_seed))
    sig_raw = ed25519_pure.sign(bytes(signing_seed), manifest_bytes)
    sig_doc = {
        "algorithm": "ed25519",
        "signed_member": MANIFEST_MEMBER,
        "public_key_hex": pub_key.hex(),
        "signature_hex": sig_raw.hex(),
    }
    sig_bytes = (json.dumps(sig_doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(AGGREGATES_MEMBER, agg_bytes)
            zf.writestr(MANIFEST_MEMBER, manifest_bytes)
            zf.writestr(SIGNATURE_MEMBER, sig_bytes)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    pack_sha = _build_manifest_digest(manifest_bytes)
    if ledger is not None:
        ledger.spend(epsilon, delta, purpose="rfkb_pack_v4_export", pack_sha256=pack_sha)

    return {
        "schema": SCHEMA_V4,
        "out_path": str(target),
        "pack_sha256": pack_sha,
        "public_key_hex": pub_key.hex(),
        "k_min": int(k_min),
        "n_groups_emitted": len(aggregates),
        "n_groups_suppressed": n_suppressed_groups,
        "n_records_suppressed": n_suppressed_records,
        "n_nda_excluded": n_nda_excluded,
        "dp_epsilon": float(epsilon),
        "dp_delta": float(delta),
        "dimensionless_only": bool(dimensionless_only),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def verify_rfkb_pack_v4(
    pack_path: str | Path,
    *,
    expected_public_key: bytes | str | None = None,
) -> dict[str, Any]:
    """Verify member SHA-256 checksums and RFC 8032 Ed25519 signature of a v4 pack."""
    p = Path(pack_path)
    errors: list[str] = []
    manifest: dict[str, Any] | None = None
    pub_hex = ""

    if not p.is_file():
        return {
            "valid": False,
            "errors": ["pack file does not exist"],
            "schema": None,
            "public_key_hex": "",
            "manifest": None,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    try:
        with zipfile.ZipFile(p, "r") as zf:
            raw_names = [n.replace("\\", "/") for n in zf.namelist()]
            if len(raw_names) != len(set(raw_names)):
                errors.append("duplicate archive member names detected")
            for member in raw_names:
                if not is_safe_rfpack_path(member):
                    errors.append(f"unsafe archive member path: {member}")
            names = set(raw_names)
            if errors:
                return {
                    "valid": False,
                    "errors": errors,
                    "schema": None,
                    "public_key_hex": "",
                    "manifest": None,
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                }
            if MANIFEST_MEMBER not in names:
                errors.append("missing manifest.json")
                return {
                    "valid": False,
                    "errors": errors,
                    "schema": None,
                    "public_key_hex": "",
                    "manifest": None,
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                }
            if SIGNATURE_MEMBER not in names:
                errors.append("missing signature.json")
                return {
                    "valid": False,
                    "errors": errors,
                    "schema": None,
                    "public_key_hex": "",
                    "manifest": None,
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                }

            manifest_bytes = zf.read(MANIFEST_MEMBER)
            sig_bytes = zf.read(SIGNATURE_MEMBER)
            manifest = json.loads(manifest_bytes.decode("utf-8"))
            sig_doc = json.loads(sig_bytes.decode("utf-8"))

            if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA_V4:
                errors.append(f"invalid schema: expected {SCHEMA_V4!r}")
            files_spec = manifest.get("files") if isinstance(manifest, dict) else None
            if not isinstance(files_spec, dict):
                errors.append("manifest.files must be a mapping")
            else:
                if AGGREGATES_MEMBER not in files_spec:
                    errors.append(f"missing required manifest entry: {AGGREGATES_MEMBER}")
                expected_members = {MANIFEST_MEMBER, SIGNATURE_MEMBER, *files_spec.keys()}
                for extra in sorted(names - expected_members):
                    errors.append(f"unexpected archive member: {extra}")
                for mname, meta in files_spec.items():
                    if mname not in names:
                        errors.append(f"missing member: {mname}")
                        continue
                    data = zf.read(mname)
                    if sha256_bytes(data) != str(meta.get("sha256") or ""):
                        errors.append(f"sha256 mismatch for {mname}")
                    if isinstance(meta.get("bytes"), int) and len(data) != meta["bytes"]:
                        errors.append(f"size mismatch for {mname}")

            if not isinstance(sig_doc, dict) or sig_doc.get("algorithm") != "ed25519":
                errors.append("invalid signature algorithm (expected ed25519)")
            elif sig_doc.get("signed_member") != MANIFEST_MEMBER:
                errors.append(f"invalid signed_member (expected {MANIFEST_MEMBER!r})")
            else:
                pub_hex = str(sig_doc.get("public_key_hex") or "")
                sig_hex = str(sig_doc.get("signature_hex") or "")
                try:
                    pub_raw = bytes.fromhex(pub_hex)
                    sig_raw = bytes.fromhex(sig_hex)
                except ValueError:
                    errors.append("malformed hex in signature.json")
                else:
                    if len(pub_raw) != 32 or len(sig_raw) != 64:
                        errors.append("invalid ed25519 public key or signature length")
                    else:
                        if expected_public_key is not None:
                            exp_raw = (
                                bytes.fromhex(expected_public_key)
                                if isinstance(expected_public_key, str)
                                else bytes(expected_public_key)
                            )
                            if pub_raw != exp_raw:
                                errors.append("public key does not match expected_public_key")
                        if not ed25519_pure.verify(pub_raw, manifest_bytes, sig_raw):
                            errors.append("ed25519 signature verification failed")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        errors.append(f"invalid archive: {exc}")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "schema": manifest.get("schema") if isinstance(manifest, dict) else None,
        "public_key_hex": pub_hex,
        "manifest": manifest,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def import_rfkb_pack_v4(
    store: Store,
    pack_path: str | Path,
    *,
    expected_public_key: bytes | str | None = None,
) -> dict[str, Any]:
    """Strictly verify and import a `.rfkb-pack v4` archive into isolated ``pack_priors``."""
    verdict = verify_rfkb_pack_v4(pack_path, expected_public_key=expected_public_key)
    if not verdict["valid"]:
        raise PackVerificationError(f"rfkb-pack v4 rejected: {'; '.join(verdict['errors'])}")

    p = Path(pack_path)
    with zipfile.ZipFile(p, "r") as zf:
        manifest_bytes = zf.read(MANIFEST_MEMBER)
        agg_doc = json.loads(zf.read(AGGREGATES_MEMBER).decode("utf-8"))

    pack_sha = sha256_bytes(manifest_bytes)
    now_iso = utcnow()
    imported = 0
    for grp in agg_doc.get("groups", []):
        if not isinstance(grp, Mapping):
            continue
        payload_str = json.dumps(grp, ensure_ascii=False, sort_keys=True, allow_nan=False)
        content_sha = sha256_bytes(payload_str.encode("utf-8"))
        cur = store.conn.execute(
            """
            INSERT OR IGNORE INTO pack_priors (
                content_sha256, pack_sha256, template, sample_count, payload_json, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                content_sha,
                pack_sha,
                str(grp.get("template") or ""),
                int(grp.get("sample_count") or 0),
                payload_str,
                now_iso,
            ),
        )
        imported += int(cur.rowcount > 0)
    store.conn.commit()
    return {
        "ok": True,
        "schema": SCHEMA_V4,
        "pack_sha256": pack_sha,
        "groups_imported": imported,
        "public_key_hex": verdict["public_key_hex"],
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
