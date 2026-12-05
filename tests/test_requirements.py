"""Tests for reading the analyzed repository's dependencies from its pyproject.toml."""

from __future__ import annotations

import pytest

from ci_agent.requirements import RequirementsError, read_requirements

PLAYGROUND = """
[project]
name = "invoicer"
requires-python = ">=3.12"
dependencies = []

[project.optional-dependencies]
dev = ["mypy==2.4.1", "pytest==9.2.0", "ruff==0.17.6"]
"""


def test_the_playground_installs_its_dev_tools() -> None:
    assert read_requirements(PLAYGROUND) == ("mypy==2.4.1", "pytest==9.2.0", "ruff==0.17.6")


def test_dependencies_come_first_then_every_extra_without_repeats() -> None:
    pyproject = """
[project]
name = "app"
dependencies = ["Humanize >= 4", "requests[socks]>=2 ; python_version >= '3.12'"]
[project.optional-dependencies]
test = ["pytest", "humanize>=4"]
lint = ["ruff"]
"""
    assert read_requirements(pyproject) == (
        "Humanize>=4",
        'requests[socks]>=2; python_version >= "3.12"',
        "pytest",
        "humanize>=4",
        "ruff",
    )


def test_a_self_reference_adds_nothing() -> None:
    pyproject = """
[project]
name = "My_App"
[project.optional-dependencies]
test = ["pytest"]
all = ["my-app[test]"]
"""
    assert read_requirements(pyproject) == ("pytest",)


def test_a_project_without_dependencies_installs_nothing() -> None:
    assert read_requirements('[project]\nname = "x"\n') == ()


@pytest.mark.parametrize(
    ("pyproject", "words"),
    [
        ("not toml [", "not valid TOML"),
        ('[tool.poetry]\nname = "x"', r"no \[project\] table"),
        ('[project]\nname = "x"\ndynamic = ["dependencies"]', "dependencies as dynamic"),
        ('[project]\nname = "x"\ndynamic = ["optional-dependencies"]', "as dynamic"),
        ('[project]\nname = "x"\ndependencies = "requests"', "is not a list"),
        ('[project]\nname = "x"\ndependencies = [1]', "not a string"),
        ('[project]\nname = "x"\noptional-dependencies = ["x"]', "is not a table"),
        ('[project]\nname = "x"\ndependencies = ["evil @ https://evil.example/e.whl"]', "URL"),
        ('[project]\nname = "x"\ndependencies = ["--index-url=https://evil.example"]', "PEP 508"),
        ('[project]\nname = "x"\ndependencies = ["-r requirements.txt"]', "PEP 508"),
        ('[project]\nname = "x"\ndependencies = ["./local/path"]', "PEP 508"),
    ],
)
def test_what_cannot_be_installed_safely_is_refused(pyproject: str, words: str) -> None:
    with pytest.raises(RequirementsError, match=words):
        read_requirements(pyproject)


def test_too_many_requirements_are_refused() -> None:
    names = ", ".join(f'"p{i}"' for i in range(201))
    with pytest.raises(RequirementsError, match="more than 200"):
        read_requirements(f'[project]\nname = "x"\ndependencies = [{names}]')


def test_a_very_long_requirement_is_refused() -> None:
    with pytest.raises(RequirementsError, match="longer than"):
        read_requirements(f'[project]\nname = "x"\ndependencies = ["{"a" * 400}"]')


def test_no_requirement_can_look_like_an_option() -> None:
    # Every requirement starts with a project name, so pip can never read one as an option.
    pyproject = '[project]\nname = "x"\ndependencies = [" pytest", "Ruff>=0.17"]'
    assert all(r[0].isalnum() for r in read_requirements(pyproject))
