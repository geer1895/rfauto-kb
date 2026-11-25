# Warm-start benchmark: wilkinson_2g4_fake_rich_history

Status: done.

## Setup

- Task: `wilkinson_power_divider` with objectives `[{"band": [2.3, 2.5], "metric": "s11_db", "op": "max_below", "value": -15}, {"band": [2.3, 2.5], "metric": "s21_db", "op": "mean_within", "value": [-3.6, -3.1]}]`.
- Search box: `arm_len_mm` 18.0 to 23.0, `series_w_mm` 0.25 to 0.45.
- Solver channel: **fake**. This is the analytic stand-in: it shows whether the pipeline works, not what a full-wave solver would do.
- Budget per run: 60 evaluations, the 3 a warm start begins with included. Target: cost <= 2.6. History points recorded at up to 0.16 above the target are not offered either.
- Pairs: 20 planned, 20 run. Each has its own history: 6 tuning runs of 60 evaluations, made just before by the same rfauto.
- rfauto revision `8e6c0977` (read from its repository; uncommitted edits cannot be seen). design-kb 0.0.1. The revision rfauto wrote into its own run records is ['7150773']: that is the head of the repository around the working folder it ran in, not its own.

## Checks

- Warm runs from history: 20. Every one began with all the points it was given.
- History against the channel: the largest difference between a cost history recorded and the cost the warm run measured for the same point is 0.125. The channel's own movement, measured on 8 points in 20 short runs, is 0.0756; anything up to 0.151 is treated as that movement. They agree.
- Writes into the rfauto repository: 0 refused by the guard in 320 calls. Every call ran in a scratch folder of its own.
- Evaluations taken from a cache instead of computed: 0. With a folder per run there should be none.

## Result

Cold runs reached the target after a median of 37.5 evaluations; 2 of 20 never did. Median best cost 2.55.
The best point history had above the target, median over the pairs: cost 2.77. 233 of 7200 history points were at or below the target and were never offered; 484 more were within the margin.

| Arm | Evaluations to the target: median (missed) | Saving vs cold: median (mean) | Better / same / worse | Sign test p | To the paired cold run's best: median | Saving: median (mean) | Better / same / worse | Sign test p |
|---|---|---|---|---|---|---|---|---|
| warm from history | 52 (5) | -16 (-11.9) | 5 / 1 / 14 | 0.0636 | 59 | -13 (-14) | 2 / 0 / 18 | 0.000402 |
| warm from random points | 23 (2) | 8.5 (6.4) | 14 / 0 / 6 | 0.115 | 52 | -12 (-9.1) | 5 / 0 / 15 | 0.0414 |

A saving is the cold run's evaluations minus the arm's, within one pair; positive means the arm got there sooner. A run that never arrives counts as one evaluation past the budget, so a miss is understated: read the number of misses next to the median. The sign test is two-sided and exact, on the pairs that differ. Only pairs where the arm ran are compared.

Warm runs from history that were already at the target on a point they were given: 0. Those points were above the target as history recorded them, and came out at or below it when evaluated again.

**History against the control.** Warm from history compared with warm from random points, pair by pair: saving to the target, median -24.5 and mean -18.4 evaluations (positive means history got there sooner); history sooner / same / later in 5 / 1 / 14 pairs; sign test p 0.0636.

- After the points it is given, every warm run makes the same 7 evaluations (they were identical in every warm run here). Their best cost is 2.83, at evaluation 9. That does not reach the target.

## Pairs

| Pair | History: best cost above target | cold: evaluations to target, best cost | warm from history | warm from random | points offered |
|---|---|---|---|---|---|
| 1 | 2.76 | 33, 2.56 | 59, 2.52 | 23, 2.51 | 3 |
| 2 | 2.76 | 34, 2.6 | 52, 2.54 | 23, 2.57 | 3 |
| 3 | 2.77 | 57, 2.56 | 47, 2.5 | >60, 2.64 | 3 |
| 4 | 2.77 | 54, 2.58 | 47, 2.52 | 47, 2.52 | 3 |
| 5 | 2.77 | 8, 2.56 | 48, 2.52 | 52, 2.53 | 3 |
| 6 | 2.76 | >60, 2.65 | 48, 2.52 | 52, 2.51 | 3 |
| 7 | 2.76 | 57, 2.58 | 48, 2.52 | 23, 2.51 | 3 |
| 8 | 2.76 | 48, 2.53 | >60, 2.73 | 23, 2.56 | 3 |
| 9 | 2.77 | >60, 2.64 | 47, 2.54 | 23, 2.5 | 3 |
| 10 | 2.77 | 22, 2.55 | >60, 2.71 | 48, 2.59 | 3 |
| 11 | 2.76 | 46, 2.54 | >60, 2.66 | 47, 2.51 | 3 |
| 12 | 2.77 | 32, 2.51 | 52, 2.52 | 59, 2.53 | 3 |
| 13 | 2.77 | 54, 2.52 | 59, 2.52 | 23, 2.51 | 3 |
| 14 | 2.77 | 48, 2.59 | 59, 2.52 | >60, 2.64 | 3 |
| 15 | 2.77 | 31, 2.51 | 48, 2.51 | 23, 2.51 | 3 |
| 16 | 2.76 | 52, 2.49 | 52, 2.51 | 23, 2.52 | 3 |
| 17 | 2.77 | 30, 2.46 | 52, 2.51 | 23, 2.56 | 3 |
| 18 | 2.76 | 33, 2.55 | >60, 2.61 | 23, 2.51 | 3 |
| 19 | 2.77 | 29, 2.55 | 47, 2.51 | 23, 2.5 | 3 |
| 20 | 2.76 | 41, 2.54 | >60, 2.61 | 23, 2.5 | 3 |

## What this does not show

- Nothing about full-wave solvers: the channel is the analytic stand-in.
- Nothing about a task, band or substrate other than this one.
- Nothing about history from another version of the tool: every history here was made by the version that was warm-started, moments earlier.
- Nothing about a history larger than 360 evaluations.
- A point's cost moves with its position in a run (by up to 0.0756 here), so single evaluations cannot be compared to the last digit.
