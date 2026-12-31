"""Reuse deterministic synthetic results during offline tests."""

from functools import lru_cache, wraps
import sys

import pytest


@pytest.fixture(autouse=True, scope="session")
def cache_synthetic_results():
    from agent import answerability
    from evals import run_blueberry_bash_loop

    original_rows = answerability.local_rows
    original_independent = run_blueberry_bash_loop.independent
    cached_rows = lru_cache(maxsize=64)(original_rows)
    cached_independent = lru_cache(maxsize=128)(original_independent)

    @wraps(original_rows)
    def local_rows(promo):
        try:
            hash(promo)
        except TypeError:
            return original_rows(promo)
        return [dict(row) for row in cached_rows(promo)]

    with pytest.MonkeyPatch.context() as patch:
        for name, module in list(sys.modules.items()):
            if module is None or not name.startswith(("agent", "evals", "tests", "test_")):
                continue
            namespace = getattr(module, "__dict__", {})
            if namespace.get("local_rows") is original_rows:
                patch.setattr(module, "local_rows", local_rows)
            if namespace.get("independent") is original_independent:
                patch.setattr(module, "independent", cached_independent)
        yield
    cached_rows.cache_clear()
    cached_independent.cache_clear()
