"""Offline tests for the intake agent gate, auto publish, and approve path. No Bedrock calls."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pandas as pd
import pytest

V2 = Path(__file__).resolve().parents[1] / "production"
sys.path.insert(0, str(V2 / "infra"))
sys.path.insert(0, str(V2))

import handler  # noqa: E402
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


def _no_env(monkeypatch):
    monkeypatch.delenv("INTAKE_REQUIRE_APPROVAL", raising=False)


def test_auto_publish_on_proposed_fix(tmp_path, monkeypatch):
    _no_env(monkeypatch)
    maps = tmp_path / "maps.json"
    out = tmp_path / "curated"
    review = ia.run_intake(RENAMED, agent_factory=fake_factory(renamed_proposal(), claim="I published the data."),
                           mappings_path=maps, curated_out=out)
    assert review["status"] == "AUTO_PUBLISHED", review.get("reasons")
    assert review["published"] is True
    assert review["approved_by"] == ia.auto_approved_by()
    assert review["approved_by"].startswith("system:intake_agent_auto")
    assert ia.AUTO_REASON in review["approved_by"]
    assert review["audit"]["action"] == "auto_publish"
    assert review["audit"]["published"] is True
    assert review["audit"]["reason"] == ia.AUTO_REASON
    assert review["rows"] == {"curated_promo_sales": 432, "curated_stores": 24, "curated_promo_calendar": 3}
    sales = pd.read_parquet(out / "curated_promo_sales.parquet")
    assert set(sales["approved_by"]) == {ia.auto_approved_by()}
    assert review["header_signature"] in ia.load_mappings(maps)
    with pytest.raises(ValueError):
        ia.approve(review, "owner@example.com", mappings_path=maps)

    def no_agent(_session):
        raise AssertionError("agent must not run for a saved signature")
    again = ia.run_intake(RENAMED, agent_factory=no_agent, mappings_path=maps)
    assert again["status"] == "PUBLISHED"
    assert "system:intake_agent_auto" in again["approved_by"]


def test_needs_human_review_does_not_publish(tmp_path, monkeypatch):
    _no_env(monkeypatch)
    maps = tmp_path / "maps.json"
    out = tmp_path / "curated"
    review = ia.run_intake(DRIFT, agent_factory=fake_factory(drift_proposal(), claim="Status PUBLISHED."),
                           mappings_path=maps, curated_out=out)
    assert review["status"] == "NEEDS_HUMAN_REVIEW"
    assert review.get("published") is not True
    assert "audit" not in review or review["audit"].get("published") is not True
    assert ia.load_mappings(maps) == {}
    assert not out.exists()
    with pytest.raises(ValueError):
        ia.approve(review, "owner@example.com", mappings_path=maps)


def test_require_approval_waits_for_approve(tmp_path, monkeypatch):
    _no_env(monkeypatch)
    maps = tmp_path / "maps.json"
    out = tmp_path / "curated"
    review = ia.run_intake(RENAMED, agent_factory=fake_factory(renamed_proposal()), mappings_path=maps,
                           curated_out=out, require_approval=True)
    assert review["status"] == "PROPOSED_FIX"
    assert review["audit"]["action"] == "held_for_approval"
    assert review["audit"]["published"] is False
    assert ia.load_mappings(maps) == {}
    assert not out.exists()
    with pytest.raises(ValueError):
        ia.approve(review, "", mappings_path=maps)
    done = ia.approve(review, "owner@example.com", curated_out=out, mappings_path=maps)
    assert done["status"] == "PUBLISHED"
    assert done["rows"] == {"curated_promo_sales": 432, "curated_stores": 24, "curated_promo_calendar": 3}
    sales = pd.read_parquet(out / "curated_promo_sales.parquet")
    assert set(sales["approved_by"]) == {"owner@example.com"}

    def no_agent(_session):
        raise AssertionError("agent must not run for a saved signature")
    again = ia.run_intake(RENAMED, agent_factory=no_agent, mappings_path=maps, require_approval=True)
    assert again["status"] == "PUBLISHED"
    assert again["approved_by"].endswith("approved by owner@example.com")


def test_env_require_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("INTAKE_REQUIRE_APPROVAL", "yes")
    maps = tmp_path / "maps.json"
    review = ia.run_intake(RENAMED, agent_factory=fake_factory(renamed_proposal()), mappings_path=maps)
    assert review["status"] == "PROPOSED_FIX"
    assert review["audit"]["published"] is False
    assert ia.load_mappings(maps) == {}


def test_cli_require_approval_flag(tmp_path, monkeypatch):
    seen = {}

    def fake_run(path, **kwargs):
        seen["path"] = path
        seen.update(kwargs)
        return {"status": "PROPOSED_FIX", "reasons": [], "audit": {"action": "held_for_approval", "reason": "wait"}}

    monkeypatch.setattr(ia, "run_intake", fake_run)
    out = tmp_path / "review.json"
    ia._main(["intake", str(RENAMED), "--out", str(out), "--require-approval", "--curated-out", str(tmp_path / "c")])
    assert seen["require_approval"] is True
    assert seen["curated_out"] == str(tmp_path / "c")
    assert json.loads(out.read_text(encoding="utf-8"))["status"] == "PROPOSED_FIX"

    seen.clear()
    ia._main(["intake", str(RENAMED), "--out", str(out)])
    assert seen["require_approval"] is None


class FakeS3:
    def __init__(self, files):
        self.files = files
        self.uploads = []
        self.copies = []
        self.puts = []

    def download_file(self, bucket, key, dest):
        shutil.copy(self.files[key], dest)

    def list_objects_v2(self, **kwargs):
        prefix = kwargs["Prefix"]
        contents = [{"Key": k} for k in self.files if k.startswith(prefix)]
        return {"Contents": contents, "IsTruncated": False}

    def upload_file(self, path, bucket, dest):
        self.uploads.append(dest)

    def copy_object(self, **kwargs):
        self.copies.append(kwargs["Key"])

    def put_object(self, **kwargs):
        self.puts.append(json.loads(kwargs["Body"].decode("utf-8")))


def _landing(tmp_path, vendor_name, vendor_src):
    files = {
        "incoming/" + vendor_name: vendor_src,
        "incoming/" + ia.core.STORES_FILE: ING / ia.core.STORES_FILE,
        "incoming/" + ia.core.CALENDAR_FILE: ING / ia.core.CALENDAR_FILE,
    }
    return files


def test_lambda_auto_publishes_proposed_fix(tmp_path, monkeypatch):
    _no_env(monkeypatch)
    monkeypatch.setenv("CURATED_BUCKET", "curated-example")
    vendor_name = ia.core.VENDOR_FILE
    fake = FakeS3(_landing(tmp_path, vendor_name, RENAMED))
    monkeypatch.setattr(handler, "_s3", lambda: fake)
    review = ia.evaluate_proposal(renamed_proposal(), RENAMED)
    review["proposal"] = renamed_proposal()
    monkeypatch.setattr(handler, "ask_intake_agent", lambda bucket, key: review)
    handler.process_object("raw-example", "incoming/" + vendor_name)
    assert fake.uploads
    assert fake.copies == []
    assert any(name.endswith("curated_promo_sales.parquet") for name in fake.uploads)


def test_lambda_holds_proposed_fix_when_approval_required(tmp_path, monkeypatch):
    monkeypatch.setenv("INTAKE_REQUIRE_APPROVAL", "1")
    monkeypatch.setenv("CURATED_BUCKET", "curated-example")
    vendor_name = ia.core.VENDOR_FILE
    fake = FakeS3(_landing(tmp_path, vendor_name, RENAMED))
    monkeypatch.setattr(handler, "_s3", lambda: fake)
    review = ia.evaluate_proposal(renamed_proposal(), RENAMED)
    monkeypatch.setattr(handler, "ask_intake_agent", lambda bucket, key: review)
    handler.process_object("raw-example", "incoming/" + vendor_name)
    assert fake.uploads == []
    assert fake.copies
    body = fake.puts[0]
    assert body["status"] == "PROPOSED_FIX"
    assert body["audit"]["action"] == "held_for_approval"


def test_lambda_does_not_publish_human_review(tmp_path, monkeypatch):
    _no_env(monkeypatch)
    monkeypatch.setenv("CURATED_BUCKET", "curated-example")
    vendor_name = ia.core.VENDOR_FILE
    fake = FakeS3(_landing(tmp_path, vendor_name, DRIFT))
    monkeypatch.setattr(handler, "_s3", lambda: fake)
    review = ia.evaluate_proposal(drift_proposal(), DRIFT)
    monkeypatch.setattr(handler, "ask_intake_agent", lambda bucket, key: review)
    handler.process_object("raw-example", "incoming/" + vendor_name)
    assert fake.uploads == []
    assert fake.copies
    assert fake.puts[0]["status"] == "NEEDS_HUMAN_REVIEW"
