"""Build the release bundle that infra/agenticworkbook.yaml copies into the stack.

The bundle holds:

  agentcore/deployment.zip        runtime code with Python 3.13 arm64 dependencies
  merchandising/<table>/data.parquet   synthetic dataset for the Glue tables
  merchandising/context/...       handbook, ontology, and memos
  functions/context_setup.zip     AWS Context custom resource with a current boto3
  agentcore/rulebook-intake.zip   Rulebook Intake Agent, used only when EnableRulebookAgent is true

Usage: python scripts/build_release_bundle.py --out build/release/agenticworkbook-bundle.zip
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from common import ROOT
from package_runtime import build_zip

TABLES = ("daily_sales", "stores", "products", "promotions", "shipments", "promo_ledger")


def _zip_dir(source: Path, destination: Path) -> None:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, path.relative_to(source).as_posix())


def build(out: Path) -> Path:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        bundle = work / "bundle"
        (bundle / "agentcore").mkdir(parents=True)
        build_zip(bundle / "agentcore" / "deployment.zip", with_dependencies=True)

        dataset = work / "dataset"
        subprocess.check_call([sys.executable, str(ROOT / "scripts" / "generate_dataset.py"), "--out", str(dataset)])
        for table in TABLES:
            target = bundle / "merchandising" / table
            target.mkdir(parents=True)
            shutil.copyfile(dataset / table / "data.parquet", target / "data.parquet")
        shutil.copytree(ROOT / "context", bundle / "merchandising" / "context")

        function = work / "context_setup"
        function.mkdir()
        shutil.copyfile(ROOT / "infra" / "functions" / "context_setup.py", function / "context_setup.py")
        shutil.copyfile(ROOT / "context" / "ontology" / "merchandising.ttl", function / "merchandising.ttl")
        shutil.copyfile(ROOT / "context" / "v1" / "ontology.ttl", function / "v1_ontology.ttl")
        shutil.copyfile(ROOT / "context" / "v1" / "policy.json", function / "policy.json")
        shutil.copyfile(ROOT / "agent" / "v1_sql.py", function / "v1_sql.py")
        shutil.copyfile(ROOT / "agent" / "v1_instruction.py", function / "v1_instruction.py")
        shutil.copyfile(ROOT / "agent" / "v1_ontology.py", function / "v1_ontology.py")
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--quiet", "--target", str(function), "boto3"]
        )
        rulebook = work / "rulebook"
        with zipfile.ZipFile(bundle / "agentcore" / "deployment.zip") as runtime:
            runtime.extractall(rulebook)
        for name in ("agent", "context", "main.py"):
            target = rulebook / name
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        for name in ("rulebook_intake.py", "v2_core.py", "rulebook_runtime.py"):
            shutil.copyfile(ROOT / "production" / name, rulebook / name)
        shutil.copytree(
            ROOT / "production" / "rulebooks",
            rulebook / "rulebooks",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        _zip_dir(rulebook, bundle / "agentcore" / "rulebook-intake.zip")

        (bundle / "functions").mkdir()
        _zip_dir(function, bundle / "functions" / "context_setup.zip")

        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            out.unlink()
        _zip_dir(bundle, out)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the one stack release bundle.")
    parser.add_argument("--out", default="build/release/agenticworkbook-bundle.zip")
    args = parser.parse_args()
    out = Path(args.out)
    if not out.is_absolute():
        out = Path.cwd() / out
    print(f"bundle={build(out)}")


if __name__ == "__main__":
    main()
