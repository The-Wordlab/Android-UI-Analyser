"""An app refusing because a daily allowance is used up is a test-account condition.

Measured on a real run: an image edit answered "the image limit has been reached" because earlier
runs had spent that device's allowance. Both judges failed it, and a clean retry, which met the
same spent allowance, confirmed a critical failure the product did not have.
"""

from __future__ import annotations

import asyncio
from typing import Any

from experiments.aua_controller.judgement import judge_outcome


class _Decider:
    """Captures the payload instead of answering it."""

    max_tokens = 2048

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def decide(self, **kwargs: Any) -> Any:
        self.seen.append(kwargs)
        return {"result": {"verdict": "unverified", "confidence": 0.5, "reasons": []}}


def _instructions(stance: str) -> str:
    decider = _Decider()
    final = {"observation": {"screen": {"package": "com.example.app"}, "meta": {"fingerprint": "fp"},
                             "elements": []}}
    asyncio.run(judge_outcome(decider, goal="Edit the image", final_frame=final, stance=stance))
    return decider.seen[0]["instructions"]


def test_both_judges_are_told_a_used_up_allowance_is_blocked() -> None:
    for stance in ("neutral", "skeptical"):
        instructions = _instructions(stance)
        assert "usage limit or daily allowance is used up" in instructions
        assert "answer 'blocked'" in instructions


def test_a_criterion_about_the_limit_is_still_judged() -> None:
    assert "unless a criterion is about that limit or its message" in _instructions("neutral")
