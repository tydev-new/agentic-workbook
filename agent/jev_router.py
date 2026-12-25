"""Optional System One path router and out-of-scope stop gate.

Jev runs only when JEV_ROUTER_ENABLED is truthy and an OpenRouter key is
available. Otherwise the deterministic Python router stays in charge.
The API key is never logged or copied into a result.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from agent.catalog import PROMOS
from agent.path_router import PathDecision, _explicit_metric, route_path
from agent.report_catalog import exact_promos, load_report

DEFAULT_MODEL = "typesafe/jev-1.16"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_PLAIN_CODE_CONFIDENCE = 0.90
DEFAULT_OOS_STOP_THRESHOLD = 0.90
DEFAULT_TIMEOUT_SECONDS = 8.0

Transport = Callable[[str, str, dict, float], dict]


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def _float_env(name: str, fallback: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        value = float(raw)
    except ValueError:
        return fallback
    return value


def jev_enabled(api_key: str | None = None) -> bool:
    if not _truthy(os.environ.get("JEV_ROUTER_ENABLED")):
        return False
    key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")
    return bool(str(key).strip())


def oos_stop_threshold() -> float:
    return _float_env("JEV_OOS_STOP_THRESHOLD", DEFAULT_OOS_STOP_THRESHOLD)


def plain_code_confidence() -> float:
    return _float_env("JEV_PLAIN_CODE_CONFIDENCE", DEFAULT_PLAIN_CODE_CONFIDENCE)


def should_stop_out_of_scope(jev_result: dict | None, threshold: float | None = None) -> bool:
    if not isinstance(jev_result, dict) or jev_result.get("error"):
        return False
    score = jev_result.get("has_out_of_scope")
    if not isinstance(score, (int, float)):
        return False
    limit = DEFAULT_OOS_STOP_THRESHOLD if threshold is None else float(threshold)
    return float(score) >= limit


def out_of_scope_stop() -> dict:
    return {
        "decision": "STOP",
        "reason": "jev_out_of_scope_gate",
        "metric": None,
        "metric_label": "approved rulebook",
        "message": (
            "Part of this question is outside the approved rulebook. "
            "No official answer was returned, and no preview was created."
        ),
        "evidence": [],
        "preview": None,
        "apply_enabled": False,
        "writes": [],
        "charts": [],
        "highlights": [],
        "loop": {"lookups": 0, "cap": 4, "tools": [], "refused": []},
        "model_explanation": None,
    }


def _prior_turns(history: list | None) -> list[str]:
    turns = []
    for turn in history or []:
        if isinstance(turn, dict) and turn.get("role") == "user":
            text = str(turn.get("content") or "").strip()
            if text:
                turns.append(text)
    return turns


def _questions() -> dict:
    spec = load_report()
    metrics = ", ".join(spec["metrics"])
    promos = ", ".join(f"{promo.promo_id} {promo.name}" for promo in PROMOS)
    grounding = (
        f"Approved metrics: {metrics}. Catalog promotions: {promos}. "
        "The standard period is the promotion promo window."
    )
    return {
        "path": {
            "type": "choice",
            "instructions": (
                "Choose the lightest valid answering path for this grocery promotion question. "
                + grounding
            ),
            "criteria": {
                "plain_code": (
                    "The question explicitly names one catalog promotion, one approved metric, "
                    "and the standard promo window, with no negation or ambiguity."
                ),
                "single_model": (
                    "Casual wording, shorthand, or a typo needs one structured parse for a single approved metric."
                ),
                "full_loop": (
                    "The question combines promotions, asks for a breakdown, or needs bounded read-only lookups."
                ),
            },
        },
        "has_out_of_scope": {
            "type": "noul",
            "instructions": (
                "Does the question, including any second clause or follow-up, ask for an unapproved metric, "
                "a store-level breakdown, a future recommendation or advice, or a time window other than "
                "the standard promo window? " + grounding
            ),
        },
        "has_negation": {
            "type": "noul",
            "instructions": (
                "Does the question exclude or negate any promotion, region, or metric? " + grounding
            ),
        },
    }


def build_request(prompt: str, history: list | None = None, model: str | None = None) -> dict:
    return {
        "model": model or os.environ.get("JEV_MODEL", "").strip() or DEFAULT_MODEL,
        "state": {"prompt": prompt, "prior_user_turns": _prior_turns(history)},
        "questions": _questions(),
    }


def _post(url: str, api_key: str, payload: dict, timeout: float) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("decisions response was not an object")
    return data


def _answer_map(payload: dict) -> dict:
    answers = payload.get("answers")
    return answers if isinstance(answers, dict) else {}


def _choice(answer: Any) -> tuple[str | None, float]:
    if not isinstance(answer, dict):
        return None, 0.0
    choice = answer.get("choice")
    confidence = answer.get("confidence")
    if not isinstance(confidence, (int, float)):
        probabilities = answer.get("probabilities") if isinstance(answer.get("probabilities"), dict) else {}
        confidence = probabilities.get(choice, 0.0) if isinstance(choice, str) else 0.0
    if not isinstance(choice, str):
        return None, 0.0
    return choice, float(confidence or 0.0)


def _noul(answer: Any) -> float:
    if isinstance(answer, dict) and isinstance(answer.get("noul"), (int, float)):
        return float(answer["noul"])
    if isinstance(answer, (int, float)):
        return float(answer)
    return 1.0


def parse_result(payload: dict, latency_ms: float) -> dict:
    answers = _answer_map(payload)
    choice, confidence = _choice(answers.get("path"))
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    cost = usage.get("cost")
    return {
        "path_choice": choice,
        "path_confidence": confidence,
        "has_out_of_scope": _noul(answers.get("has_out_of_scope")),
        "has_negation": _noul(answers.get("has_negation")),
        "latency_ms": round(latency_ms, 3),
        "cost_usd": float(cost) if isinstance(cost, (int, float)) else 0.0,
        "error": False,
    }


def _clean_plain_code(prompt: str, history: list | None) -> PathDecision | None:
    text = " ".join((prompt or "").lower().split())
    prior = " ".join(
        str(turn.get("content") or "")
        for turn in (history or [])
        if isinstance(turn, dict) and turn.get("role") == "user"
    )
    prior = " ".join(prior.lower().split())
    named = exact_promos(text)
    if len(named) != 1 and prior and not named:
        named = exact_promos(prior)
    metric = _explicit_metric(text) or (_explicit_metric(prior) if prior else None)
    spec = load_report()
    if len(named) != 1 or metric not in spec["metrics"]:
        return None
    return PathDecision("plain_code", "jev_plain_code", metric, named[0].promo_id)


def apply_policy(prompt: str, history: list | None, jev_result: dict) -> PathDecision:
    choice = jev_result.get("path_choice")
    confidence = float(jev_result.get("path_confidence") or 0.0)
    oos = float(jev_result.get("has_out_of_scope") or 0.0)
    negation = float(jev_result.get("has_negation") or 0.0)
    clean = _clean_plain_code(prompt, history)
    if (
        choice == "plain_code"
        and confidence >= plain_code_confidence()
        and oos < 0.20
        and negation < 0.20
        and clean is not None
    ):
        return clean
    if choice == "full_loop" or negation >= 0.50:
        return PathDecision("full_loop", "jev_full_loop")
    return PathDecision("single_model", "jev_single_model")


def decide_path(
    prompt: str,
    history: list | None = None,
    api_key: str | None = None,
    transport: Transport | None = None,
) -> tuple[PathDecision, dict | None]:
    """Return a path decision and optional Jev telemetry.

    Disabled or missing-key calls fall back to the deterministic router.
    Any Jev HTTP, timeout, or parse error fails safe to single_model.
    """
    if not jev_enabled(api_key):
        return route_path(prompt, history), None
    key = (api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")).strip()
    base = os.environ.get("JEV_BASE_URL", "").strip() or os.environ.get("OPENROUTER_BASE_URL", "").strip() or DEFAULT_BASE_URL
    url = base.rstrip("/") + "/decisions"
    timeout = _float_env("JEV_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    started = time.perf_counter()
    try:
        payload = (transport or _post)(url, key, build_request(prompt, history), timeout)
        result = parse_result(payload, (time.perf_counter() - started) * 1000)
        if result.get("path_choice") not in {"plain_code", "single_model", "full_loop"}:
            raise ValueError("decisions response missed a path choice")
        return apply_policy(prompt, history, result), result
    except Exception:
        latency = (time.perf_counter() - started) * 1000
        failed = {
            "path_choice": None,
            "path_confidence": 0.0,
            "has_out_of_scope": None,
            "has_negation": None,
            "latency_ms": round(latency, 3),
            "cost_usd": 0.0,
            "error": True,
        }
        return PathDecision("single_model", "jev_unavailable"), failed
