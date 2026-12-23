"""Physics-constrained temporal Structural Causal Model (SCM, pure stdlib).

Supports:
1. Temporal Physics DAG validation (rejects same-timestep reverse-physics edges
   and cycles; allows lagged optimization feedback ``t -> t+1``).
2. Pearl do-calculus graph-mutilated interventions (``do_intervene``) with ATE.
3. Three-step Pearl counterfactual attribution (``counterfactual_attribute``):
   Abduction (recover exogenous noise ``u``) -> Action (``do(X=x')``) ->
   Prediction (forward propagate holding ``u`` fixed).
4. Optional deterministic linear-ridge fitting from recorded non-NDA ``Store``
   assets (hard-excluding ``roots.nda = 1``).

All outputs explicitly carry ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import json
import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .causal_graph import nda_asset_ids
from .store import Store

SCHEMA_VERSION = "dkb.causal_scm.v1"

# Lower tier = upstream physical cause; higher tier = downstream observable.
DEFAULT_PHYSICS_TIERS: dict[str, int] = {
    # Tier 0: geometry / stackup / bias / stimulus
    "geometry": 0,
    "stackup": 0,
    "bias": 0,
    "substrate": 0,
    "er": 0,
    "h_mm": 0,
    "w_mm": 0,
    "w_arm_mm": 0,
    "l_mm": 0,
    "arm_len_mm": 0,
    "er_eff": 0,
    "iris_w_mm": 0,
    "gap_mm": 0,
    "pin_dbm": 0,
    # Tier 1: EM / circuit response
    "em_response": 1,
    "s_param": 1,
    "s11_db": 1,
    "s21_db": 1,
    "s12_db": 1,
    "s22_db": 1,
    "s11_min_db": 1,
    "s11_max_db": 1,
    "s21_min_db": 1,
    "s21_max_db": 1,
    "il_db": 1,
    "rl_db": 1,
    "pae_pct": 1,
    "pout_dbm": 1,
    "gain_db": 1,
    # Tier 2: spec margin / yield / decision
    "spec_margin": 2,
    "margin_db": 2,
    "yield": 2,
    "yield_frac": 2,
    "cost": 2,
}


@dataclass(frozen=True, slots=True)
class CausalEdge:
    src: str
    dst: str
    coef: float = 1.0
    lag: int = 0


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float]:
    """Pure-stdlib Gaussian elimination with partial pivoting."""
    n = len(b)
    mat = [list(a[i]) + [b[i]] for i in range(n)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(mat[r][col]))
        if abs(mat[pivot_row][col]) < 1e-12:
            return [0.0] * n
        if pivot_row != col:
            mat[col], mat[pivot_row] = mat[pivot_row], mat[col]
        piv = mat[col][col]
        for j in range(col, n + 1):
            mat[col][j] /= piv
        for r in range(n):
            if r == col:
                continue
            factor = mat[r][col]
            if factor != 0.0:
                for j in range(col, n + 1):
                    mat[r][j] -= factor * mat[col][j]
    return [mat[i][n] for i in range(n)]


class StructuralCausalModel:
    """Physics-constrained temporal SCM with do-calculus and Pearl counterfactuals."""

    def __init__(self, *, physics_tiers: Mapping[str, int] | None = None) -> None:
        self._tiers: dict[str, int] = dict(DEFAULT_PHYSICS_TIERS)
        if physics_tiers:
            for k, v in physics_tiers.items():
                self._tiers[str(k).strip().lower()] = int(v)
        self._nodes: set[str] = set()
        self._edges: list[CausalEdge] = []
        self._intercepts: dict[str, float] = {}

    def tier_of(self, node: str) -> int | None:
        low = str(node or "").strip().lower()
        if low in self._tiers:
            return self._tiers[low]
        for key, tier in self._tiers.items():
            if key in low:
                return tier
        return None

    def tier_name_of(self, node: str) -> str:
        """Return a stable non-empty human-readable tier label for ``node``."""
        low = str(node or "").strip().lower()
        if low in {"stackup", "substrate", "er", "er_eff", "h_mm"}:
            return "stackup"
        tier = self.tier_of(node)
        if tier == 0:
            return "geometry"
        if tier == 1:
            return "em_response"
        if tier == 2:
            return "spec_margin"
        return "derived"

    def set_intercept(self, node: str, intercept: float) -> None:
        name = str(node).strip()
        if not name:
            raise ValueError("node name cannot be empty")
        self._nodes.add(name)
        self._intercepts[name] = float(intercept)

    def _has_same_step_path(self, src: str, dst: str) -> bool:
        adj: dict[str, list[str]] = {}
        for e in self._edges:
            if e.lag == 0:
                adj.setdefault(e.src, []).append(e.dst)
        seen = {src}
        q = deque([src])
        while q:
            cur = q.popleft()
            if cur == dst:
                return True
            for nb in adj.get(cur, ()):
                if nb not in seen:
                    seen.add(nb)
                    q.append(nb)
        return False

    def add_edge(self, src: str, dst: str, *, coef: float = 1.0, lag: int = 0) -> None:
        s = str(src).strip()
        d = str(dst).strip()
        if not s or not d:
            raise ValueError("edge endpoints must be non-empty")
        lag_i = int(lag)
        if lag_i < 0:
            raise ValueError(f"lag must be >= 0, got {lag_i}")
        if not math.isfinite(float(coef)):
            raise ValueError(f"edge coefficient must be finite, got {coef!r}")
        if lag_i == 0:
            if s == d:
                raise ValueError(f"cycle_detected: self-loop {s} -> {d} at lag=0")
            ts = self.tier_of(s)
            td = self.tier_of(d)
            if ts is not None and td is not None and ts > td:
                raise ValueError(
                    f"reverse_physics_edge: {s} (tier {ts}) -> {d} (tier {td}) forbidden at lag=0"
                )
            if self._has_same_step_path(d, s):
                raise ValueError(f"cycle_detected: adding {s} -> {d} creates a cycle at lag=0")
        self._nodes.add(s)
        self._nodes.add(d)
        self._edges = [e for e in self._edges if not (e.src == s and e.dst == d and e.lag == lag_i)]
        self._edges.append(CausalEdge(src=s, dst=d, coef=float(coef), lag=lag_i))

    def topological_order(self) -> list[str]:
        indeg: dict[str, int] = {n: 0 for n in self._nodes}
        adj: dict[str, list[str]] = {n: [] for n in self._nodes}
        for e in self._edges:
            if e.lag == 0:
                adj[e.src].append(e.dst)
                indeg[e.dst] += 1
        q = deque(sorted(n for n, deg in indeg.items() if deg == 0))
        order: list[str] = []
        while q:
            cur = q.popleft()
            order.append(cur)
            for nb in sorted(adj.get(cur, ())):
                indeg[nb] -= 1
                if indeg[nb] == 0:
                    q.append(nb)
        if len(order) != len(self._nodes):
            raise ValueError("cycle_detected: same-timestep SCM graph is not acyclic")
        return order

    def _parents_lag0(self, node: str) -> list[CausalEdge]:
        return [e for e in self._edges if e.lag == 0 and e.dst == node]

    def fit_from_records(self, records: Sequence[Mapping[str, Any]], *, ridge: float = 1e-6) -> dict[str, Any]:
        """Fit linear structural equations for every non-root node via ridge OLS."""
        order = self.topological_order()
        fitted = 0
        for node in order:
            parents = self._parents_lag0(node)
            if not parents:
                vals = [float(r[node]) for r in records if node in r and isinstance(r[node], (int, float)) and math.isfinite(float(r[node]))]
                if vals:
                    self._intercepts[node] = sum(vals) / len(vals)
                continue
            p_names = [e.src for e in parents]
            xs: list[list[float]] = []
            ys: list[float] = []
            for r in records:
                if node not in r or any(pn not in r for pn in p_names):
                    continue
                try:
                    yv = float(r[node])
                    xv = [1.0] + [float(r[pn]) for pn in p_names]
                except (TypeError, ValueError):
                    continue
                if math.isfinite(yv) and all(math.isfinite(v) for v in xv):
                    xs.append(xv)
                    ys.append(yv)
            if len(xs) < len(p_names) + 1:
                continue
            dim = len(p_names) + 1
            xtx = [[0.0] * dim for _ in range(dim)]
            xty = [0.0] * dim
            for xv, yv in zip(xs, ys, strict=True):
                for i in range(dim):
                    xty[i] += xv[i] * yv
                    for j in range(dim):
                        xtx[i][j] += xv[i] * xv[j]
            for i in range(1, dim):
                xtx[i][i] += float(ridge)
            beta = _solve_linear_system(xtx, xty)
            self._intercepts[node] = beta[0]
            new_edges: list[CausalEdge] = []
            coef_map = {pn: beta[idx + 1] for idx, pn in enumerate(p_names)}
            for e in self._edges:
                if e.lag == 0 and e.dst == node and e.src in coef_map:
                    new_edges.append(CausalEdge(src=e.src, dst=e.dst, coef=coef_map[e.src], lag=0))
                else:
                    new_edges.append(e)
            self._edges = new_edges
            fitted += 1
        return {
            "ok": True,
            "n_records": len(records),
            "n_equations_fitted": fitted,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    def fit_from_store(
        self,
        store: Store,
        *,
        template: str | None = None,
        ridge: float = 1e-6,
    ) -> dict[str, Any]:
        """Fit structural equations strictly from non-NDA recorded assets in ``store``."""
        blocked = nda_asset_ids(store)
        tpl_norm = str(template or "").strip().lower()
        records: list[dict[str, float]] = []
        for row in store.conn.execute("SELECT asset_id, fields_json FROM assets"):
            aid = str(row["asset_id"])
            if aid in blocked:
                continue
            try:
                fields = json.loads(row["fields_json"] or "{}")
            except (ValueError, TypeError):
                continue
            if not isinstance(fields, Mapping):
                continue
            if tpl_norm:
                tf = str(fields.get("template_family") or fields.get("template") or "").strip().lower()
                if tf != tpl_norm:
                    continue
            rec: dict[str, float] = {}
            for src_map in (fields, fields.get("params") if isinstance(fields.get("params"), Mapping) else {}):
                for k, v in src_map.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                        rec[str(k)] = float(v)
            if rec:
                records.append(rec)
        rep = self.fit_from_records(records, ridge=ridge)
        rep["n_nda_excluded_assets"] = len(blocked)
        return rep

    def _propagate(
        self,
        *,
        exogenous_u: Mapping[str, float] | None = None,
        interventions: Mapping[str, float] | None = None,
    ) -> dict[str, float]:
        order = self.topological_order()
        u_map = exogenous_u or {}
        do_map = interventions or {}
        values: dict[str, float] = {}
        for node in order:
            if node in do_map:
                values[node] = float(do_map[node])
                continue
            val = self._intercepts.get(node, 0.0) + float(u_map.get(node, 0.0))
            for e in self._parents_lag0(node):
                val += e.coef * values.get(e.src, 0.0)
            values[node] = val
        return values

    def do_intervene(
        self,
        interventions: Mapping[str, float],
        *,
        baseline_obs: Mapping[str, float] | None = None,
        exogenous_u: Mapping[str, float] | None = None,
    ) -> dict[str, Any]:
        """Compute graph-mutilated ``do(X=x)`` intervention values and ATE vs baseline."""
        u_use: dict[str, float] = dict(exogenous_u or {})
        if baseline_obs is not None and exogenous_u is None:
            u_use = self._abduce(baseline_obs)
        base_vals = self._propagate(exogenous_u=u_use, interventions=None)
        do_vals = self._propagate(exogenous_u=u_use, interventions=interventions)
        ate = {
            node: round(do_vals[node] - base_vals[node], 6)
            for node in sorted(self._nodes)
        }
        return {
            "schema": SCHEMA_VERSION,
            "interventions": {str(k): float(v) for k, v in interventions.items()},
            "baseline_values": {k: round(v, 6) for k, v in sorted(base_vals.items())},
            "intervened_values": {k: round(v, 6) for k, v in sorted(do_vals.items())},
            "ate": ate,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    def _abduce(self, observed: Mapping[str, float]) -> dict[str, float]:
        u: dict[str, float] = {}
        for node in self.topological_order():
            if node not in observed:
                u[node] = 0.0
                continue
            pred = self._intercepts.get(node, 0.0)
            for e in self._parents_lag0(node):
                if e.src in observed:
                    pred += e.coef * float(observed[e.src])
            u[node] = float(observed[node]) - pred
        return u

    def counterfactual_attribute(
        self,
        observed: Mapping[str, float],
        intervention: Mapping[str, float],
        *,
        target: str,
    ) -> dict[str, Any]:
        """Exact 3-step Pearl counterfactual: Abduction -> Action -> Prediction."""
        if target not in self._nodes:
            raise ValueError(f"unknown target node: {target!r}")
        # 1) Abduction
        u = self._abduce(observed)
        # 2) Action + 3) Prediction holding identical exogenous noise u
        cf_vals = self._propagate(exogenous_u=u, interventions=intervention)
        obs_target = float(observed[target]) if target in observed else self._propagate(exogenous_u=u)[target]
        cf_target = cf_vals[target]
        return {
            "schema": SCHEMA_VERSION,
            "target": target,
            "observed_target": round(obs_target, 6),
            "counterfactual_target": round(cf_target, 6),
            "delta_target": round(cf_target - obs_target, 6),
            "exogenous_u": {k: round(v, 6) for k, v in sorted(u.items())},
            "counterfactual_values": {k: round(v, 6) for k, v in sorted(cf_vals.items())},
            "intervention": {str(k): float(v) for k, v in intervention.items()},
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }


__all__ = [
    "DEFAULT_PHYSICS_TIERS",
    "SCHEMA_VERSION",
    "CausalEdge",
    "StructuralCausalModel",
]
