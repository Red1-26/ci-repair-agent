"""Tests for reading and applying unified diffs, the way Claude writes them."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from ci_agent.patch import FilePatch, PatchError, apply_hunks, parse_patch, unified_diff

CATALOG = """\
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class Product:
    code: str
    name: str


def codes() -> list[str]:
    return sorted(CATALOG)
"""


def apply(text: str | None, patch: str) -> str | None:
    [file_patch] = parse_patch(patch)
    return apply_hunks(text, file_patch)[0]


def test_a_well_formed_patch_applies() -> None:
    patch = """\
--- a/src/catalog.py
+++ b/src/catalog.py
@@ -1,3 +1,2 @@
-from collections.abc import Iterator
 from dataclasses import dataclass

"""
    assert apply(CATALOG, patch) == CATALOG.replace("from collections.abc import Iterator\n", "")


def test_wrong_numbers_in_the_header_do_not_matter() -> None:
    patch = """\
--- a/src/catalog.py
+++ b/src/catalog.py
@@ -40,9 +40,9 @@ def whatever
 def codes() -> list[str]:
-    return sorted(CATALOG)
+    return sorted(CATALOG.keys())
"""
    assert apply(CATALOG, patch) == CATALOG.replace("sorted(CATALOG)", "sorted(CATALOG.keys())")


def test_a_blank_context_line_without_its_space_is_read_as_context() -> None:
    patch = (
        "--- a/x.py\n+++ b/x.py\n@@ -2,4 +2,4 @@\n from dataclasses import dataclass\n"
        "\n\n @dataclass(frozen=True)\n-class Product:\n+class Item:\n"
    )
    assert apply(CATALOG, patch) == CATALOG.replace("class Product:", "class Item:")


def test_trailing_whitespace_differences_are_tolerated_and_counted() -> None:
    text = "a = 1   \nb = 2\n"
    [file_patch] = parse_patch("--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n a = 1\n-b = 2\n+b = 3\n")
    assert apply_hunks(text, file_patch) == ("a = 1\nb = 3\n", 1)


def test_hunks_apply_in_order_with_the_offsets_of_the_previous_ones() -> None:
    text = "".join(f"line {i}\n" for i in range(1, 21))
    patch = """\
--- a/x
+++ b/x
@@ -2,2 +2,4 @@
 line 2
+new a
+new b
 line 3
@@ -15,2 +17,1 @@
 line 15
-line 16
"""
    result = apply(text, patch)
    assert result is not None
    lines = result.splitlines()
    assert lines[1:5] == ["line 2", "new a", "new b", "line 3"]
    assert "line 16" not in lines
    assert len(lines) == 21


def test_the_nearest_match_to_the_header_wins() -> None:
    text = "x = 1\npass\nx = 1\npass\nx = 1\n"
    result = apply(text, "--- a/f\n+++ b/f\n@@ -5,1 +5,1 @@\n-x = 1\n+x = 2\n")
    assert result == "x = 1\npass\nx = 1\npass\nx = 2\n"


def test_a_hunk_that_does_not_match_refuses_the_patch_and_says_why() -> None:
    patch = "--- a/x.py\n+++ b/x.py\n@@ -1,1 +1,1 @@\n-import os\n+import sys\n"
    with pytest.raises(PatchError, match=r"hunk 1 of x.py does not apply(.|\n)*import os"):
        apply(CATALOG, patch)


def test_a_file_is_created() -> None:
    patch = "--- /dev/null\n+++ b/tests/test_new.py\n@@ -0,0 +1,2 @@\n+def test_x():\n+    pass\n"
    [file_patch] = parse_patch(patch)
    assert (file_patch.old_path, file_patch.new_path) == (None, "tests/test_new.py")
    assert apply_hunks(None, file_patch) == ("def test_x():\n    pass\n", 0)


def test_creating_a_file_that_exists_is_refused() -> None:
    patch = "--- /dev/null\n+++ b/x.py\n@@ -0,0 +1 @@\n+x = 1\n"
    with pytest.raises(PatchError, match="already exists"):
        apply("y = 2\n", patch)


def test_a_file_is_deleted() -> None:
    patch = "--- a/old.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-x = 1\n"
    [file_patch] = parse_patch(patch)
    assert file_patch.new_path is None
    assert apply_hunks("x = 1\n", file_patch) == (None, 0)


def test_patching_a_missing_file_is_refused() -> None:
    with pytest.raises(PatchError, match="does not exist"):
        apply(None, "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")


def test_crlf_line_endings_are_kept() -> None:
    result = apply("a\r\nb\r\n", "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n")
    assert result == "a\r\nc\r\n"


def test_a_file_without_a_final_newline_keeps_it_that_way() -> None:
    assert apply("a\nb", "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n") == "a\nc"


def test_no_newline_at_end_of_file_is_understood() -> None:
    patch = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n\\ No newline at end of file\n"
    assert apply("a\n", patch) == "b"


def test_prose_and_git_headers_around_the_diff_are_ignored() -> None:
    patch = """\
Here is the fix:

diff --git a/x b/x
index 0123456..789abcd 100644
--- a/x
+++ b/x
@@ -1 +1 @@
-a
+b
"""
    assert apply("a\n", patch) == "b\n"


def test_a_line_that_breaks_a_hunk_refuses_the_patch() -> None:
    # Without its leading space, "@dataclass" would end the hunk and the lines after it be lost.
    patch = (
        "--- a/x.py\n+++ b/x.py\n@@ -4,2 +4,2 @@\n@dataclass(frozen=True)\n-class P:\n+class I:\n"
    )
    with pytest.raises(PatchError, match=r"expected a hunk header .* got: '@dataclass"):
        parse_patch(patch)


def test_several_files_in_one_patch() -> None:
    patches = parse_patch(
        "--- a/one\n+++ b/one\n@@ -1 +1 @@\n-a\n+b\n--- a/two\n+++ b/two\n@@ -1 +1 @@\n-c\n+d\n"
    )
    assert [p.path for p in patches] == ["one", "two"]


def test_a_removed_line_that_starts_with_dashes_is_not_a_file_header() -> None:
    text = "-- a comment\nx\n"
    assert apply(text, "--- a/f\n+++ b/f\n@@ -1,2 +1,1 @@\n--- a comment\n x\n") == "x\n"


@pytest.mark.parametrize(
    ("patch", "words"),
    [
        ("", "no file in the patch"),
        ("just prose", "no file in the patch"),
        ("--- a/x\n+++ b/x\n", "no hunk for x"),
        ("--- a/x\n+++ b/x\nnot a hunk\n", "expected a hunk header"),
        ("--- /dev/null\n+++ /dev/null\n@@ -1 +1 @@\n-a\n", "both sides"),
        (
            "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n",
            "never changes .github/",
        ),
        ("--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n", r"never changes \.git/"),
        ("--- a/../x\n+++ b/../x\n@@ -1 +1 @@\n-a\n+b\n", "not a path inside"),
        ("--- /etc/passwd\n+++ /etc/passwd\n@@ -1 +1 @@\n-a\n+b\n", "not a path inside"),
        ("--- a/C:/x\n+++ b/C:/x\n@@ -1 +1 @@\n-a\n+b\n", "not a path inside"),
        ('--- "a/x y"\n+++ "b/x y"\n@@ -1 +1 @@\n-a\n+b\n', "quoted file names"),
    ],
)
def test_patches_that_cannot_be_applied_are_refused(patch: str, words: str) -> None:
    with pytest.raises(PatchError, match=words):
        parse_patch(patch)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (CATALOG, CATALOG.replace("sorted(CATALOG)", "sorted(CATALOG.keys())")),
        (CATALOG, CATALOG.replace("from collections.abc import Iterator\n", "")),
        ("a\nb", "a\nc"),
        ("a\nb\n", "a\nb"),
        (None, "new file\n"),
        ("gone\n", None),
    ],
)
def test_a_diff_written_here_applies_back(old: str | None, new: str | None) -> None:
    diff = unified_diff("src/x.py", old, new)
    [file_patch] = parse_patch(diff)
    assert apply_hunks(old, file_patch)[0] == new


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_applies_a_diff_written_here(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_bytes(CATALOG.encode())
    new = CATALOG.replace("sorted(CATALOG)", "sorted(CATALOG.keys())")
    diff = unified_diff("src/x.py", CATALOG, new) + unified_diff("added.py", None, "x = 1\n")
    (tmp_path / "fix.diff").write_bytes(diff.encode())
    git = shutil.which("git")
    assert git is not None
    result = subprocess.run(
        [git, "apply", "--check", "fix.diff"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_the_path_of_a_file_patch() -> None:
    assert FilePatch("a", None, ()).path == "a"
    assert FilePatch(None, "b", ()).path == "b"
