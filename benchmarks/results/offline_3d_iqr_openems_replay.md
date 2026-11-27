# Offline 3D Full-Wave OpenEMS Replay Benchmark

- Seeds per arm: `200`, anti-leakage threshold: `s11_db_max_in_band <= -15.0 dB` excluded when fitting prior bounds.
- Ground-truth source: historical 3D single-run `openems` simulations recorded in the library (`allow_fake=False`).

## `wilkinson_power_divider` (82 real openEMS points)

| Budget | Arm | Volume ratio | In-box pool (targets) | Hit rate <= -15 dB | Best S11 median (mean) | Median trials-to-target |
|---|---|---|---|---|---|---|
| 15 | cold_wide | 1.0 | 82 (2) | 34.0% (68/200) | -14.0472 (-14.5401) dB | 8.0 |
| 15 | prior_minmax | 0.3411 | 33 (2) | 69.5% (139/200) | -15.7958 (-15.5131) dB | 8 |
| 15 | prior_iqr | 0.0477 | 7 (1) | 100.0% (200/200) | -16.0316 (-16.0316) dB | 4.0 |
| 20 | cold_wide | 1.0 | 82 (2) | 39.5% (79/200) | -14.9041 (-14.7933) dB | 9 |
| 20 | prior_minmax | 0.3411 | 33 (2) | 86.0% (172/200) | -16.0316 (-15.7739) dB | 9.0 |
| 20 | prior_iqr | 0.0477 | 7 (1) | 100.0% (200/200) | -16.0316 (-16.0316) dB | 4.0 |

## `branchline_coupler` (67 real openEMS points)

| Budget | Arm | Volume ratio | In-box pool (targets) | Hit rate <= -15 dB | Best S11 median (mean) | Median trials-to-target |
|---|---|---|---|---|---|---|
| 15 | cold_wide | 1.0 | 67 (19) | 100.0% (200/200) | -19.4831 (-19.6065) dB | 2.0 |
| 15 | prior_minmax | 1.0 | 67 (19) | 100.0% (200/200) | -19.4831 (-19.6065) dB | 2.0 |
| 15 | prior_iqr | 0.1696 | 13 (7) | 100.0% (200/200) | -19.8403 (-19.8403) dB | 1.0 |
| 20 | cold_wide | 1.0 | 67 (19) | 100.0% (200/200) | -19.8403 (-19.997) dB | 2.0 |
| 20 | prior_minmax | 1.0 | 67 (19) | 100.0% (200/200) | -19.8403 (-19.997) dB | 2.0 |
| 20 | prior_iqr | 0.1696 | 13 (7) | 100.0% (200/200) | -19.8403 (-19.8403) dB | 1.0 |
