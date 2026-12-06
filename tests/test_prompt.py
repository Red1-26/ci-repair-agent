"""The explanation a repair ends with: one paragraph of plain prose, five sentences at most.

Checked on Claude's real answers, recorded by ``tests/record_claude.py`` on the five branches of
the playground with the current system prompt. A change to ``prompts/system.md`` fails these tests
until the answers are recorded again with it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import pytest

from ci_agent.agent import load_system_prompt

RECORDINGS = sorted((Path(__file__).parent / "fixtures" / "claude").glob("*.json"))
MAX_SENTENCES = 5
RECORD = "uv run python tests/record_claude.py break/test break/lint break/typing ..."

_CODE_SPAN = re.compile(r"`[^`]*`")
_ABBREVIATION = re.compile(r"\b(?:e\.g|i\.e|etc|vs)\.", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")
# Headings, list items, code blocks, bold or underlined labels: what plain prose does not have.
_MARKDOWN = re.compile(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|```)|\*\*|__", re.MULTILINE)


def sentences(text: str) -> int:
    """How many sentences ``text`` has, as a reader counts them: the dots in code spans, numbers
    and abbreviations end none, and a last sentence without a full stop still counts."""
    prose = _ABBREVIATION.sub("abbreviation", _CODE_SPAN.sub("code", text)).strip()
    if not prose:
        return 0
    return len(_SENTENCE_END.findall(prose)) + (0 if prose[-1] in ".!?" else 1)


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("", 0),
        ("The import was unused. I removed it.", 2),
        ("Lint passes (`ruff check .`), and so do the tests.", 1),
        ("It changes `pyproject.toml`. Then `mypy` passes.", 2),
        ("The VAT is now 17.10 x 0.20 = 3.42, as the test expects.", 1),
        ("The change is small, e.g. one line. Every check passes", 2),
        ("Done! Did the tests pass? Yes, all 12.", 3),
    ],
)
def test_sentences_are_counted_as_a_reader_counts_them(text: str, count: int) -> None:
    assert sentences(text) == count


def test_the_five_branches_are_recorded() -> None:
    assert [path.stem for path in RECORDINGS] == [
        "break-config",
        "break-dependency",
        "break-lint",
        "break-test",
        "break-typing",
    ]


@pytest.fixture(params=RECORDINGS, ids=lambda path: cast("Path", path).stem)
def recording(request: pytest.FixtureRequest) -> dict[str, Any]:
    path = cast("Path", request.param)
    return cast("dict[str, Any]", json.loads(path.read_text("utf-8")))


def test_each_recording_was_made_with_the_current_prompt(recording: dict[str, Any]) -> None:
    assert recording["prompt_sha256"] == load_system_prompt().sha256, (
        f"prompts/system.md changed since {recording['branch']} was recorded: run {RECORD}"
    )


def test_each_explanation_is_one_plain_paragraph_of_five_sentences_at_most(
    recording: dict[str, Any],
) -> None:
    last = recording["responses"][-1]
    assert last["stop_reason"] == "end_turn"
    text = "".join(block["text"] for block in last["content"] if block["type"] == "text").strip()
    assert text
    assert sentences(text) <= MAX_SENTENCES, text
    assert "\n\n" not in text, text
    assert not _MARKDOWN.search(text), text


@pytest.mark.parametrize("path", RECORDINGS, ids=lambda path: path.stem)
def test_no_recording_holds_a_key_or_a_token(path: Path) -> None:
    text = path.read_text("utf-8")
    assert "sk-ant-" not in text
    assert "github_pat_" not in text
