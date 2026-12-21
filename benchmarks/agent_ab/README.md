# Agent A/B Benchmark (`benchmarks/agent_ab`)

A minimal, zero-dependency 3-arm A/B evaluation harness for measuring how much
`design-kb` context improves RF design assistance across any model adapter:

- **Arm A (`bare`)**: task description only (no knowledge base context).
- **Arm B (`raw_docs`)**: raw retrieved document snippets truncated to a
  character budget (`raw_char_budget`).
- **Arm C (`compact_kb`)**: compact cited `worked_case` + `acceleration_plan`
  cards capped at `compact_char_budget`.

## Scoring

`score_response(task, text, store=...)` checks four dimensions and keeps all
scores finite in `[0.0, 1.0]`:

1. **Keyword coverage** (`required_keywords`)
2. **Numeric range accuracy** (`numeric_ranges`, parsed from `name: value` or
   `name = value`, rejecting non-finite numbers)
3. **Citation authenticity** (`[cite: <asset_id>]` verified against the store
   or context asset IDs; fabricated IDs fail and trigger a hallucination flag)
4. **Hallucination markers** (`forbidden_hallucinations` plus default
   overclaim phrases)

## Usage (Mock Adapter, Offline / CI)

```python
from benchmarks.agent_ab import ABTask, MockAdapter, run_ab

tasks = [
    ABTask(
        task_id="wilkinson-kickoff",
        template="wilkinson_power_divider",
        question="Recommend starting arm_len_mm and key tuning rule.",
        required_keywords=("arm_len_mm",),
        numeric_ranges={"arm_len_mm": (17.5, 21.0)},
    )
]
report = run_ab(tasks, MockAdapter(), store=store)
print(report["summary"], report["lift"])
```

## Usage (OpenAI-Compatible Local Endpoint)

```python
from benchmarks.agent_ab import OpenAICompatAdapter, run_ab

adapter = OpenAICompatAdapter(
    base_url="http://localhost:8000/v1",
    model="your-local-model",
)
report = run_ab(tasks, adapter, store=store)
```

No extra packages are required; `OpenAICompatAdapter` uses the standard
library `urllib.request`.
