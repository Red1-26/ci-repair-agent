# ADR-0003 — Verify a fix in a fresh container, and refuse a fix that hides the failure

- Status: Accepted
- Date: 2026-12-05
- Amended: 2026-12-06, for the benchmark (ADR-0004): each repository's own checks, a case's image in
  place of a new install, and pyright, black and flake8 among the checks' tools

## Context
ADR-0001 requires the failing command to pass after the patch, in a fresh checkout, and leaves open
how to reject a fix that only silences the failure. The owner decided the principle in the Phase 1
brief: the command that failed passes again in a new container, the other tests do not regress, and
a fix that hides the failure (a test deleted or skipped, a workflow changed) is refused. This ADR
writes down how.

What the loop produces is a diff, written by Claude after reading untrusted data (project rules,
rule 2). The usual ways to turn a check green without fixing anything are known: skip or delete the
failing test, change what it expects, add `# noqa` or `# type: ignore`, ignore the rule or exclude
the file in the tool's configuration, pin another version of the tool.

## Decision
A fix is verified after the loop ends, on its diff alone. The verdict is "verified" or "refused",
with every reason found.

### A fresh start
- The repository's archive at the failed commit is extracted again into a new temporary directory,
  and the diff is applied to it, whole, by the parser that `apply_patch` uses.
- A new dependencies volume is installed from the patched `pyproject.toml`, the same way as in
  ADR-0002: it is the only other step with network access. A benchmark case's image holds its
  dependencies already (ADR-0004): nothing is installed, and a fix that changes the dependencies
  is refused before anything runs (requirement and lock files, `setup.py`, `setup.cfg`, and the
  tables of the root `pyproject.toml` that declare dependencies), since the image cannot follow it.
- Each command runs in a new container with the options of ADR-0002.

### What must pass
1. The command that failed.
2. Every check of the allowlist: `lint`, `format`, `typecheck` and `test` for `ci-agent fix`; the
   checks of its CI for a benchmark case (ADR-0004).
3. When a check is the `test` command, the test run passes at least as many tests as the baseline:
   the test run on the checkout as the failed commit left it, with its own dependencies, made
   before the loop starts. Both are counted from pytest's summary line.

### What is refused
Read from the diff, before anything runs; a fix with any of these is not run at all.
- **Tests removed or weakened.** A test file deleted or renamed. In a test file (`test_*.py`,
  `*_test.py`, or a Python file under a `tests/` or `test/` directory), a removed line that
  defines a test or holds an assertion (`assert`, `pytest.raises`, `pytest.approx`,
  `pytest.warns`, `self.assert…`) and does not come back unchanged: a changed expected value is a
  removed assertion.
- **Skips and silencers.** More lines than before, in a Python file, that skip a test
  (`pytest.skip`, `pytest.xfail`, the `skip`, `skipif` and `xfail` marks, `importorskip`,
  `unittest.skip`) or silence a check (`# noqa`, `# ruff: noqa`, `# type: ignore`, `# fmt: off`,
  `# fmt: skip`, the `# mypy:`, `# pyright:` and `# basedpyright:` comments, `no_type_check`).
- **The checks' configuration.** Any change to the configuration of ruff, mypy, pyright, black or
  flake8: `[tool.ruff]`, `[tool.mypy]`, `[tool.pyright]`, `[tool.basedpyright]`, `[tool.black]` and
  `[tool.flake8]` in `pyproject.toml`, `ruff.toml`, `.ruff.toml`, `mypy.ini`, `.mypy.ini`,
  `pyrightconfig.json`, `.flake8`. Any change to
  `conftest.py`, `pytest.ini`, `setup.cfg` or `tox.ini`, and to a `pyproject.toml` below the
  repository's root. In pytest's table of the root `pyproject.toml` (`[tool.pytest.ini_options]`
  or `[tool.pytest]`), only the changes that relax the test run: an option added to `addopts`
  other than those that change what is shown, not what passes (`-q`, `-v`, `-r…`, `-x`, `-s`,
  `--strict-markers`, `--strict-config`, `--tb=…`, `--import-mode=…`, `--durations=…`,
  `--color=…`), an entry added to `norecursedirs`, an entry removed from `testpaths`, an `ignore`
  added to `filterwarnings`, `xfail_strict` turned off. A wrong pytest configuration is a cause the
  agent must be able to fix: the playground's `break/config` is one.
- **The checks' versions.** Any change to the requirements of ruff, mypy, pyright, basedpyright,
  black, flake8 or pytest.
- **A stand-in for a tool.** A file written at the root or under `src/`, which are first on the
  checks' path, that Python would import in place of a tool or at startup: a module or package
  named `pytest`, `_pytest`, `pluggy`, `py`, `iniconfig`, `mypy`, `mypyc`, `mypy_extensions`,
  `ruff`, `pyright`, `basedpyright`, `nodejs_wheel`, `black`, `flake8`, `pyflakes`, `pycodestyle`,
  `mccabe`, `sitecustomize` or `usercustomize`.
- **The CI workflows.** `apply_patch` already refuses any change under `.github/`.

## Consequences
- The rules are strict on purpose, and some correct fixes are refused: a test that was itself wrong,
  a configuration of ruff or mypy that was itself wrong. The benchmark will show whether that costs
  more than it protects; the rules can be relaxed then, with an ADR.
- Tests are counted, not identified: a test deleted and another one added keep the count. The diff
  rules catch the deletion in Python test files; per-test results (JUnit XML) would need a writable
  mount from the container to the host, and parsing XML written by the analyzed code, for little
  more in Phase 1.
- A dependency fix is judged here only: the loop has no network to install it (ADR-0002).
- Verification costs one dependency install (about 30 s on the playground) and four or five
  containers.
- The rules read the diff as text. A fix that hides a failure in a way they do not know passes them;
  the checks and the test count are the second line.
