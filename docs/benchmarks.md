# Benchmarks

The `benchmarks/` folder holds a paired-experiment protocol and the runs
recorded with it. The question it answers: **when a new tuning run starts
from a few historical points of the same task, does it reach the target in
fewer evaluations than a run that starts cold?**

## The protocol

Three arms on the same task, the same solver channel and the same trial
budget:

- `cold` — plain tuning.
- `prior` — tuning started from the `k` historical points with the lowest
  recorded cost among those that have **not** reached the target. Points
  between the optimum and the target are excluded as well, not just the
  single best: otherwise the "prior" arm would be handed the answer.
- `random` — tuning started from `k` random points of the search box. This
  is the control: a warm run spends its first `k` evaluations on the points
  it was given, so without information in the history it should behave like
  the random arm, and any claim of a saving has to be measured against both.

Details the protocol is strict about:

- **Each pair gets its own history.** The tuned tool has no seed: one shared
  history would make every warm run the same run, trial for trial.
- **`k` follows the tool.** The tool takes at most three points from a
  dataset (the cheapest), so `k` is at most 3 and the carrier holds exactly
  the selected points and no others.
- **Checks after every call.** The run folder exists and holds the number of
  trials asked for; a warm run took the points it was given, as its first
  trials; nothing wrote into the tool's own tree (the write guard counts
  refusals).
- **History must agree with the channel.** A recorded cost moves slightly
  with its position in a run; the benchmark measures that movement and
  accepts a history only within twice it.
- **Targets with a margin.** History points recorded at up to a small
  margin above the target can be excluded too (`--margin`), so "prior"
  cannot win by being handed a point that only just misses.
- **Re-reporting.** A run leaves JSON; a report can be regenerated from it
  without repeating the experiment.

Every call to the tuned tool runs as a separate process in a scratch folder
of its own, with the write guard loaded. Nothing here imports the tuning
tool.

## The runs recorded so far

Both recorded runs use the `wilkinson_power_divider` task on the **analytic
stand-in channel** (`fake`): what they show is that the measurement
pipeline works, not what a full-wave solver would do. 20 pairs each, budget
60 evaluations, target cost ≤ 2.6. Full tables and checks are in
`benchmarks/results/` (`.md` next to each `.json`).

| Run | History | warm-from-history vs cold | vs random control |
|---|---|---|---|
| `wilkinson_2g4_fake` | 3 runs × 20 evaluations per pair | median −5 evaluations (no saving); 8 better / 11 worse of 19 differing pairs, p 0.65 | history later in 13 of 20 pairs, p 0.0074 |
| `wilkinson_2g4_fake_rich_history` | 6 runs × 60 evaluations per pair, margin 0.16 | median −16 evaluations (no saving); 5 better / 14 worse, p 0.064 | history later in 14 of 20 pairs, p 0.064 |

The honest reading: **on this task, warm-starting from historical points
saved nothing, and the random-point control reached the target sooner than
the history-fed arm.** The cold runs reached the target in a median of 37.5
evaluations in both experiments; the history point they were started from
sat above the target in every pair, and no warm run ever arrived at the
target on a point it was given. The shared tail of identical evaluations
after the given points did not reach the target either, which rules out one
boring explanation.

A pilot run (also in `benchmarks/results/`) chose the budget and target
before the pairs. The second experiment repeats the first with a larger
history (360 instead of 60 recorded evaluations per pair) and with a margin
around the target, and comes out the same: no saving.

## What these runs do not show

- Nothing about full-wave solvers: the channel is the stand-in.
- Nothing about a task, band, substrate or tool version other than these.
- Nothing about histories larger than 60 evaluations, or from another
  version of the tuned tool.

Re-running needs an installation of the tuning tool, which this package
neither imports nor bundles; the runner drives it from the command line and
verifies afterwards that its tree was not modified.
