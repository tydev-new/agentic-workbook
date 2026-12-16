"""AgentCore entry point for the Rulebook Intake Agent.

Payload, one of:
  {"handbook": "HB-2.2"}                  a handbook shipped in rulebooks/
  {"handbook_name": "x.md", "handbook_text": "..."}   a handbook sent inline

The agent can only read and propose. The plain code gate in rulebook_intake
sets the status, and this entry point returns the review. It never approves or
publishes: approve() is not called here, approval fields in the payload are
ignored, and published and auto_publish are forced to false in the response.
The runtime role has no write access, so nothing can be published from here.
"""

from __future__ import annotations

import re
import sys
import tempfile
import types
from pathlib import Path

# v2_core imports pandas and duckdb at module level for file intake. The rulebook
# path never uses them, so the package leaves them out and stubs the imports.
for _name in ("pandas", "duckdb"):
    if _name not in sys.modules:
        try:
            __import__(_name)
        except ImportError:
            sys.modules[_name] = types.ModuleType(_name)

try:  # noqa: E402
    from bedrock_agentcore.runtime import BedrockAgentCoreApp
except ImportError:  # lets unit tests import propose() without the runtime package
    BedrockAgentCoreApp = None

import rulebook_intake as ri  # noqa: E402

app = BedrockAgentCoreApp() if BedrockAgentCoreApp else None

RB = Path(__file__).resolve().parent / "rulebooks"
_HANDBOOK_ID = re.compile(r"(HB|FIN)-[0-9.]+\Z")
MAX_TEXT = 200_000


def _handbook_path(body: dict, work: Path) -> Path | None:
    handbook = str(body.get("handbook") or "").strip()
    if handbook:
        handbook = handbook[:-3] if handbook.endswith(".md") else handbook
        if not _HANDBOOK_ID.fullmatch(handbook):
            return None
        path = RB / (handbook + ".md")
        return path if path.is_file() else None
    text = body.get("handbook_text")
    if isinstance(text, str) and text.strip() and len(text) <= MAX_TEXT:
        name = Path(str(body.get("handbook_name") or "inline.md")).name
        if not name.endswith(".md"):
            name += ".md"
        path = work / name
        path.write_text(text, encoding="utf-8")
        return path
    return None


def propose(payload: dict, agent_factory=None) -> dict:
    """Run the proposal and return the review. Never publishes."""
    body = payload if isinstance(payload, dict) else {}
    work = Path(tempfile.mkdtemp(prefix="aw-rulebook-"))
    path = _handbook_path(body, work)
    if path is None:
        return {
            "status": "REJECTED",
            "reasons": ["bad request: send handbook (for example HB-2.2) or handbook_text"],
            "published": False,
            "auto_publish": False,
        }
    kwargs = {"rb_dir": RB}
    if agent_factory is not None:
        kwargs["agent_factory"] = agent_factory
    review = ri.run_rulebook_intake(path, **kwargs)
    review.pop("transcript", None)
    review["handbook_path"] = path.name
    review["published"] = False
    review["auto_publish"] = False
    review["approval_required"] = review.get("status") == "AWAITING_APPROVAL"
    review["note"] = "Proposal only. Publishing needs the rulebook owner to approve outside this runtime."
    return review


def invoke(payload, context=None):
    return propose(payload)


if app is not None:
    invoke = app.entrypoint(invoke)

if __name__ == "__main__":
    app.run()
