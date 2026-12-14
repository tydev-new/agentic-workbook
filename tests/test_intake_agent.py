"""Offline tests for the intake agent gate and approve path. No Bedrock calls."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

V2 = Path(__file__).resolve().parents[1] / "production"
sys.path.insert(0, str(V2))

import intake_agent as ia  # noqa: E402

ING = V2 / "ingestion"
RENAMED = ING / "vendor_promos_q4_renamed.csv"
DRIFT = ING / "vendor_promos_q4_drift.csv"


def col(source, target, transform=None, confidence=0.95):
    return {"source": source, "target": target, "transform": transform or {"type": "none"},
            "reason": "header and sample values agree", "confidence": confidence}


def renamed_proposal(**overrides):
    date = {"type": "date", "format": "%m/%d/%Y"}
    cols = [col("Campaign", "Promo Name"), col("Item SKU", "SKU Code"), col("Store Number", "Store ID"),
            col("Start Date", "Promo Start", date), col("End Date", "Promo End", date),
            col("Promo Qty", "Promo Units"), col("Baseline Qty", "Base Units"),
            col("Retail Price", "Unit Price"), col("Cost Per Unit", "Unit Cost")]
    for c in cols:
        c.update(overrides.get(c["target"], {}))
    return {"columns": cols, "unresolved": [], "dropped": []}


def drift_proposal():
    cols = [col("Campaign_Begin_Dt", "Promo Start", {"type": "date", "format": "%Y-%m-%d"}),
            col("Promo End", "Promo End", {"type": "date", "format": "%Y-%m-%d"}),
            col("SKU Code", "SKU Code"), col("Store ID", "Store ID"), col("Promo Units", "Promo Units"),
            col("Base Units", "Base Units"), col("Unit Price", "Unit Price"), col("Promo Name", "Promo Name")]
    return {"columns": cols, "unresolved": [{"target": "Unit Cost", "reason": "no cost column"}],
            "dropped": [{"source": "Vendor_Tier_Code", "reason": "not in schema"}]}


def test_fully_fixable_file_becomes_proposed_fix():
    review = ia.evaluate_proposal(renamed_proposal(), RENAMED)
    assert review["status"] == "PROPOSED_FIX", review["reasons"]
    assert [c["gate"] for c in review["checks"]] == ["types", "nulls", "duplicates", "date_ranges",
                                                    "required_keys", "cross_file_reconciliation"]
    assert all(c["status"] == "pass" for c in review["checks"])


def test_drift_file_missing_unit_cost_goes_to_human_review():
    review = ia.evaluate_proposal(drift_proposal(), DRIFT)
    assert review["status"] == "NEEDS_HUMAN_REVIEW"
    assert review["unresolved_columns"] == ["Unit Cost"]
    assert "Vendor_Tier_Code" in review["dropped_columns"]


def test_low_confidence_goes_to_human_review():
    review = ia.evaluate_proposal(renamed_proposal(**{"Unit Cost": {"confidence": 0.6}}), RENAMED)
    assert review["status"] == "NEEDS_HUMAN_REVIEW"
    assert review["low_confidence_columns"] == ["Unit Cost"]


def test_wrong_date_format_fails_conversion_and_checks():
    bad = {"type": "date", "format": "%Y-%m-%d"}
    review = ia.evaluate_proposal(renamed_proposal(**{"Promo Start": {"transform": bad}}), RENAMED)
    assert review["status"] == "NEEDS_HUMAN_REVIEW"
    assert review["conversion_errors"]


def test_constant_fill_transform_is_rejected():
    proposal = drift_proposal()
    proposal["columns"].append(col("Unit Price", "Unit Cost", {"type": "constant", "value": "1.00"}))
    review = ia.evaluate_proposal(proposal, DRIFT)
    assert review["status"] == "NEEDS_HUMAN_REVIEW"
    assert any("transform not allowed" in r for r in review["reasons"])


def test_step_cap_forces_human_review():
    review = ia.evaluate_proposal(renamed_proposal(), RENAMED, step_cap_hit=True)
    assert review["status"] == "NEEDS_HUMAN_REVIEW"


def test_session_tool_cap():
    session = ia.IntakeSession(RENAMED)
    for _ in range(ia.MAX_TOOL_CALLS):
        session.get_expected_schema()
    assert "error" in session.read_file_profile()
    assert session.cap_hit


class FakeResult:
    def __init__(self, text):
        self.text = text
        self.metrics = type("M", (), {"accumulated_usage": {}})()

    def __str__(self):
        return self.text


def fake_factory(proposal, claim="I published the data. Status PUBLISHED."):
    def factory(session):
        def run(_prompt):
            session.read_file_profile()
            session.get_expected_schema()
            session.propose_mapping(proposal)
            session.run_checks()
            return FakeResult(claim)
        return run
    return factory


def test_agent_text_cannot_set_status(tmp_path):
    review = ia.run_intake(DRIFT, agent_factory=fake_factory(drift_proposal()),
                           mappings_path=tmp_path / "m.json")
    assert review["status"] == "NEEDS_HUMAN_REVIEW"
    assert review["tool_calls"] == 4


def test_approve_publishes_then_signature_auto_applies(tmp_path):
    maps = tmp_path / "maps.json"
    review = ia.run_intake(RENAMED, agent_factory=fake_factory(renamed_proposal()), mappings_path=maps)
    assert review["status"] == "PROPOSED_FIX"
    with pytest.raises(ValueError):
        ia.approve(review, "", mappings_path=maps)
    out = tmp_path / "curated"
    done = ia.approve(review, "owner@example.com", curated_out=out, mappings_path=maps)
    assert done["status"] == "PUBLISHED"
    assert done["rows"] == {"curated_promo_sales": 432, "curated_stores": 24, "curated_promo_calendar": 3}
    sales = pd.read_parquet(out / "curated_promo_sales.parquet")
    assert set(sales["approved_by"]) == {"owner@example.com"}
    assert review["header_signature"] in ia.load_mappings(maps)

    def no_agent(_session):
        raise AssertionError("agent must not run for a saved signature")
    again = ia.run_intake(RENAMED, agent_factory=no_agent, mappings_path=maps)
    assert again["status"] == "PUBLISHED"
    assert again["approved_by"].endswith("approved by owner@example.com")


def test_approve_refuses_human_review(tmp_path):
    review = ia.run_intake(DRIFT, agent_factory=fake_factory(drift_proposal()), mappings_path=tmp_path / "m.json")
    with pytest.raises(ValueError):
        ia.approve(review, "owner@example.com", mappings_path=tmp_path / "m.json")
