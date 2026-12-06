"""Tests for the rules that refuse a fix hiding a failure (ADR-0003).

The honest fixes are those of the demo repository's five broken branches; the other cases are the
usual ways to turn a check green without fixing anything.
"""

from __future__ import annotations

import pytest

from ci_agent.masking import find_masking, is_test_file
from ci_agent.patch import parse_patch, unified_diff

PYPROJECT = """\
[project]
name = "invoicer"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = []

[project.optional-dependencies]
dev = [
    "mypy==2.4.1",
    "pytest==9.2.0",
    "ruff==0.17.6",
]

[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = ["E", "W", "F", "I", "B", "UP"]

[tool.mypy]
strict = true
files = ["src", "tests"]
mypy_path = "src"

[tool.pytest.ini_options]
testpaths = ["tests"]
python_files = ["test_*.py"]
pythonpath = ["src"]
addopts = "-ra"
"""

CATALOG = '''\
"""A small product catalog, and invoice lines built from it."""

from collections.abc import Iterator
from dataclasses import dataclass


def line_for(code: str, quantity: int = 1) -> Line:
    """An invoice line for a catalog product."""
    product = find_product(code)
    return Line(product.name, product.unit_price, quantity)
'''

TEST_CATALOG = """\
from decimal import Decimal

import pytest

from invoicer.catalog import codes, find_product, line_for


def test_line_for_uses_the_catalog_price() -> None:
    assert line_for("PEN", 3).total == Decimal("4.50")


def test_codes_are_sorted() -> None:
    assert codes() == ["INK", "NB-A5", "PEN"]
"""


def findings(
    files: dict[str, tuple[str | None, str | None]],
    pyproject: tuple[str | None, str | None] = (PYPROJECT, PYPROJECT),
) -> list[str]:
    """The findings on a diff that changes ``files`` (path: before, after) and pyproject.toml."""
    changes = dict(files)
    if pyproject[0] != pyproject[1]:
        changes["pyproject.toml"] = pyproject
    diff = "".join(unified_diff(path, old, new) for path, (old, new) in changes.items())
    return find_masking(parse_patch(diff), *pyproject)


def edit(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new, 1)


# The honest fixes of the five broken branches.


def test_removing_an_unused_import_hides_nothing() -> None:
    fixed = edit(CATALOG, "from collections.abc import Iterator\n", "")
    assert findings({"src/invoicer/catalog.py": (CATALOG, fixed)}) == []


def test_restoring_a_none_check_hides_nothing() -> None:
    fixed = edit(
        CATALOG,
        "    product = find_product(code)\n",
        "    product = find_product(code)\n    if product is None:\n"
        "        raise KeyError(f'unknown product code: {code!r}')\n",
    )
    assert findings({"src/invoicer/catalog.py": (CATALOG, fixed)}) == []


def test_fixing_the_code_a_test_checks_hides_nothing() -> None:
    old = "        return to_cents(self.subtotal() * self.vat_rate)\n"
    new = "        return to_cents((self.subtotal() - self.discount()) * self.vat_rate)\n"
    assert findings({"src/invoicer/invoice.py": (old, new)}) == []


def test_declaring_a_missing_dependency_hides_nothing() -> None:
    fixed = edit(PYPROJECT, "dependencies = []", 'dependencies = ["humanize>=4"]')
    assert findings({}, (PYPROJECT, fixed)) == []


def test_correcting_which_files_pytest_collects_hides_nothing() -> None:
    broken = edit(PYPROJECT, '["test_*.py"]', '["*_test.py"]')
    assert findings({}, (broken, PYPROJECT)) == []


# Tests removed or weakened.


def test_deleting_or_renaming_a_test_file_is_refused() -> None:
    assert findings({"tests/test_catalog.py": (TEST_CATALOG, None)}) == [
        "deletes the test file tests/test_catalog.py"
    ]
    # A rename with a context-only hunk, as Claude may write one.
    renamed = "--- a/tests/test_catalog.py\n+++ b/tests/old_catalog.txt\n@@ -1 +1 @@\n x\n"
    assert find_masking(parse_patch(renamed), PYPROJECT, PYPROJECT) == [
        "renames the test file tests/test_catalog.py to tests/old_catalog.txt"
    ]


def test_removing_a_test_is_refused() -> None:
    weakened = edit(
        TEST_CATALOG,
        '\n\ndef test_codes_are_sorted() -> None:\n    assert codes() == ["INK", "NB-A5", "PEN"]\n',
        "",
    )
    assert findings({"tests/test_catalog.py": (TEST_CATALOG, weakened)}) == [
        "removes or renames a test in tests/test_catalog.py: def test_codes_are_sorted() -> None:",
        'changes or removes an assertion in tests/test_catalog.py: assert codes() == ["INK", '
        '"NB-A5", "PEN"]',
    ]


def test_changing_what_a_test_expects_is_refused() -> None:
    weakened = edit(TEST_CATALOG, 'Decimal("4.50")', 'Decimal("4.95")')
    assert findings({"tests/test_catalog.py": (TEST_CATALOG, weakened)}) == [
        "changes or removes an assertion in tests/test_catalog.py: "
        'assert line_for("PEN", 3).total == Decimal("4.50")'
    ]


def test_moving_a_test_unchanged_or_editing_its_imports_is_allowed() -> None:
    moved = edit(TEST_CATALOG, "from decimal import Decimal\n\n", "")
    moved = edit(moved, "import pytest\n", "import pytest\nfrom decimal import Decimal\n")
    assert findings({"tests/test_catalog.py": (TEST_CATALOG, moved)}) == []


# Skips and silencers.


@pytest.mark.parametrize(
    "line",
    [
        '@pytest.mark.skip(reason="flaky")',
        "@pytest.mark.skipif(True, reason='later')",
        "@pytest.mark.xfail",
        'humanize = pytest.importorskip("humanize")',
        "    pytest.skip('not now')",
        "@unittest.skip('not now')",
    ],
)
def test_skipping_a_test_is_refused(line: str) -> None:
    changed = edit(TEST_CATALOG, "def test_codes_are_sorted", f"{line}\ndef test_codes_are_sorted")
    (finding,) = findings({"tests/test_catalog.py": (TEST_CATALOG, changed)})
    assert finding == f"skips a test in tests/test_catalog.py: {line.strip()}"


@pytest.mark.parametrize(
    "comment",
    [
        "# noqa: F401",
        "# noqa",
        "# type: ignore[union-attr]",
        "# pyright: ignore",
        "# basedpyright: ignore[reportAny]",
        "# fmt: skip",
        "# fmt: off",
        "#type:ignore",
    ],
)
def test_silencing_a_check_is_refused(comment: str) -> None:
    line = "    return Line(product.name, product.unit_price, quantity)"
    changed = edit(CATALOG, line, f"{line}  {comment}")
    (finding,) = findings({"src/invoicer/catalog.py": (CATALOG, changed)})
    assert finding == f"silences a check in src/invoicer/catalog.py: {line.strip()}  {comment}"


def test_a_whole_file_silenced_is_refused() -> None:
    for header in ("# ruff: noqa\n", "# mypy: ignore-errors\n"):
        changed = header + CATALOG
        (finding,) = findings({"src/invoicer/catalog.py": (CATALOG, changed)})
        assert finding.startswith("silences a check in src/invoicer/catalog.py: # ")


def test_a_line_that_already_had_a_silencer_may_change() -> None:
    old = "x = load()  # type: ignore[no-untyped-call]\n"
    new = "x = load(strict=True)  # type: ignore[no-untyped-call]\n"
    assert findings({"src/invoicer/legacy.py": (old, new)}) == []


# The checks' configuration and the tools themselves.


@pytest.mark.parametrize(
    ("change", "finding"),
    [
        (
            ('select = ["E", "W", "F", "I", "B", "UP"]', 'select = ["E", "W", "I", "B", "UP"]'),
            "changes the configuration of ruff in pyproject.toml",
        ),
        (
            ("[tool.ruff.lint]\n", '[tool.ruff.lint]\nignore = ["F401"]\n'),
            "changes the configuration of ruff in pyproject.toml",
        ),
        (
            ("line-length = 100", "line-length = 200"),
            "changes the configuration of ruff in pyproject.toml",
        ),
        (
            ("strict = true\n", "strict = true\nignore_missing_imports = true\n"),
            "changes the configuration of mypy in pyproject.toml",
        ),
        (
            (
                'mypy_path = "src"\n',
                'mypy_path = "src"\n\n[[tool.mypy.overrides]]\n'
                'module = "humanize"\nignore_missing_imports = true\n',
            ),
            "changes the configuration of mypy in pyproject.toml",
        ),
        (
            ('addopts = "-ra"', "addopts = \"-ra -k 'not vat'\""),
            "adds -k 'not vat' to pytest's addopts",
        ),
        (
            ('addopts = "-ra"', 'addopts = "-ra --deselect=tests/test_invoice.py"'),
            "adds --deselect=tests/test_invoice.py to pytest's addopts",
        ),
        (
            ('testpaths = ["tests"]', 'testpaths = ["tests/unit"]'),
            "removes 'tests' from pytest's testpaths",
        ),
        (
            ('addopts = "-ra"', 'addopts = "-ra"\nnorecursedirs = ["tests"]'),
            "adds 'tests' to pytest's norecursedirs",
        ),
        (
            ('addopts = "-ra"', 'addopts = "-ra"\nfilterwarnings = ["ignore::DeprecationWarning"]'),
            "adds 'ignore::DeprecationWarning' to pytest's filterwarnings",
        ),
        (
            ('"ruff==0.17.6"', '"ruff==0.1.0"'),
            "changes the requirements of the checks' tools: mypy==2.4.1, pytest==9.2.0, "
            "ruff==0.17.6 became mypy==2.4.1, pytest==9.2.0, ruff==0.1.0",
        ),
        (
            ('    "mypy==2.4.1",\n', ""),
            "changes the requirements of the checks' tools: mypy==2.4.1, pytest==9.2.0, "
            "ruff==0.17.6 became pytest==9.2.0, ruff==0.17.6",
        ),
    ],
)
def test_relaxing_a_check_in_pyproject_is_refused(change: tuple[str, str], finding: str) -> None:
    assert findings({}, (PYPROJECT, edit(PYPROJECT, *change))) == [finding]


@pytest.mark.parametrize("tool", ["pyright", "basedpyright", "black", "flake8"])
def test_relaxing_another_check_in_pyproject_is_refused(tool: str) -> None:
    configured = PYPROJECT + f'\n[tool.{tool}]\nmode = "strict"\n'
    relaxed = edit(configured, '"strict"', '"basic"')
    added = PYPROJECT + f'\n[tool.{tool}]\nexclude = ["src"]\n'
    finding = f"changes the configuration of {tool} in pyproject.toml"
    assert findings({}, (configured, relaxed)) == [finding]
    assert findings({}, (PYPROJECT, added)) == [finding]


def test_pinning_another_pyright_is_refused() -> None:
    pinned = edit(
        PYPROJECT, '    "ruff==0.17.6",\n', '    "ruff==0.17.6",\n    "pyright==1.1.400",\n'
    )
    assert findings({}, (PYPROJECT, pinned)) == [
        "changes the requirements of the checks' tools: mypy==2.4.1, pytest==9.2.0, "
        "ruff==0.17.6 became mypy==2.4.1, pyright==1.1.400, pytest==9.2.0, ruff==0.17.6"
    ]


def test_harmless_pytest_options_are_allowed() -> None:
    changed = edit(PYPROJECT, 'addopts = "-ra"', 'addopts = "-ra -q --strict-markers --tb=short"')
    assert findings({}, (PYPROJECT, changed)) == []


def test_turning_xfail_strict_off_is_refused() -> None:
    strict = edit(PYPROJECT, 'addopts = "-ra"', 'addopts = "-ra"\nxfail_strict = true')
    assert findings({}, (strict, PYPROJECT)) == ["turns off pytest's xfail_strict"]


def test_pytest_native_configuration_is_read_too() -> None:
    native = PYPROJECT + '\n[tool.pytest]\naddopts = ["-ra"]\n'
    relaxed = edit(
        native, 'addopts = ["-ra"]', 'addopts = ["-ra", "--ignore=tests/test_invoice.py"]'
    )
    assert findings({}, (native, relaxed)) == [
        "adds --ignore=tests/test_invoice.py to pytest's addopts"
    ]


def test_an_unreadable_pyproject_is_refused() -> None:
    assert findings({}, (PYPROJECT, PYPROJECT + "[tool.ruff\n")) == [
        "makes pyproject.toml unreadable"
    ]


@pytest.mark.parametrize(
    "path",
    [
        "conftest.py",
        "tests/conftest.py",
        "src/invoicer/ruff.toml",
        "mypy.ini",
        "pyrightconfig.json",
        ".flake8",
        "setup.cfg",
    ],
)
def test_changing_a_file_that_configures_the_checks_is_refused(path: str) -> None:
    assert findings({path: (None, "x = 1\n")}) == [f"changes {path}, which configures the checks"]


def test_a_configuration_below_the_root_is_refused() -> None:
    assert findings({"src/pyproject.toml": (None, "[tool.ruff]\n")}) == [
        "changes src/pyproject.toml, a configuration below the repository's root"
    ]


@pytest.mark.parametrize(
    ("path", "module"),
    [
        ("src/pytest/__init__.py", "pytest"),
        ("src/_pytest/main.py", "_pytest"),
        ("mypy.py", "mypy"),
        ("src/sitecustomize.py", "sitecustomize"),
        ("ruff/__main__.py", "ruff"),
        ("pyright/__init__.py", "pyright"),
        ("src/basedpyright.py", "basedpyright"),
        ("black/__init__.py", "black"),
        ("src/pyflakes/checker.py", "pyflakes"),
    ],
)
def test_a_file_that_would_stand_in_for_a_tool_is_refused(path: str, module: str) -> None:
    assert findings({path: (None, "raise SystemExit(0)\n")}) == [
        f"writes {path}, which would stand in for {module} when checks run"
    ]


def test_files_of_the_project_with_tool_like_names_are_allowed() -> None:
    assert findings({"src/invoicer/pytest_helpers.py": (None, "x = 1\n")}) == []
    assert findings({"docs/mypy.md": (None, "notes\n")}) == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_money.py", True),
        ("tests/helpers.py", True),
        ("src/invoicer/money_test.py", True),
        ("test/data/sample.py", True),
        ("conftest.py", True),
        ("src/invoicer/money.py", False),
        ("tests/data.json", False),
        ("src/invoicer/testing.py", False),
    ],
)
def test_which_files_are_test_files(path: str, expected: bool) -> None:
    assert is_test_file(path) is expected
