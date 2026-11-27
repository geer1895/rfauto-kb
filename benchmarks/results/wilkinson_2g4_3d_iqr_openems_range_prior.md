# Range-prior benchmark (wilkinson_2g4_3d_iqr_openems_range_prior)

- Model: `wilkinson_power_divider` (`adapter=openems`), pairs=1, budget=15 trials/arm.
- Cold box: `{'arm_len_mm': {'low': 18.0, 'high': 23.0}, 'series_w_mm': {'low': 0.25, 'high': 0.45}, 'shunt_w_mm': {'low': 0.9, 'high': 1.3}}`
- Prior-derived box: `{'arm_len_mm': {'low': 18.309709, 'high': 21.235975}, 'series_w_mm': {'low': 0.363509, 'high': 0.419836}, 'shunt_w_mm': {'low': 0.94796, 'high': 1.063661}}` (excluded_leakage=5, kept=15, method=iqr, volume_ratio=0.0477)
- rfauto commit: `0a963eb17371a610b255f6d64c4ac750986ef6e0` | guard refused writes: `0` across `2` calls.

## Summary

| Arm | Reached target | Best cost median (mean) | Best S11 max/min dB median (mean) | Mean wall seconds |
|---|---|---|---|---|
| cold_wide | 1/1 | 0.0 (0.0) | -15.8309 (-15.8309) dB | 292.35 s |
| prior_bounded | 1/1 | 0.0 (0.0) | -15.8309 (-15.8309) dB | 288.25 s |

Pairwise best-cost comparison (`prior_bounded` vs `cold_wide`): **0 wins / 1 ties / 0 losses**.

## Per-pair breakdown

| Pair | Seed | Cold best cost (best S11 dB) | Prior best cost (best S11 dB) | Prior best params |
|---|---|---|---|---|
| 1 | 101 | 0.0 (-15.8309 dB) | 0.0 (-15.8309 dB) | arm_len_mm=19.8208, series_w_mm=0.3957, shunt_w_mm=0.9513 |
