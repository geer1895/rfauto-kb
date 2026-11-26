# Range-prior benchmark (mline_2g5_40db_openems_range_prior)

- Model: `mline` (`adapter=openems`), pairs=4, budget=6 trials/arm.
- Cold box: `{'w_mm': {'low': 0.5, 'high': 2.0}}`
- Prior-derived box: `{'w_mm': {'low': 0.794903, 'high': 1.104334}}` (excluded_leakage=45, kept=15)
- rfauto commit: `bdef8c3a7b2d5f9858b7afd8ae1186410f22c023` | guard refused writes: `0` across `8` calls.

## Summary

| Arm | Reached target | Best cost median (mean) | Best S11 max in-band median (mean) | Mean wall seconds |
|---|---|---|---|---|
| cold_wide | 3/4 | 0.0 (3.8389) | -45.2591 (-41.2369) dB | 202.12 s |
| prior_bounded | 2/4 | 1.1568 (1.3337) | -40.6107 (-41.2973) dB | 203.79 s |

Pairwise best-cost comparison (`prior_bounded` vs `cold_wide`): **1 wins / 2 ties / 1 losses**.

## Per-pair breakdown

| Pair | Seed | Cold best cost (best S11 dB) | Prior best cost (best S11 dB) | Prior params tried |
|---|---|---|---|---|
| 1 | 101 | 15.3557 (-24.6443 dB) | 3.0213 (-36.9787 dB) | 0.9547, 0.9715, 0.8037, 0.848, 1.0069, 1.0529 |
| 2 | 202 | 0.0 (-43.3437 dB) | 2.3136 (-37.6864 dB) | 0.8643, 0.8766, 1.0973, 1.1021, 1.1028, 0.9717 |
| 3 | 303 | 0.0 (-47.1746 dB) | 0.0 (-43.535 dB) | 1.027, 0.8819, 0.9653, 1.0458, 0.9871, 0.9296 |
| 4 | 404 | 0.0 (-49.7849 dB) | 0.0 (-46.989 dB) | 1.0019, 0.9034, 1.0713, 0.8809, 0.8111, 1.0789 |
