"""Per-run structured traces for the flagged answering path."""

from __future__ import annotations

import time
from typing import Any

from agent.pricing import estimate_usd

NODES = ("routing", "planning", "lookups", "policy_check")
PATHS = ("plain_code", "single_model", "full_loop")


class RunTrace:
    """Mutable trace for one question. Times are milliseconds."""

    def __init__(self) -> None:
        self.path = "full_loop"
        self.model_id = "none"
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.model_calls = 0
        self.escalated = False
        self.jev = None
        self.jev_planner = None
        self.latency_ms = {name: 0.0 for name in NODES}
        self.latency_ms["total"] = 0.0
        self._started = time.perf_counter()
        self._marks: dict[str, float] = {}

    def start(self, node: str) -> None:
        self._marks[node] = time.perf_counter()

    def stop(self, node: str) -> None:
        began = self._marks.pop(node, None)
        if began is None:
            return
        elapsed = (time.perf_counter() - began) * 1000
        self.latency_ms[node] = round(self.latency_ms.get(node, 0.0) + elapsed, 3)

    def record_jev(self, result: dict | None) -> None:
        if isinstance(result, dict):
            self.jev = result

    def record_jev_planner(self, result: dict | None) -> None:
        if isinstance(result, dict):
            self.jev_planner = result

    def add_usage(
        self,
        model_id: str | None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
    ) -> None:
        if model_id and model_id != "none":
            self.model_id = model_id
        self.input_tokens += int(input_tokens or 0)
        self.output_tokens += int(output_tokens or 0)
        self.cached_tokens += int(cached_tokens or 0)
        self.model_calls += 1

    def finish(self, result: dict[str, Any] | None = None) -> dict[str, Any]:
        self.latency_ms["total"] = round((time.perf_counter() - self._started) * 1000, 3)
        payload = {
            "path": self.path if self.path in PATHS else "full_loop",
            "latency_ms": {
                "routing": self.latency_ms.get("routing", 0.0),
                "planning": self.latency_ms.get("planning", 0.0),
                "lookups": self.latency_ms.get("lookups", 0.0),
                "policy_check": self.latency_ms.get("policy_check", 0.0),
                "total": self.latency_ms.get("total", 0.0),
            },
            "model_id": self.model_id or "none",
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "estimated_usd": estimate_usd(
                self.model_id, self.input_tokens, self.output_tokens, self.cached_tokens
            ),
            "model_calls": self.model_calls,
            "escalated": bool(self.escalated),
            "decision": None if result is None else result.get("decision"),
            "reason": None if result is None else result.get("reason"),
        }
        if isinstance(self.jev, dict):
            payload["jev_latency_ms"] = self.jev.get("latency_ms")
            payload["jev_cost_usd"] = self.jev.get("cost_usd")
            payload["jev_has_out_of_scope"] = self.jev.get("has_out_of_scope")
            payload["jev_has_negation"] = self.jev.get("has_negation")
            payload["jev_path_confidence"] = self.jev.get("path_confidence")
        if isinstance(self.jev_planner, dict):
            payload["jev_planner"] = {
                "latency_ms": self.jev_planner.get("latency_ms"),
                "tokens": self.jev_planner.get("tokens"),
                "estimated_usd": self.jev_planner.get("estimated_usd"),
                "used": self.jev_planner.get("used"),
                "operation": self.jev_planner.get("operation"),
                "confidence": self.jev_planner.get("confidence"),
                "fallback": self.jev_planner.get("fallback"),
                "error": self.jev_planner.get("error"),
                "choices": self.jev_planner.get("choices"),
            }
        return payload


def attach_trace(result: dict[str, Any], trace: RunTrace) -> dict[str, Any]:
    """Copy the finished trace onto the result. Official numbers stay unchanged."""
    if not isinstance(result, dict):
        result = {"decision": "STOP", "reason": "source_unavailable", "message": "", "writes": []}
    result["trace"] = trace.finish(result)
    return result


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(item) for item in values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return round(ordered[low] * (1 - weight) + ordered[high] * weight, 3)
