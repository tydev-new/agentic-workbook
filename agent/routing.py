"""Map a workbook prompt onto one governed intent.

The match is deliberate and boring. The model may explain a result later.
It does not choose the metric, the exclusion window, or the chart type.
"""

from __future__ import annotations

from agent.catalog import PROMOS, Promotion


def _text(prompt: str) -> str:
    return " ".join((prompt or "").lower().split())


def route_intent(prompt: str) -> str:
    text = _text(prompt)
    if any(
        phrase in text
        for phrase in (
            "shrink yoy",
            "yoy shrink",
            "year over year shrink",
            "shrink by region",
            "shrink drivers",
            "exception",
        )
    ):
        return "shrink_yoy"
    if "shrink" in text and not any(word in text for word in ("promo", "lift", "margin")):
        if any(word in text for word in ("trend", "monthly", "18-month", "18 month", "over time")):
            return "monthly_trend"
        return "shrink_yoy"
    named_promo = _mentions_promo(text)
    wants_top = any(
        phrase in text
        for phrase in ("top 12", "top sku", "by margin", "gross margin", "sku performance")
    )
    wants_trend = any(
        phrase in text for phrase in ("trend", "18-month", "18 month", "monthly", "over time")
    )
    if wants_top and not named_promo:
        return "top_skus_performance"
    if wants_trend and not named_promo:
        return "monthly_trend"
    return "promo_performance"


def trend_metric(prompt: str) -> str:
    text = _text(prompt)
    if "shrink" in text:
        return "shrink"
    return "net_sales"


def wants_all_promos(prompt: str) -> bool:
    text = _text(prompt)
    return any(
        phrase in text
        for phrase in ("all promo", "all 8", "every promo", "promo calendar", "eight promo")
    )


def _mentions_promo(text: str) -> bool:
    if any(word in text for word in ("promo", "promotion", "lift")):
        return True
    for promo in PROMOS:
        if promo.name.lower() in text or promo.promo_id.lower() in text:
            return True
    return False


def select_promo(prompt: str) -> Promotion | None:
    """Return one promotion, or None when the prompt asks for the full calendar.

    An unnamed promo question resolves to Blueberry Bash, the hero story.
    """
    if wants_all_promos(prompt):
        return None
    text = _text(prompt)
    for promo in PROMOS:
        if promo.promo_id.lower() in text or promo.name.lower() in text:
            return promo
    if "banana" in text:
        return next(promo for promo in PROMOS if promo.promo_id == "PR-2503")
    if "blueberry" in text or "bash" in text:
        return next(promo for promo in PROMOS if promo.promo_id == "PR-2602")
    return next(promo for promo in PROMOS if promo.promo_id == "PR-2602")
