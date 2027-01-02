"""Rulebook-driven dataset-agnostic guard test for V1 context-path runtime modules.

Derives forbidden dataset terms dynamically from context/shared/access_policy.json
(all declared datasets: grocery, saas, clinic) and context/v1/policy.json catalog,
and also checks AST for hardcoded ID-pattern literals and fallback column-name guess lists.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACCESS_POLICY_PATH = ROOT / "context" / "shared" / "access_policy.json"
V1_POLICY_PATH = ROOT / "context" / "v1" / "policy.json"
RUNTIME_FILES = sorted(
    list((ROOT / "agent").glob("v1_*.py"))
    + [
        ROOT / "agent" / "reading_contract.py",
        ROOT / "agent" / "rulebook.py",
        ROOT / "agent" / "sql_guard.py",
    ]
)

# Ordinary words that legitimately appear in generic code (e.g. AWS region, session store, generic nouns).
GENERIC_ALLOWLIST = {
    "region",
    "store",
    "stores",
    "unit",
    "units",
    "cases",
    "city",
    "plans",
    "account",
    "segment",
    "viewer",
    "product",
    "products",
    "shipments",
    "as_of_utc",
}

ID_PATTERN_LITERAL_RE = re.compile(
    r"(?:\b(?:PR|SKU|PROMO)-\\d|(?:PR|SKU)\|(?=[A-Z])|^(?:PR|SKU)-$)"
)


def extract_rulebook_terms() -> set[str]:
    """Build distinctive dataset terms dynamically from all datasets in access_policy.json."""
    raw = json.loads(ACCESS_POLICY_PATH.read_text(encoding="utf-8"))
    terms: set[str] = set()
    for ds_name, ds in (raw.get("datasets") or {}).items():
        terms.add(ds_name)
        meta = ds.get("datasetMeta") or {}
        for k in ("entityTable", "entityIdColumn", "entityNameColumn", "catalogDateColumn", "factTable", "factDateColumn"):
            v = meta.get(k)
            if isinstance(v, str) and v.strip():
                terms.add(v.strip())
        for tname, cols in (ds.get("tables") or {}).items():
            terms.add(tname)
            for cname in (cols or {}):
                terms.add(cname)
        for rname, rcfg in (ds.get("roles") or {}).items():
            terms.add(rname)
            for val in ((rcfg or {}).get("scope") or {}).get("values") or []:
                terms.add(str(val))
        for dname in (ds.get("derivedMeasures") or {}):
            terms.add(dname)
        for mname in (ds.get("officialMetrics") or {}):
            terms.add(mname)
        for dim_name in (ds.get("breakdownDimensions") or {}):
            terms.add(dim_name)
    if V1_POLICY_PATH is not None and V1_POLICY_PATH.is_file():
        pol = json.loads(V1_POLICY_PATH.read_text(encoding="utf-8"))
        for item in (pol.get("subjects") or {}).get("catalog") or []:
            if item.get("id"):
                terms.add(str(item["id"]))
            if item.get("name"):
                terms.add(str(item["name"]))
    return {t for t in terms if t and len(t) >= 3 and t.lower() not in GENERIC_ALLOWLIST}


def _strip_aws_and_session_noise(line: str) -> str:
    cleaned = re.sub(r"AWS_REGION|<REGION>|region_name|self\._?region|region_part", "", line)
    cleaned = re.sub(r"_SESSION_STORE|session_store|session store", "", cleaned, flags=re.I)
    return cleaned


def scan_source_for_terms(source: str, filename: str, terms: set[str]) -> list[str]:
    hits: list[str] = []
    patterns = [(t, re.compile(r"(?<![A-Za-z0-9_])" + re.escape(t) + r"(?![A-Za-z0-9_])")) for t in sorted(terms)]
    for lineno, raw_line in enumerate(source.splitlines(), 1):
        line = _strip_aws_and_session_noise(raw_line)
        for term, pat in patterns:
            if pat.search(line):
                hits.append(f"{filename}:{lineno} contains dataset term {term!r}")
    return hits


def scan_ast_for_patterns_and_fallbacks(source: str, filename: str) -> list[str]:
    """Catch hardcoded ID-pattern literals (e.g. PR-\\d{4}, startswith('PR-')) and column-name fallback lists."""
    hits: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if ID_PATTERN_LITERAL_RE.search(val):
                hits.append(f"{filename}:{node.lineno} contains hardcoded ID pattern literal {val!r}")
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and len(node.elts) >= 2:
            if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
                strs = [e.value.lower() for e in node.elts]
                date_like = [s for s in strs if s.endswith("_date") or s.endswith("_dt") or s == "date"]
                if len(date_like) >= 2:
                    hits.append(f"{filename}:{node.lineno} contains fallback date-column guess list {strs!r}")
    return hits


def test_runtime_modules_contain_no_dataset_terms():
    terms = extract_rulebook_terms()
    assert terms, "failed to extract rulebook terms"
    violations: list[str] = []
    for path in RUNTIME_FILES:
        src = path.read_text(encoding="utf-8")
        violations.extend(scan_source_for_terms(src, path.name, terms))
    assert violations == [], "Dataset terms found in runtime code:\n" + "\n".join(violations)


def test_runtime_modules_have_no_id_patterns_or_column_fallback_lists():
    violations: list[str] = []
    for path in RUNTIME_FILES:
        src = path.read_text(encoding="utf-8")
        violations.extend(scan_ast_for_patterns_and_fallbacks(src, path.name))
    assert violations == [], "Hardcoded ID patterns or fallback lists found:\n" + "\n".join(violations)


def test_guard_catches_seeded_violations():
    terms = extract_rulebook_terms()
    assert scan_source_for_terms('x = "sales_lift"', "seed.py", terms)
    assert scan_source_for_terms('t = "clinic_shipments"', "seed.py", terms)
    assert scan_ast_for_patterns_and_fallbacks('if x.startswith("PR-"): pass', "seed.py")
    assert scan_ast_for_patterns_and_fallbacks('re.findall(r"PR-\\d{4}", sql)', "seed.py")
    assert scan_ast_for_patterns_and_fallbacks('for c in ("start_date", "start_dt", "item_date"): pass', "seed.py")
