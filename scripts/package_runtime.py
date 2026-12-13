"""Build the direct code deploy zip shared by the SigV4 and OIDC deploy scripts."""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from common import ROOT


def build_zip(destination: Path, with_dependencies: bool) -> Path:
    staging = destination.parent / (destination.stem + "-staging")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    shutil.copytree(ROOT / "agent", staging / "agent", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "context", staging / "context")
    shutil.copyfile(ROOT / "agent" / "runtime_entry.py", staging / "main.py")
    if with_dependencies:
        command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--platform",
            "manylinux2014_aarch64",
            "--python-version",
            "3.13",
            "--implementation",
            "cp",
            "--only-binary=:all:",
            "--target",
            str(staging),
            "-r",
            str(ROOT / "agent" / "requirements.txt"),
        ]
        subprocess.check_call(command)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in staging.rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(staging).as_posix())
    shutil.rmtree(staging)
    return destination
