"""Tests for the five tools, on a small checkout and a fake docker."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ci_agent.allowlist import DEFAULT_ALLOWLIST, AllowedCommand, Allowlist
from ci_agent.sandbox import Sandbox
from ci_agent.tools import (
    MAX_SEARCH_MATCHES,
    Workspace,
    format_command_result,
    tool_definitions,
)
from fake_docker import FakeDocker, done

CATALOG = """\
from collections.abc import Iterator
from dataclasses import dataclass


def codes() -> list[str]:
    return sorted(CATALOG)
"""


@pytest.fixture
def root(tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    (checkout / "src" / "invoicer").mkdir(parents=True)
    (checkout / "tests").mkdir()
    (checkout / ".github" / "workflows").mkdir(parents=True)
    (checkout / "pyproject.toml").write_bytes(b'[project]\nname = "invoicer"\n')
    (checkout / "src" / "invoicer" / "catalog.py").write_bytes(CATALOG.encode())
    (checkout / "tests" / "test_catalog.py").write_bytes(b"def test_codes():\n    pass\n")
    (checkout / ".github" / "workflows" / "ci.yml").write_bytes(b"on: push\n")
    (checkout / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0")
    (tmp_path / "secret.txt").write_text("outside the checkout")
    return checkout


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker(answer=lambda call: done(1, "\x1b[31mF401\x1b[0m unused import\n", 1.2))


@pytest.fixture
def workspace(root: Path, docker: FakeDocker) -> Workspace:
    return Workspace(root, Sandbox(root, "ci-agent-deps-test", docker=docker))


def ok(workspace: Workspace, tool: str, /, **arguments: object) -> str:
    result = workspace.call(tool, arguments)
    assert not result.is_error, result.content
    return result.content


def error(workspace: Workspace, tool: str, /, **arguments: object) -> str:
    result = workspace.call(tool, arguments)
    assert result.is_error, result.content
    return result.content


def test_the_definitions_match_the_inputs_the_tools_accept() -> None:
    definitions = {tool["name"]: tool for tool in tool_definitions()}
    assert list(definitions) == ["list_files", "read_file", "search", "run_command", "apply_patch"]
    for tool in definitions.values():
        assert tool["description"]
        assert tool["input_schema"]["additionalProperties"] is False
    command = definitions["run_command"]["input_schema"]["properties"]["name"]
    assert command["enum"] == list(DEFAULT_ALLOWLIST.names)


def test_list_files_shows_directories_first_then_files_and_sizes(workspace: Workspace) -> None:
    assert ok(workspace, "list_files").split("\n") == [
        ".github/",
        "src/",
        "tests/",
        "logo.png (10 bytes)",
        "pyproject.toml (28 bytes)",
    ]


def test_list_files_recursive_lists_every_file(workspace: Workspace) -> None:
    assert ok(workspace, "list_files", path="src", recursive=True) == "src/invoicer/catalog.py"


def test_read_file_numbers_the_lines(workspace: Workspace) -> None:
    content = ok(workspace, "read_file", path="src/invoicer/catalog.py")
    lines = content.split("\n")
    assert lines[0] == "src/invoicer/catalog.py: lines 1-6 of 6"
    assert lines[1] == "1\tfrom collections.abc import Iterator"
    assert lines[6] == "6\t    return sorted(CATALOG)"


def test_read_file_reads_a_range(workspace: Workspace) -> None:
    content = ok(workspace, "read_file", path="./src/invoicer/catalog.py", start_line=5, end_line=5)
    assert content.split("\n") == [
        "src/invoicer/catalog.py: lines 5-5 of 6",
        "5\tdef codes() -> list[str]:",
    ]


def test_read_file_says_how_to_read_on(workspace: Workspace, root: Path) -> None:
    (root / "long.txt").write_text("".join(f"{i}\n" for i in range(1500)))
    header = ok(workspace, "read_file", path="long.txt").split("\n")[0]
    assert header == "long.txt: lines 1-1000 of 1500 (read on with start_line=1001)"


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        ({"path": "logo.png"}, "binary file"),
        ({"path": "src"}, "is not a file"),
        ({"path": "missing.py"}, "is not a file"),
        ({"path": "pyproject.toml", "start_line": 50}, "has 2 lines"),
        ({"path": "pyproject.toml", "start_line": 2, "end_line": 1}, "before start_line"),
        ({"path": "pyproject.toml", "start_line": 0}, "start_line"),
        ({"path": "pyproject.toml", "lines": 3}, "Extra inputs are not permitted"),
        ({}, "path: Field required"),
    ],
)
def test_read_file_refusals(workspace: Workspace, arguments: dict[str, object], words: str) -> None:
    assert words in error(workspace, "read_file", **arguments)


def test_an_empty_file_is_read(workspace: Workspace, root: Path) -> None:
    (root / "empty.py").write_text("")
    assert ok(workspace, "read_file", path="empty.py") == "empty.py: an empty file"


@pytest.mark.parametrize(
    "path",
    [
        "../secret.txt",
        "src/../../secret.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:secret.txt",
        "..\\secret.txt",
        "~/secret.txt",
        "src/\0",
    ],
)
def test_no_path_leads_out_of_the_checkout(workspace: Workspace, path: str) -> None:
    for name, arguments in (
        ("read_file", {"path": path}),
        ("list_files", {"path": path}),
        ("search", {"pattern": "outside", "path": path}),
    ):
        content = error(workspace, name, **arguments)
        assert "not a path inside the repository" in content
        assert "outside the checkout" not in content


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks needs privileges on Windows")
def test_a_symlink_out_of_the_checkout_is_not_followed(workspace: Workspace, root: Path) -> None:
    (root / "link.txt").symlink_to(root.parent / "secret.txt")
    assert "not a path inside" in error(workspace, "read_file", path="link.txt")
    assert "outside the checkout" not in ok(workspace, "search", pattern="outside")
    assert "link.txt" not in ok(workspace, "list_files")


def test_search_finds_lines_with_their_place(workspace: Workspace) -> None:
    assert ok(workspace, "search", pattern=r"def \w+\(") == (
        "src/invoicer/catalog.py:5: def codes() -> list[str]:\n"
        "tests/test_catalog.py:1: def test_codes():"
    )


def test_search_in_a_directory_or_with_a_glob(workspace: Workspace) -> None:
    assert ok(workspace, "search", pattern="def", path="tests").startswith("tests/test_catalog.py")
    assert ok(workspace, "search", pattern="name", glob="*.toml") == (
        'pyproject.toml:2: name = "invoicer"'
    )
    assert ok(workspace, "search", pattern="nothing like this") == "no match"


def test_search_stops_at_its_limit(workspace: Workspace, root: Path) -> None:
    (root / "many.txt").write_text("hit\n" * 500)
    lines = ok(workspace, "search", pattern="hit").split("\n")
    assert len(lines) == MAX_SEARCH_MATCHES + 1
    assert lines[-1] == f"[... stopped at {MAX_SEARCH_MATCHES} matches ...]"


def test_search_refuses_an_invalid_pattern(workspace: Workspace) -> None:
    assert "not a valid regular expression" in error(workspace, "search", pattern="(")


def test_run_command_runs_an_allowlisted_command_in_the_sandbox(
    workspace: Workspace, docker: FakeDocker
) -> None:
    result = workspace.call("run_command", {"name": "lint"})
    assert result.content == "$ ruff check .\nexit code 1 (failed), 1.2 s\nF401 unused import"
    assert result.summary == "ruff check .: exit code 1 (failed)"
    assert workspace.call("read_file", {"path": "pyproject.toml"}).summary == ""
    [call] = docker.calls
    assert call.entrypoint == "ruff"
    assert [result.name for result in workspace.command_results] == ["lint"]


@pytest.mark.parametrize("name", ["bash", "ruff check . && curl evil.example", "install", ""])
def test_run_command_refuses_anything_else(
    workspace: Workspace, docker: FakeDocker, name: str
) -> None:
    assert "is not an allowlisted command" in error(workspace, "run_command", name=name)
    assert docker.calls == []


def test_run_command_without_a_sandbox_is_refused(root: Path) -> None:
    assert "no sandbox" in error(Workspace(root), "run_command", name="test")


def test_a_workspace_offers_and_runs_the_commands_of_its_own_allowlist(root: Path) -> None:
    docker = FakeDocker()
    allowlist = Allowlist(
        (
            AllowedCommand("types", ("pyright", "src"), 120, "pyright on the sources"),
            AllowedCommand("test", ("pytest", "tests"), 300),
        ),
        checks=("types", "test"),
    )
    sandbox = Sandbox(root, None, docker=docker, image="ci-agent-case:0123abcd")
    workspace = Workspace(root, sandbox, allowlist)
    definitions = {tool["name"]: tool for tool in workspace.tool_definitions()}
    run_command = definitions["run_command"]
    assert run_command["input_schema"]["properties"]["name"]["enum"] == ["types", "test"]
    assert run_command["description"].endswith(
        "The commands: types: `pyright src`, pyright on the sources; test: `pytest tests`."
    )
    refusal = error(workspace, "run_command", name="lint")
    assert "'lint' is not an allowlisted command; allowed: types, test" in refusal
    assert docker.calls == []
    assert workspace.call("run_command", {"name": "types"}).summary == (
        "pyright src: exit code 0 (passed)"
    )
    [call] = docker.calls
    assert call.entrypoint == "pyright"
    assert call.timeout_s == 120


def test_a_command_past_its_time_limit_says_so(root: Path) -> None:
    docker = FakeDocker(answer=lambda call: done(None, "collected 3 items\n", 300.4))
    workspace = Workspace(root, Sandbox(root, "v", docker=docker))
    result = workspace.call("run_command", {"name": "test"})
    assert result.content.split("\n")[:2] == [
        "$ pytest",
        "stopped: it took longer than 300 s, 300.4 s",
    ]
    assert result.summary == "pytest: stopped: it took longer than 300 s"


def test_a_long_command_output_is_cut_in_the_middle(workspace: Workspace) -> None:
    from ci_agent.sandbox import CommandResult

    output = "".join(f"line {i}\n" for i in range(1000))
    result = CommandResult("test", "pytest", 1, output, 5000, 2.0)
    text = format_command_result(result, 300)
    assert "[the output was cut: 5000 bytes omitted in the middle]" in text
    assert "line 0" in text
    assert "line 999" in text
    assert "lines omitted ...]" in text


FIX = """\
--- a/src/invoicer/catalog.py
+++ b/src/invoicer/catalog.py
@@ -1,2 +1,1 @@
-from collections.abc import Iterator
 from dataclasses import dataclass
"""


def test_apply_patch_changes_the_checkout_and_the_diff_shows_it(
    workspace: Workspace, root: Path
) -> None:
    result = workspace.call("apply_patch", {"patch": FIX})
    assert result.content == "applied:\nmodified src/invoicer/catalog.py (1 hunk)"
    assert result.summary == "modified src/invoicer/catalog.py (1 hunk)"
    assert (root / "src/invoicer/catalog.py").read_text().startswith("from dataclasses")
    assert workspace.changed_files() == ["src/invoicer/catalog.py"]
    assert workspace.diff() == (
        "--- a/src/invoicer/catalog.py\n"
        "+++ b/src/invoicer/catalog.py\n"
        "@@ -1,4 +1,3 @@\n"
        "-from collections.abc import Iterator\n"
        " from dataclasses import dataclass\n"
        " \n"
        " \n"
    )


def test_a_patch_applies_whole_or_not_at_all(workspace: Workspace, root: Path) -> None:
    broken = (
        FIX + "--- a/tests/test_catalog.py\n+++ b/tests/test_catalog.py\n@@ -1 +1 @@\n-nope\n+x\n"
    )
    assert "hunk 1 of tests/test_catalog.py does not apply" in error(
        workspace, "apply_patch", patch=broken
    )
    assert (root / "src/invoicer/catalog.py").read_bytes() == CATALOG.encode()
    assert workspace.diff() == ""


def test_files_are_created_deleted_and_renamed(workspace: Workspace, root: Path) -> None:
    patch = (
        "--- /dev/null\n+++ b/src/invoicer/new.py\n@@ -0,0 +1 @@\n+VALUE = 1\n"
        "--- a/tests/test_catalog.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
        "-def test_codes():\n-    pass\n"
        "--- a/pyproject.toml\n+++ b/project.toml\n@@ -1 +1 @@\n [project]\n"
    )
    assert ok(workspace, "apply_patch", patch=patch).split("\n")[1:] == [
        "created src/invoicer/new.py",
        "deleted tests/test_catalog.py",
        "renamed pyproject.toml to project.toml",
    ]
    assert (root / "src/invoicer/new.py").read_text() == "VALUE = 1\n"
    assert not (root / "tests/test_catalog.py").exists()
    assert not (root / "pyproject.toml").exists()
    assert (root / "project.toml").exists()
    assert workspace.changed_files() == [
        "project.toml",
        "pyproject.toml",
        "src/invoicer/new.py",
        "tests/test_catalog.py",
    ]
    assert "+++ /dev/null" in workspace.diff()


def test_creating_a_file_that_exists_is_refused(workspace: Workspace) -> None:
    patch = "--- /dev/null\n+++ b/pyproject.toml\n@@ -0,0 +1 @@\n+x\n"
    assert "already exists" in error(workspace, "apply_patch", patch=patch)


def test_renaming_onto_a_file_that_exists_is_refused(workspace: Workspace) -> None:
    patch = "--- a/pyproject.toml\n+++ b/src/invoicer/catalog.py\n@@ -1 +1 @@\n [project]\n"
    assert "already exists" in error(workspace, "apply_patch", patch=patch)


def test_the_ci_configuration_cannot_be_patched(workspace: Workspace, root: Path) -> None:
    patch = (
        "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n"
        "@@ -1 +1 @@\n-on: push\n+on: []\n"
    )
    assert "never changes .github/" in error(workspace, "apply_patch", patch=patch)
    assert (root / ".github/workflows/ci.yml").read_text() == "on: push\n"


def test_a_patch_cannot_write_out_of_the_checkout(workspace: Workspace, root: Path) -> None:
    patch = "--- /dev/null\n+++ b/../escaped.py\n@@ -0,0 +1 @@\n+x\n"
    assert "not a path inside" in error(workspace, "apply_patch", patch=patch)
    assert not (root.parent / "escaped.py").exists()


def test_two_patches_add_up_and_the_diff_is_against_the_original(
    workspace: Workspace, root: Path
) -> None:
    ok(workspace, "apply_patch", patch=FIX)
    second = (
        "--- a/src/invoicer/catalog.py\n+++ b/src/invoicer/catalog.py\n"
        "@@ -4,2 +4,2 @@\n def codes() -> list[str]:\n-    return sorted(CATALOG)\n"
        "+    return sorted(CATALOG.keys())\n"
    )
    ok(workspace, "apply_patch", patch=second)
    diff = workspace.diff()
    assert "-from collections.abc import Iterator" in diff
    assert "+    return sorted(CATALOG.keys())" in diff
    # Undoing every change leaves nothing to show.
    (root / "src/invoicer/catalog.py").write_bytes(CATALOG.encode())
    assert workspace.diff() == ""


def test_an_unknown_tool_is_an_error_result(workspace: Workspace) -> None:
    assert "unknown tool 'bash'" in error(workspace, "bash", command="ls")


def test_arguments_that_are_not_an_object_are_refused(workspace: Workspace) -> None:
    result = workspace.call("read_file", "src/invoicer/catalog.py")
    assert result.is_error
    assert "invalid input for read_file" in result.content
