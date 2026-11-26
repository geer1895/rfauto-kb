# Using design-kb next to rfauto

[rfauto](https://github.com/geer1895/rfauto) is a separate tool that tunes
RF designs automatically. design-kb and rfauto are independent projects:
**design-kb neither imports rfauto nor bundles it**, and nothing here needs
rfauto to be installed. What design-kb does have is three built-in
connectors that read the *folders and files rfauto writes*, in its own
terms — because a tuning history is exactly the kind of recorded knowledge
a design library is for.

## What gets read

| Connector | Reads | Yields |
|---|---|---|
| `rfauto_run` | a run folder (recognised by its `meta.json` together with the run's recorded files) | a `design_run` asset: template family, band, substrate, solver channel and fidelity tier, recorded cost and verdict, bounds, integrity — plus its `eval_point` assets and its S-parameter curves |
| `rfauto_point` | the S-parameter table a run records (`sparams.csv` and its look-alikes) | the curve, together with the folder's points |
| `rfauto_knowledge` | the YAML/JSON knowledge files the tool writes | `template`, `rule`, `verified_design`, `sensitivity_ranking`, `recipe` assets |

To use it, register the folders where such runs live as roots and scan:

```bash
dkb root add runs <folder of tuning runs>
dkb scan runs
```

The connector that claims a folder lists its other files as *claimed*: they
are watched for change but never read alone, so a run folder becomes a
handful of assets instead of hundreds of stray file entries.

## What you can then ask

- **`dkb search`** reaches the recorded fields:
  `dkb search --kind eval_point --where template_family=wilkinson_power_divider --where cost<=2`.
- **`dkb prior <template-family>`** returns the historical design points of
  one template family, ranked (band closeness, substrate agreement, solver
  fidelity, recorded cost), each with the run, the trial number and the tool
  revision that produced it. Values are copied from the records; nothing is
  rescaled between bands or substrates. Points from the analytic stand-in
  channel (`fake`) are left out unless you pass `--allow-fake` — they
  validate a pipeline, not a design, and their cost means nothing under
  another tool revision (each point carries the commit of the tool that made
  it).
- **`dkb context "wilkinson @2.4GHz FR-4 hfss"`** reads the question for a
  template family, a frequency, a substrate and a solver tier, then gathers
  the runs, the best points and the passages that speak to the rest — each
  with its origin, within a character budget. The pack warns when the best
  points all sit against a bound of the recorded search box.
- **`dkb promote`** records your judgement that a design is good; promoted
  designs lead the packs.
- Over MCP, the same abilities are the `dkb_prior_pack`, `dkb_context` and
  `dkb_search` tools, so an agent can ask for priors before starting its own
  tuning run.

The library reports what the runs record; it draws no conclusion of its own
about whether a design is good, and a recorded cost is only comparable
within one objective — the packs say so, and list each point's objectives.

## The warm-start benchmark

Whether history actually helps is a measurable question, and the repository
carries the protocol and the runs made so far: see
[benchmarks](benchmarks.md). The honest summary so far: on the one task
measured, with the analytic stand-in channel, starting a tuning run from
historical points saved nothing, and the random-point control did better.
Read the benchmark page before trusting priors to speed anything up.
