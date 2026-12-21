"""Three-arm Agent A/B evaluation harness (bare vs raw_docs vs compact_kb).

Zero extra dependencies; supports a purely local ``MockAdapter`` for CI unit
tests as well as an ``OpenAICompatAdapter`` for measuring real local endpoints.
"""

from .harness import (
    ArmResult,
    MockAdapter,
    OpenAICompatAdapter,
    load_tasks,
    run_ab,
    score_response,
)
from .prompts import ARMS, ABTask, ArmName, build_arm_prompt

__all__ = [
    "ARMS",
    "ABTask",
    "ArmName",
    "ArmResult",
    "MockAdapter",
    "OpenAICompatAdapter",
    "build_arm_prompt",
    "load_tasks",
    "run_ab",
    "score_response",
]
