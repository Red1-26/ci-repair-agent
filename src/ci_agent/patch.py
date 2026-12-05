"""Unified diffs: read the ones Claude writes, apply them to text, and write them for reports.

Claude's diffs are usually right about the lines and often wrong about the numbers: hunk headers
with wrong counts or line numbers, a blank context line without its leading space. Reading is
tolerant about those; applying is not tolerant about content. Each hunk's context and removed lines
must be found in the file, as they are or with different trailing whitespace, nearest to where the
header says; otherwise the whole patch is refused with the reason, and nothing changes.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_NO_NEWLINE = "\\ No newline at end of file"


class PatchError(Exception):
    """The patch cannot be read or applied; the message says why, for Claude to fix it."""


@dataclass(frozen=True)
class Hunk:
    #: The 1-based line the hunk starts at in the old file, as its header says (0: an empty file).
    old_start: int
    #: Each line with its mark: " " context, "-" removed, "+" added.
    lines: tuple[tuple[str, str], ...]

    @property
    def old_lines(self) -> list[str]:
        return [text for mark, text in self.lines if mark in " -"]

    @property
    def new_lines(self) -> list[str]:
        return [text for mark, text in self.lines if mark in " +"]


@dataclass(frozen=True)
class FilePatch:
    #: None when the file is created.
    old_path: str | None
    #: None when the file is deleted.
    new_path: str | None
    hunks: tuple[Hunk, ...]
    #: Whether the new file ends without a newline ("\ No newline at end of file" after a "+").
    new_ends_without_newline: bool = False

    @property
    def path(self) -> str:
        path = self.new_path or self.old_path
        assert path is not None
        return path


def parse_patch(text: str) -> list[FilePatch]:
    """The file patches of a unified diff; whatever comes before the first ``---`` is ignored."""
    lines = text.replace("\r\n", "\n").split("\n")
    patches: list[FilePatch] = []
    i = 0
    while i < len(lines):
        if _is_file_header(lines, i):
            patch, i = _parse_file(lines, i)
            patches.append(patch)
        else:
            i += 1
    if not patches:
        raise PatchError(
            "no file in the patch: a unified diff starts with '--- a/path' and '+++ b/path'"
        )
    return patches


def apply_hunks(text: str | None, patch: FilePatch) -> tuple[str | None, int]:
    """The file's new text (None if deleted), and how many hunks matched only when trailing
    whitespace was ignored. ``text`` is the current file, None if it does not exist."""
    if patch.old_path is None:
        if text is not None:
            raise PatchError(f"{patch.path} already exists: patch it instead of creating it")
        new = [line for hunk in patch.hunks for line in hunk.new_lines]
        return _join(new, "\n", not patch.new_ends_without_newline), 0
    if text is None:
        raise PatchError(f"{patch.old_path} does not exist")
    if patch.new_path is None:
        return None, 0
    newline = "\r\n" if "\r\n" in text else "\n"
    ends_with_newline = text.endswith(("\n", "\r"))
    lines = text.splitlines()
    loose = 0
    start = 0
    offset = 0
    for number, hunk in enumerate(patch.hunks, 1):
        old = hunk.old_lines
        expected = max(hunk.old_start - 1 + offset, start)
        position, exact = _find(lines, old, expected, start)
        if position is None:
            raise PatchError(_not_found(patch.path, number, hunk))
        loose += not exact
        lines[position : position + len(old)] = hunk.new_lines
        start = position + len(hunk.new_lines)
        offset += len(hunk.new_lines) - len(old)
    if patch.new_ends_without_newline:
        ends_with_newline = False
    return _join(lines, newline, ends_with_newline), loose


def unified_diff(path: str, old: str | None, new: str | None) -> str:
    """A git-style unified diff of one file, which ``parse_patch`` and ``git apply`` both read."""
    old_name = f"a/{path}" if old is not None else "/dev/null"
    new_name = f"b/{path}" if new is not None else "/dev/null"
    old_lines = _diff_lines(old)
    new_lines = _diff_lines(new)
    out: list[str] = []
    for line in difflib.unified_diff(old_lines, new_lines, old_name, new_name, n=3):
        if line.endswith("\n"):
            out.append(line)
        else:
            out.append(line + "\n" + _NO_NEWLINE + "\n")
    return "".join(out)


def _is_file_header(lines: list[str], i: int) -> bool:
    return lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")


def _parse_file(lines: list[str], i: int) -> tuple[FilePatch, int]:
    old_path = _header_path(lines[i][4:])
    new_path = _header_path(lines[i + 1][4:])
    if old_path is None and new_path is None:
        raise PatchError("a file header names /dev/null on both sides")
    i += 2
    hunks: list[Hunk] = []
    no_newline = False
    while i < len(lines) and not _is_file_header(lines, i) and not lines[i].startswith("diff "):
        match = _HUNK_HEADER.match(lines[i])
        if not match:
            if not lines[i].strip():
                i += 1
                continue
            raise _unexpected(new_path or old_path, lines[i])
        i += 1
        body: list[tuple[str, str]] = []
        while i < len(lines):
            line = lines[i]
            if line.startswith("@@") or line.startswith("diff ") or _is_file_header(lines, i):
                break
            if line.startswith("\\"):
                # "\ No newline at end of file": about the line before it.
                no_newline = bool(body) and body[-1][0] == "+"
            elif line == "":
                body.append((" ", ""))  # a blank context line that lost its leading space
            elif line[0] in " -+":
                body.append((line[0], line[1:]))
            else:
                raise _unexpected(new_path or old_path, line)
            i += 1
        while body and body[-1] == (" ", "") and _trailing_blank(lines, i):
            body.pop()  # the patch text's own final newline, not a context line
        if not body:
            raise PatchError(f"an empty hunk in the patch of {new_path or old_path}")
        hunks.append(Hunk(int(match.group(1)), tuple(body)))
    if not hunks and new_path is not None:
        raise PatchError(f"no hunk for {new_path or old_path}")
    for path in (old_path, new_path):
        if path is not None:
            check_path(path)
    return FilePatch(old_path, new_path, tuple(hunks), no_newline), i


def _unexpected(path: str | None, line: str) -> PatchError:
    # Refuse rather than drop what follows: a hunk line that lost its mark would end the hunk.
    return PatchError(
        f"in the patch of {path}: expected a hunk header '@@ -l,n +l,n @@' or a line starting "
        f"with ' ', '-' or '+', got: {line[:80]!r}"
    )


def _trailing_blank(lines: list[str], i: int) -> bool:
    """Whether everything from ``i`` on is blank: the blank lines before it end the patch."""
    return all(not line.strip() for line in lines[i:])


def _header_path(text: str) -> str | None:
    name = text.split("\t", 1)[0].strip()
    if name.startswith('"') and name.endswith('"'):
        raise PatchError(f"quoted file names are not supported: {name}")
    if name == "/dev/null":
        return None
    for prefix in ("a/", "b/"):
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def check_path(path: str) -> str:
    """A path a patch may name: relative, inside the checkout, outside the CI configuration."""
    parts = path.split("/")
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or "\0" in path
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise PatchError(f"not a path inside the repository: {path!r}")
    if parts[0] in (".git", ".github"):
        raise PatchError(f"{path}: a fix never changes {parts[0]}/")
    return path


def _find(lines: list[str], old: list[str], expected: int, start: int) -> tuple[int | None, bool]:
    """Where ``old`` starts in ``lines`` at or after ``start``, nearest to ``expected``; and
    whether it matched exactly (rather than with trailing whitespace ignored)."""
    if not old:
        return min(max(expected, start), len(lines)), True
    candidates = range(start, len(lines) - len(old) + 1)
    by_distance = sorted(candidates, key=lambda position: abs(position - expected))
    for exact in (True, False):
        for position in by_distance:
            window = lines[position : position + len(old)]
            if exact and window == old:
                return position, True
            if not exact and [w.rstrip() for w in window] == [o.rstrip() for o in old]:
                return position, False
    return None, False


def _not_found(path: str, number: int, hunk: Hunk) -> str:
    shown = "\n".join(f"  {line}" for line in hunk.old_lines[:8])
    return (
        f"hunk {number} of {path} does not apply: these lines (context and removed) are not in "
        f"the file, in this order:\n{shown}\nRead the file again and send a patch made from its "
        "current lines."
    )


def _join(lines: list[str], newline: str, final_newline: bool) -> str:
    text = newline.join(lines)
    return text + newline if final_newline and lines else text


def _diff_lines(text: str | None) -> list[str]:
    if not text:
        return []
    return text.replace("\r\n", "\n").splitlines(keepends=True)
