"""V1 sends the official metrics list from the loaded catalog with each question."""
from agent.v1_engine import official_metrics_line


def test_official_metrics_line_lists_catalog_metrics_including_new_ones():
    policy = {"metrics": {"sales_lift": {}, "gross_margin": {}, "promo_net_sales": {}}}
    line = official_metrics_line(policy)
    assert line.startswith("OFFICIAL_METRICS")
    assert "promo_net_sales" in line
    assert official_metrics_line({}) == "OFFICIAL_METRICS (from the metric catalog): none"
