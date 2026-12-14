"""Keep the open source tree free of secrets and of the banned dash styles in docs."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", ".venv", "node_modules", "build", "__pycache__", ".certs"}
TEXT_SUFFIXES = {".md", ".html", ".gs", ".py", ".js", ".json", ".xml", ".ttl", ".css", ".txt", ".example"}

EM = "\u2014"
EN = "\u2013"
ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")
EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
KEY_PREFIX = "AK" + "IA"
OIDC_HOST = "google" + "usercontent.com"

# Reserved example domains (RFC 2606), such as the demo lineage fixtures, are fine.
EXAMPLE_DOMAIN = re.compile(r"@(?:[A-Za-z0-9.\-]+\.)?example$|@example\.com$")
# The public contact address is allowed on the demo page and in README.md.
CONTACT_FILES = {
    Path("web/public/index.html"),
    Path("README.md"),
}
CONTACT_EMAIL = "yongthebuilder" + "@gmail.com"


def _allowed_email(match: str, rel: Path) -> bool:
    if EXAMPLE_DOMAIN.search(match):
        return True
    return rel in CONTACT_FILES and match == CONTACT_EMAIL


def _files():
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP for part in path.parts):
            continue
        if path.suffix.lower() in {".png", ".zip"}:
            continue
        yield path


def test_docs_avoid_banned_dashes():
    offenders = []
    for path in _files():
        if path.suffix.lower() != ".md":
            continue
        text = path.read_text(encoding="utf-8")
        if EM in text or EN in text or " - " in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_no_hardcoded_secrets_or_personal_emails():
    problems = []
    for path in _files():
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in {".env.example", ".gitignore"}:
            continue
        text = path.read_text(encoding="utf-8")
        if ACCOUNT.search(text):
            problems.append(f"account id in {path.relative_to(ROOT)}")
        if KEY_PREFIX in text:
            problems.append(f"access key prefix in {path.relative_to(ROOT)}")
        if OIDC_HOST in text:
            problems.append(f"oidc client host in {path.relative_to(ROOT)}")
        for match in EMAIL.findall(text):
            if not _allowed_email(match, path.relative_to(ROOT)):
                problems.append(f"email {match} in {path.relative_to(ROOT)}")
    assert problems == []
