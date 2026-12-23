# Search and retrieval

## How ranking works

A free-text query is split into index terms (English words, numbers kept
whole — `2.4`, `1e-3` — and CJK text as single characters plus adjacent
pairs). Stop words (`the`, `of`, `在`, `的`, ...) are dropped, so "the width
of the arm" asks for two things.

Every asset is ranked first **by how many of the query's terms it holds**
(`coverage`), and among equals by bm25 — title weighted most, then tags, then
body. A passage that lacks one word of your question is not refused: it comes
back, lower, and each hit says `coverage: 0.75` (or `2/3 words`). A caller
who needs every word asks for `--min-coverage 1`.

The last word of an open-ended query gets a prefix match, so `wilkins` finds
`wilkinson`. Query it with a trailing space to switch that off.

`total` in a result counts **every asset holding at least one** of the
query's words. For common words that number is large by design; it is the
pool the ranking picked from, not the number of answers. Page with
`--offset`, or narrow (below).

## Following the relations (`--graph`)

A search ranks what matches the words. `--graph` (MCP: `graph_expand`) also
walks the relations from the best hits: a rule to the runs that fired on it
and the family it is written for, a run to its template, its trials and its
curve, a trial back to its run. The walk is Personalized PageRank over the
relations in both directions (see
[Architecture](architecture.md#relations)).

What it reaches is returned **besides** the hits, as a `linked` list (at most
four). The ranking of the hits is not touched. An earlier design let the linked
items take the last places of the result, and on a real library that pushed
out hits that answered the question, so it was changed. Each linked item
carries `retrieval_mode: "graph"` and a `graph` block with the score, the
number of hops and the path, the relations walked and the ids along the way,
so a reader can see why it came back. Filters (`--kind`, `--root`) apply to the
linked items as well. A design note that takes part is reached through its
evidence and comes back as kind `design_note`, with its quotes on it.

It is off by default, and `dkb eval` measures the ranking only.

## Copies of one text

A data lake holds many documents several times — mirrored folders,
generated snapshots, regenerated documentation. Without help, copies of one
passage take several of the top places and push out other sources; measured
on a real library, that alone lost three of 32 evaluation questions.

Two things fold them. Always on: passages of one kind that share their first
300 characters are one candidate. After `dkb dedup mark` (see
[Architecture](architecture.md#copies)): every asset the near-duplicate pass
found to be a copy of another folds into one candidate, whichever list it
came from — word, vector or alias — so copies never take more than one place.
The copy that ranked best is the hit; on it, `canonical_id` names the asset
that stands for the family, `copies` lists the other assets (ids, at most ten)
and `copy_count` says how many there are. A page stays full: more is ranked
than asked for and the fold happens before the page is cut.

An evaluation case is answered by a copy of what it expects that carries the
very same text; a near copy, whose text differs, answers only where the case
pins the passage it asks for and the hit itself carries it.

## Structured filters

`--where` adds conditions on the JSON fields of an asset, repeatable:

```
--where template_family=wilkinson_power_divider   # equality (text)
--where real_solver=true                          # booleans
--where cost<=2                                   # numeric comparison: >= <= > <
--where f0_ghz>=2                                 # (the right side must be a number)
--where fidelity_tier!=fake                       # inequality; missing counts as matching
--where heading_path:臂长                          # contains (string or array member)
--where outcome."s11_db_max@2.3-2.5"<=-15         # quote a key that has dots
```

Filters combine with free text and with each other. `--kind` keeps asset
kinds (`section`, `table`, `design_run`, `eval_point`, `s_param`, ...),
`--root` limits to roots by name, `--ext` to file extensions.

`dkb stats --by FIELD` counts what a filter matches, grouped by one field;
assets lacking the field are counted under `(not recorded)`, so the counts
add up to the total.

## The evaluation set (`dkb eval`)

A set is a YAML list of cases. A case is a question and what must come back
for it to count as answered:

```yaml
- query: isolation resistor placement
  expect:
    file: handbook/dividers.md        # part of a file's path in the library
    kind: section                     # all lines are optional; all given must match
    locator: s2
    text: "0.5 mm"                    # looked for in the asset's own text
    not_file: handbook/couplers.md    # a look-alike that must not rank above it;
                                      # if it does, the case is failed
- query: dimension drawing
  extras: [bs4]                       # needs this importable module; when it is
  expect: {file: datasheets/divider_datasheet.html, kind: figure}
```

The case is answered when one of the first `k` hits (default 5) matches every
`expect` line given. A set earns its score only if it is hard: `dkb demo`
writes, next to its sample files, a set whose look-alike case fails when the
wrong document outranks the right one.

A case may also name further passages that would partly answer it, each with
a grade from 1 to 3 (the required `expect` counts as grade 3):

```yaml
- query: isolation resistor placement
  expect: {file: datasheets/divider_datasheet.html, text: "0.5 mm"}
  relevant:
    - {expect: {file: handbook/dividers.md, text: "within 0.5 mm"}, grade: 2}
    - {expect: {file: handbook/dividers.md, text: "resistor"}, grade: 1}
```

The grades feed nDCG@k and MAP. They never turn a miss into a hit: a case is
still only *passed* by its required `expect`. With one target — every case
that lists no `relevant` passages — nDCG@k is exactly `1/log2(rank+1)` and
MAP is exactly MRR. Each listed passage counts once, on the first hit that
carries it, so copies of one passage filling the page change nothing. The latency of
each search call is taken after one warm-up call and reported per case (`ms`)
and as `latency_ms_p50` / `latency_ms_p95` over the scored cases.

`dkb eval --set eval.yaml --k 5 --min-recall 0.9` reports `recall@k`, MRR,
nDCG@k, MAP and the latency percentiles. Exit codes: 0 at or above the mark,
1 below it, 2 when the set file cannot be read or parsed. A case whose
`extras` are missing is reported as `skipped` and never counted as passed; a
set in which nothing could be scored reports that instead of a score.

Two runs over the same set are compared without a library at all:
`dkb eval --diff baseline.json current.json` reads two saved `--json`
reports, prints every case whose rank or pass state moved (`up` / `down` /
`same` / `new` / `gone`) and the delta of every summary metric, and exits 1
when recall@k went down.

Beyond the demo's 20 cases, a 22-case set over PDF, EPUB, DOCX, DOC, PPTX,
XLSX, SVG and pictures scored recall@5 1.00 and MRR 0.79 on a library that
also held simulation runs and logs — with the caveats in
[Limits](limits.md).

## Similar assets and hybrid search (optional)

`dkb embed` gives every text asset a vector; `dkb similar "…"` returns the
nearest by cosine. Without configuration this uses the built-in word-hashing
encoder (no download, no model); a local ONNX sentence-embedding model
(`design-kb[vectors]`) can be configured under `[models] vector_encoder`. See
[the model layer](models.md).

When `[models] vector_encoder` is set and vectors are embedded, `dkb search`
and `dkb eval` (under the default `--mode auto`) deduplicate identical long
passage clones and combine word and vector search by coverage-squared
reciprocal rank fusion (`--mode word` forces word-only search, and
`--mode vector` searches vectors only). When `[models] reranker` also points to
a local ONNX cross-encoder folder, hybrid candidates are rescored before ranking
(pass `--no-rerank` to `dkb eval` to ablate). Bilingual RF/EM domain synonym
expansion adds controlled alias candidates unless `--no-expand` is passed or
`--min-coverage` is set above 0. Passing `--min-coverage` above 0
always enforces strict word coverage.

With a reranker, it reads the best 16–24 candidates and the final order is
`0.85 × reranker score + bonus − penalty`:

- the bonus for word coverage is absolute for a hit on every word of the
  question, and proportional to the reranker's confidence for partial
  coverage and for alias hits. It used to be absolute for all of them, and
  wherever the reranker found nothing strongly relevant it outweighed the
  reranker: pieces of one scratch dump that matched half the words outranked
  a rule the reranker liked four to eighty times more;
- registry-dump records and stand-in-channel runs carry a small penalty, as
  weak evidence of what was designed — the prior pack and the spec finder
  already leave the stand-in channel out;
- when nothing in that pool scores 0.12 with the reranker, the next
  candidates in the fused order are read too, up to two more pools. A fixed
  pool kept an answer 38 places down the fused order from ever being read,
  although the reranker scored it at 0.26 where the best of the pool was
  0.08. This costs time only for a question that nothing matches strongly
  (up to three pools), and it promotes the best of a weak pool, which is not
  always the right answer.

Measured on a real library of 165,000 assets (hybrid, encoder and reranker
on the CPU), a 32-question set over the user's own files: recall@5 0.9375
and MRR 0.7729 before these three rules, 0.9688 and 0.8198 with them; a
22-question set over sample files stayed at 1.0000 and 0.8788 with no case
moved.

The vectors themselves are looked up through the index named under
`[models] vector_index`. Empty (the default) is the exact in-memory scan while
the encoder has at most 200,000 vectors, and an approximate index above that.
That threshold is where measurement stopped being in favour of the exact scan,
not where the approximate one was measured: on a real library of 31,864 vectors
in 1024 dimensions the exact scan answered in 2.6–3.4 ms, an HNSW graph
(`usearch`) was only 1.75 times faster and missed 6–9% of the top ten on real
questions, and `sqlite-vec` was exact but a hundred times slower. Name a
backend explicitly to use it at any size (`"usearch"`, `"sqlite-vec"`, both
from the `ann` extra; `"flat"` is always the exact scan). A search filtered to
a small set of assets (at most 2,000 ids and 2% of the index) reads exactly
those vectors instead of searching any index. Index files live under
`<library>/index/` with a health sidecar; when the sidecar no longer describes
the vectors table — added, changed or deleted vectors, another encoder or
dimension, a damaged file — the index is rebuilt from the table on the next
search. The exact scan writes nothing.

## Retrieval Engines & Measured Stress Guidance (`v2.9.0`)

Beyond hybrid BM25/FTS5 + dense vector search, `design-kb` ships four pure-stdlib
domain retrieval paths (all hard-excluding `roots.nda = 1` and marking outputs
`derived=True, not_a_solver_result=True, is_health_verdict=False`):

- **PAA / SAX + `IvfPqWaveformIndex` (`waveforms.py`)**: lower-bound pruning for S-parameter curves.
- **`RoaringBitmap` + `FilteredHnswBackend` (`vector_index.py`)**: in-graph predicate filtering to
  avoid recall collapse at high selectivity (`5%` tested in Wave W21 stress benchmark).
- **`em_manifold` (`em_manifold.py`)**: materialized bucketed 9-D retrieval with `O(Δ)` incremental updates.
- **Federated Physics & Literature (`physics_factory_index.py`)**: combines `rfauto.physics_factory.v1`
  fingerprints with papers/equations; see `docs/benchmarks.md` for real `N = 100,000` measured
  latencies (FTS5 `p95 = 0.283 ms` vs full-table federated scan `p95 = 3,674.875 ms`).
