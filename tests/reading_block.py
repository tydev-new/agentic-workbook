"""Build READING blocks for offline V1 tests."""


def reading_block(
    items,
    metrics,
    operation="single",
    excluded=None,
    breakdown="none",
    period="default",
    filters="none",
    followup="none",
    advice="no",
    ambiguous="none",
    unanswered="none",
    rank_order="none",
    extra_lines=None,
):
    included = items if isinstance(items, str) else ", ".join(items)
    metric_text = metrics if isinstance(metrics, str) else ", ".join(metrics)
    operation_text = operation if isinstance(operation, str) else ", ".join(operation)
    excluded_text = "none" if not excluded else (", ".join(excluded) if not isinstance(excluded, str) else excluded)
    lines = [
        "READING",
        f"items_included: {included}",
        f"items_excluded: {excluded_text}",
        f"metrics: {metric_text}",
        f"operation: {operation_text}",
        f"breakdown: {breakdown}",
        f"period: {period}",
        f"filters: {filters}",
        f"followup: {followup}",
        f"advice_requested: {advice}",
        f"ambiguous: {ambiguous}",
        f"unanswered: {unanswered}",
        f"rank_order: {rank_order}",
    ]
    if extra_lines:
        lines.extend(extra_lines)
    lines.append("END_READING")
    return "\n".join(lines)


def with_reading(answer, block):
    text = answer or ""
    if "END_READING" in text:
        return text
    return (text + "\n" + block).strip()
