"""The five tools of ADR-0001, on one checkout: what Claude can do, and nothing more.

- ``list_files``, ``read_file`` and ``search`` read the checkout, here in Python;
- ``run_command`` runs an allowlisted command, named by Claude, in the sandbox (ADR-0002);
- ``apply_patch`` applies a unified diff to the checkout, all of it or nothing.

Every input is validated: a path leads nowhere outside the checkout, a command is a name from the
workspace's allowlist. Every output is capped before it goes back to Claude. What the tools return
comes from the analyzed repository and is data, never instructions (project rules, rule 2).
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ci_agent.allowlist import DEFAULT_ALLOWLIST, Allowlist
from ci_agent.ci_log import clean_line, excerpt
from ci_agent.patch import FilePatch, PatchError, apply_hunks, check_path, parse_patch, unified_diff
from ci_agent.sandbox import CommandResult, Sandbox, SandboxError

MAX_LIST_ENTRIES = 500
MAX_READ_LINES = 1_000
MAX_READ_FILE_BYTES = 2 * 1024 * 1024
MAX_LINE_CHARS = 1_000
MAX_SEARCH_MATCHES = 100
MAX_SEARCH_FILE_BYTES = 1024 * 1024
MAX_OUTPUT_CHARS = 30_000


class ToolError(Exception):
    """A tool call that did nothing; the message tells Claude why."""


@dataclass(frozen=True)
class ToolResult:
    content: str
    is_error: bool = False
    #: How the call ended, in one line, for the report: set when the first line of ``content``
    #: does not say it (a command's exit code, the files a patch changed).
    summary: str = ""


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ListFilesInput(_Input):
    path: str = "."
    recursive: bool = False


class ReadFileInput(_Input):
    path: str
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class SearchInput(_Input):
    pattern: str = Field(min_length=1, max_length=500)
    path: str = "."
    glob: str | None = Field(default=None, max_length=200)


class RunCommandInput(_Input):
    name: str


class ApplyPatchInput(_Input):
    patch: str = Field(min_length=1, max_length=200_000)


_INPUTS: dict[str, type[_Input]] = {
    "list_files": ListFilesInput,
    "read_file": ReadFileInput,
    "search": SearchInput,
    "run_command": RunCommandInput,
    "apply_patch": ApplyPatchInput,
}


def tool_definitions(allowlist: Allowlist = DEFAULT_ALLOWLIST) -> list[dict[str, Any]]:
    """The tools as the Messages API takes them, ``run_command`` naming the allowlist's commands."""
    commands = "; ".join(
        f"{c.name}: `{c.display}`" + (f", {c.description}" if c.description else "")
        for c in allowlist
    )
    path = {"type": "string", "description": "A path relative to the repository's root."}
    return [
        {
            "name": "list_files",
            "description": (
                "List a directory of the repository: its subdirectories (ending with /) and its "
                "files with their sizes. With recursive, every file below it, up to "
                f"{MAX_LIST_ENTRIES} entries."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {**path, "default": "."},
                    "recursive": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "read_file",
            "description": (
                "Read a text file of the repository, with line numbers (a number, a tab, then the "
                f"line). Up to {MAX_READ_LINES} lines per call: use start_line and end_line for "
                "the rest of a long file."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": path,
                    "start_line": {"type": "integer", "minimum": 1, "default": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "search",
            "description": (
                "Find a Python regular expression in the repository's text files, line by line. "
                "Returns path:line: text for each match, up to "
                f"{MAX_SEARCH_MATCHES} matches."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "A Python regular expression."},
                    "path": {**path, "default": ".", "description": "A directory or a file."},
                    "glob": {
                        "type": "string",
                        "description": "Only files whose path or name matches, such as *.py.",
                    },
                },
                "required": ["pattern"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_command",
            "description": (
                "Run one allowlisted command on the repository as it is now, in a disposable "
                "container with no network, and get its exit code and output. The commands: "
                f"{commands}."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"name": {"type": "string", "enum": list(allowlist.names)}},
                "required": ["name"],
                "additionalProperties": False,
            },
        },
        {
            "name": "apply_patch",
            "description": (
                "Change the repository's files with a unified diff: '--- a/path' and '+++ b/path' "
                "headers ('--- /dev/null' to create a file, '+++ /dev/null' to delete one), then "
                "hunks starting with '@@ -l,n +l,n @@' whose context and removed lines are copied "
                "exactly from the file. The whole patch applies, or nothing does. Files under "
                ".github/ cannot be changed."
            ),
            "input_schema": {
                "type": "object",
                "properties": {"patch": {"type": "string", "description": "A unified diff."}},
                "required": ["patch"],
                "additionalProperties": False,
            },
        },
    ]


class Workspace:
    """One checkout, the sandbox that runs commands on it, the commands it may run, and the changes
    made to it."""

    def __init__(
        self,
        root: Path,
        sandbox: Sandbox | None = None,
        allowlist: Allowlist = DEFAULT_ALLOWLIST,
    ) -> None:
        self.root = root.resolve()
        self._sandbox = sandbox
        self.allowlist = allowlist
        #: The original content of each file a patch touched: None if it did not exist.
        self._originals: dict[str, str | None] = {}
        self.command_results: list[CommandResult] = []

    def tool_definitions(self) -> list[dict[str, Any]]:
        """The tools of this workspace, as the Messages API takes them."""
        return tool_definitions(self.allowlist)

    def call(self, name: str, arguments: object) -> ToolResult:
        """Run the tool ``name`` with Claude's ``arguments``; any refusal is an error result."""
        model = _INPUTS.get(name)
        if model is None:
            return ToolResult(f"unknown tool {name!r}; the tools: {', '.join(_INPUTS)}", True)
        try:
            data = model.model_validate(arguments)
        except ValidationError as error:
            details = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'input'}: {e['msg']}"
                for e in error.errors(include_url=False, include_input=False)
            )
            return ToolResult(f"invalid input for {name}: {details}", True)
        try:
            content = self._dispatch(data)
        except (ToolError, PatchError, SandboxError) as error:
            return ToolResult(str(error), True)
        return ToolResult(_cap(content), summary=self._summary(data, content))

    def _summary(self, data: _Input, content: str) -> str:
        match data:
            case RunCommandInput():
                result = self.command_results[-1]
                timeout_s = self.allowlist[data.name].timeout_s
                return f"{result.command}: {command_status(result, timeout_s)}"
            case ApplyPatchInput():
                return "; ".join(content.split("\n")[1:])  # the files, after "applied:"
            case _:
                return ""

    def _dispatch(self, data: _Input) -> str:
        match data:
            case ListFilesInput():
                return self.list_files(data.path, recursive=data.recursive)
            case ReadFileInput():
                return self.read_file(data.path, data.start_line, data.end_line)
            case SearchInput():
                return self.search(data.pattern, data.path, data.glob)
            case RunCommandInput():
                return self.run_command(data.name)
            case ApplyPatchInput():
                return self.apply_patch(data.patch)
            case _:
                raise ToolError("unknown tool")

    # Paths

    def resolve(self, path: str) -> Path:
        """``path`` inside the checkout, or ``ToolError``: never a path that leads out of it."""
        text = path.strip()
        if text in ("", "."):
            return self.root
        if text.startswith("./"):
            text = text[2:]
        if (
            text.startswith(("/", "~"))
            or "\\" in text
            or ":" in text
            or "\0" in text
            or ".." in text.split("/")
        ):
            raise ToolError(f"not a path inside the repository: {path!r}")
        target = (self.root / text).resolve()
        if not target.is_relative_to(self.root):
            raise ToolError(f"not a path inside the repository: {path!r}")
        return target

    def relative(self, target: Path) -> str:
        return target.relative_to(self.root).as_posix() or "."

    # The five tools

    def list_files(self, path: str = ".", *, recursive: bool = False) -> str:
        directory = self.resolve(path)
        if not directory.is_dir():
            raise ToolError(f"{path} is not a directory")
        entries: list[str] = []
        if recursive:
            for file in _files(directory):
                entries.append(self.relative(file))
                if len(entries) > MAX_LIST_ENTRIES:
                    break
        else:
            for child in sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name)):
                if child.is_symlink():
                    continue
                if child.is_dir():
                    entries.append(f"{child.name}/")
                elif child.is_file():
                    entries.append(f"{child.name} ({child.stat().st_size} bytes)")
                if len(entries) > MAX_LIST_ENTRIES:
                    break
        if not entries:
            return f"{self.relative(directory)}: empty"
        if len(entries) > MAX_LIST_ENTRIES:
            entries[MAX_LIST_ENTRIES:] = [f"[... more than {MAX_LIST_ENTRIES} entries ...]"]
        return "\n".join(entries)

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        file = self.resolve(path)
        if not file.is_file():
            raise ToolError(f"{path} is not a file")
        if file.stat().st_size > MAX_READ_FILE_BYTES:
            raise ToolError(f"{path} is larger than {MAX_READ_FILE_BYTES} bytes")
        data = file.read_bytes()
        if b"\0" in data[:8192]:
            raise ToolError(f"{path} is a binary file")
        lines = data.decode("utf-8", errors="replace").splitlines()
        if not lines:
            return f"{self.relative(file)}: an empty file"
        if start_line > len(lines):
            raise ToolError(f"{path} has {len(lines)} lines")
        if end_line is not None and end_line < start_line:
            raise ToolError("end_line is before start_line")
        last = min(len(lines), end_line or len(lines), start_line + MAX_READ_LINES - 1)
        shown = [f"{number}\t{_clip(lines[number - 1])}" for number in range(start_line, last + 1)]
        header = f"{self.relative(file)}: lines {start_line}-{last} of {len(lines)}"
        if last < len(lines) and end_line is None:
            header += f" (read on with start_line={last + 1})"
        return "\n".join([header, *shown])

    def search(self, pattern: str, path: str = ".", glob: str | None = None) -> str:
        try:
            regex = re.compile(pattern)
        except re.error as error:
            raise ToolError(f"not a valid regular expression: {error}") from None
        base = self.resolve(path)
        if base.is_file():
            files = [base]
        elif base.is_dir():
            files = _files(base)
        else:
            raise ToolError(f"{path} does not exist")
        matches: list[str] = []
        for file in files:
            relative = self.relative(file)
            if glob and not (fnmatch.fnmatch(relative, glob) or fnmatch.fnmatch(file.name, glob)):
                continue
            if file.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            data = file.read_bytes()
            if b"\0" in data[:8192]:
                continue
            text = data.decode("utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), 1):
                if regex.search(line[:MAX_LINE_CHARS]):
                    matches.append(f"{relative}:{number}: {_clip(line.strip(), 300)}")
                    if len(matches) >= MAX_SEARCH_MATCHES:
                        matches.append(f"[... stopped at {MAX_SEARCH_MATCHES} matches ...]")
                        return "\n".join(matches)
        return "\n".join(matches) if matches else "no match"

    def run_command(self, name: str) -> str:
        try:
            command = self.allowlist[name]
        except KeyError as error:
            raise ToolError(str(error.args[0])) from None
        if self._sandbox is None:
            raise ToolError("no sandbox: commands cannot run here")
        result = self._sandbox.run(command)
        self.command_results.append(result)
        return format_command_result(result, command.timeout_s)

    def apply_patch(self, patch: str) -> str:
        file_patches = parse_patch(patch)
        planned: dict[str, str | None] = {}
        report: list[str] = []
        for file_patch in file_patches:
            old, new = file_patch.old_path, file_patch.new_path
            # A file to create is read too: creating one that exists is refused.
            new_text, loose = apply_hunks(self._planned_text(planned, old or new), file_patch)
            if old is not None and new is not None and old != new:
                if self._planned_text(planned, new) is not None:
                    raise ToolError(f"cannot rename {old} to {new}: {new} already exists")
                planned[old] = None
            planned[file_patch.path] = new_text
            report.append(_describe(file_patch, loose))
        self._write(planned)
        return "applied:\n" + "\n".join(report)

    # Changes

    def changed_files(self) -> list[str]:
        return sorted(
            path for path, original in self._originals.items() if original != self._text(path)
        )

    def diff(self) -> str:
        """Every change made through ``apply_patch``, as one git-style unified diff."""
        return "".join(
            unified_diff(path, self._originals[path], self._text(path))
            for path in self.changed_files()
        )

    def _text(self, path: str) -> str | None:
        file = self.resolve(path)
        if not file.is_file():
            return None
        return file.read_bytes().decode("utf-8", errors="surrogateescape")

    def _planned_text(self, planned: dict[str, str | None], path: str | None) -> str | None:
        if path is None:
            return None
        if path in planned:
            return planned[path]
        file = self.resolve(check_path(path))
        if file.is_dir():
            raise ToolError(f"{path} is a directory")
        return self._text(path)

    def _write(self, planned: dict[str, str | None]) -> None:
        for path in planned:
            self.resolve(check_path(path))
        for path, text in planned.items():
            if path not in self._originals:
                self._originals[path] = self._text(path)
            file = self.resolve(path)
            if text is None:
                if file.is_file():
                    file.unlink()
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(text.encode("utf-8", errors="surrogateescape"))
            file.chmod(file.stat().st_mode | 0o444)


def format_command_result(result: CommandResult, timeout_s: float) -> str:
    """A command's run, as Claude sees it: the command, how it ended, then its output."""
    lines = [clean_line(line) for line in result.output.splitlines()]
    shown = excerpt(lines, head=40, max_lines=300, max_line_chars=MAX_LINE_CHARS)
    parts = [
        f"$ {result.command}",
        f"{command_status(result, timeout_s)}, {result.duration_s:.1f} s",
    ]
    if result.omitted_bytes:
        parts.append(f"[the output was cut: {result.omitted_bytes} bytes omitted in the middle]")
    parts.append(shown.text if shown.text else "(no output)")
    return "\n".join(parts)


def command_status(result: CommandResult, timeout_s: float) -> str:
    """How a command ended: its exit code, or the time limit it reached."""
    if result.timed_out:
        return f"stopped: it took longer than {timeout_s:g} s"
    return f"exit code {result.exit_code} ({'passed' if result.passed else 'failed'})"


def _describe(file_patch: FilePatch, loose: int) -> str:
    if file_patch.old_path is None:
        line = f"created {file_patch.new_path}"
    elif file_patch.new_path is None:
        line = f"deleted {file_patch.old_path}"
    elif file_patch.old_path != file_patch.new_path:
        line = f"renamed {file_patch.old_path} to {file_patch.new_path}"
    else:
        count = len(file_patch.hunks)
        line = f"modified {file_patch.new_path} ({count} hunk{'' if count == 1 else 's'})"
    if loose:
        line += f"; {loose} hunks matched only with trailing whitespace ignored"
    return line


def _files(directory: Path) -> list[Path]:
    """The regular files below ``directory``, in order; links are never followed."""
    return sorted(p for p in directory.rglob("*") if p.is_file() and not p.is_symlink())


def _clip(line: str, limit: int = MAX_LINE_CHARS) -> str:
    if len(line) <= limit:
        return line
    return f"{line[:limit]} [... {len(line) - limit} more characters]"


def _cap(content: str) -> str:
    if len(content) <= MAX_OUTPUT_CHARS:
        return content
    return content[:MAX_OUTPUT_CHARS] + f"\n[... cut at {MAX_OUTPUT_CHARS} characters ...]"
