"""Record Claude's responses during real repairs of the playground: the fixtures of test_prompt.py.

Not a test: it calls the real API (with CI_AGENT_ANTHROPIC_API_KEY), GitHub and Docker, and costs
a few tenths of a cent per branch. Run it after any change to prompts/system.md, with the five
branches of the playground (break/test, break/lint, break/typing, break/dependency, break/config):

    uv run python tests/record_claude.py break/test break/lint ...

Each branch's responses go to tests/fixtures/claude/<branch name>.json, with the system prompt's
SHA-256: test_prompt.py fails when the prompt changes and the recordings do not. Only the
responses are kept, never the requests (they carry the key in a header); a response holds no key.
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2

from ci_agent.cli import main

PLAYGROUND = "Red1-26/ci-repair-playground"
FIXTURES = Path(__file__).parent / "fixtures" / "claude"


class RecordingTransport(httpx2.BaseTransport):
    """The real HTTP transport, keeping each successful response of the Messages API."""

    def __init__(self) -> None:
        self._inner = httpx2.HTTPTransport()
        self.responses: list[dict[str, Any]] = []

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        response = self._inner.handle_request(request)
        if request.url.path == "/v1/messages":
            body = response.read()
            if response.status_code == 200:
                self.responses.append(json.loads(body))
        return response

    def close(self) -> None:
        self._inner.close()


def record(branch: str) -> Path:
    transport = RecordingTransport()
    with tempfile.TemporaryDirectory() as reports:
        status = main(
            ["fix", PLAYGROUND, "--branch", branch, "--reports", reports],
            anthropic_transport=transport,
        )
        (report_path,) = Path(reports).glob("*.json")
        report: dict[str, Any] = json.loads(report_path.read_text("utf-8"))
    agent: dict[str, Any] = report["agent"] or {}
    recording = {
        "recorded_on": datetime.now(UTC).date().isoformat(),
        "repository": PLAYGROUND,
        "branch": branch,
        "run_id": report["run_id"],
        "model": agent.get("model"),
        "prompt_sha256": agent.get("prompt_sha256"),
        "verdict": report["verdict"],
        "exit_status": status,
        "responses": transport.responses,
    }
    FIXTURES.mkdir(parents=True, exist_ok=True)
    path = FIXTURES / f"{branch.replace('/', '-')}.json"
    path.write_bytes((json.dumps(recording, indent=1, ensure_ascii=False) + "\n").encode("utf-8"))
    return path


if __name__ == "__main__":
    for name in sys.argv[1:]:
        print(f"{name}: recorded in {record(name)}")
