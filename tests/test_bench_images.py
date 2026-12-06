"""Tests for a case's image: its dependencies, read statically, and its build, done once."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ci_agent.allowlist import AllowedCommand, Allowlist
from ci_agent.bench.cases import PYTHON_VERSIONS, Case, Install
from ci_agent.bench.images import (
    BUILD_TIMEOUT_S,
    MAX_REQUIREMENTS,
    PYTHON_IMAGES,
    UV,
    Dependencies,
    ImageError,
    build_image,
    dockerfile,
    image_tag,
    read_dependencies,
    remove_image,
)
from ci_agent.sandbox import IMAGE, Completed
from fake_docker import Call, FakeDocker, done

FAILED_AT = datetime(2026, 8, 14, 10, 22, 31, tzinfo=UTC)
LINT = AllowedCommand("lint", ("ruff", "check", "."), 600.0)
PYPROJECT = """\
[project]
name = "Universal-Pathlib"
version = "0.3.0"
dependencies = ["fsspec>=2024.5", "pathlib-abc==0.5.1; python_version < '3.13'"]

[project.optional-dependencies]
tests = ["pytest>=8", "universal_pathlib[S3]"]
s3 = ["s3fs>=2024.5"]

[dependency-groups]
lint = ["ruff==0.17.2"]
dev = [{include-group = "lint"}, "mypy==2.4.1"]
"""
#: The project's dependencies, as ``packaging`` writes them back.
DEPENDENCIES = ("fsspec>=2024.5", 'pathlib-abc==0.5.1; python_version < "3.13"')
REQUIREMENTS = Install(requirements=("requirements.txt",))
DEPS = Dependencies(("ruff==0.17.2", "pytest==9.2.0"), ("urllib3<3",))


def make_case(
    install: Install | None = None, *, python: str = "3.12", failed_at: datetime = FAILED_AT
) -> Case:
    return Case(
        id="upath-4c1d2e9",
        repository="fsspec/universal_pathlib",
        run_id=47012345678,
        failed_at=failed_at,
        failing_commit="4c1d2e9" + "0" * 33,
        fix_commit="9a8b7c6" + "1" * 33,
        fix_files=("upath/core.py",),
        python=python,
        install=install or Install(),
        allowlist=Allowlist((LINT,), ("lint",)),
        failing="lint",
    )


def checkout(tmp_path: Path, files: dict[str, str]) -> Path:
    """A checkout holding ``files``, written as UTF-8 bytes."""
    root = tmp_path / "checkout"
    root.mkdir()
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    return root


def read(tmp_path: Path, files: dict[str, str], install: Install) -> Dependencies:
    return read_dependencies(make_case(install), checkout(tmp_path, files))


def test_the_project_dependencies_are_read_from_pyproject(tmp_path: Path) -> None:
    deps = read(tmp_path, {"pyproject.toml": PYPROJECT}, Install(dependencies=True))
    assert deps == Dependencies(DEPENDENCIES, ())


def test_a_requirement_on_the_project_stands_for_its_dependencies_and_extras(
    tmp_path: Path,
) -> None:
    deps = read(tmp_path, {"pyproject.toml": PYPROJECT}, Install(extras=("tests",)))
    assert deps.requirements == ("pytest>=8", *DEPENDENCIES, "s3fs>=2024.5")


def test_the_dependencies_and_each_extra_come_once(tmp_path: Path) -> None:
    install = Install(
        dependencies=True,
        extras=("tests", "s3", "Tests"),
        packages=("universal-pathlib[tests]",),
    )
    deps = read(tmp_path, {"pyproject.toml": PYPROJECT}, install)
    assert deps.requirements == (*DEPENDENCIES, "pytest>=8", "s3fs>=2024.5")


def test_a_dependency_group_brings_the_groups_it_includes(tmp_path: Path) -> None:
    deps = read(tmp_path, {"pyproject.toml": PYPROJECT}, Install(groups=("dev",)))
    assert deps == Dependencies(("ruff==0.17.2", "mypy==2.4.1"), ())


def test_requirement_files_are_read_as_pip_reads_them(tmp_path: Path) -> None:
    files = {
        "pyproject.toml": PYPROJECT,
        "requirements.txt": (
            "# What the CI installs\n"
            "-r requirements/base.txt\n"
            "--constraint=constraints.txt\n"
            "-e .[s3]\n"
            "pytest==9.2.0 \\\n"
            "    --hash=sha256:0123 \\\n"
            "    --hash sha256:4567\n"
            "types-requests ; python_version >= '3.11'  # typing stubs\n"
            "--only-binary :all:\n"
            "--only-binary=:all:\n"
            "--prefer-binary\n"
        ),
        # An included file's path is read from the including file's directory.
        "requirements/base.txt": "httpx>=0.28\n-rmore.txt\n",
        "requirements/more.txt": "rich  # pretty output\n",
        "constraints.txt": "urllib3<3\n",
    }
    deps = read(tmp_path, files, REQUIREMENTS)
    assert deps == Dependencies(
        (
            "httpx>=0.28",
            "rich",
            *DEPENDENCIES,
            "s3fs>=2024.5",
            "pytest==9.2.0",
            'types-requests; python_version >= "3.11"',
        ),
        ("urllib3<3",),
    )


def test_a_file_is_included_in_each_form_pip_reads(tmp_path: Path) -> None:
    files = {
        "requirements.txt": (
            "-r a.txt\n--requirement b.txt\n--requirement=c.txt\n-rd.txt\n"
            "-c e.txt\n--constraint=f.txt\n"
        ),
        **{f"{name}.txt": f"{name}\n" for name in "abcd"},
        # What a constraint file includes is a constraint too.
        "e.txt": "e<2\n-r g.txt\n",
        "f.txt": "f<2\n",
        "g.txt": "g<3\n",
    }
    assert read(tmp_path, files, REQUIREMENTS) == Dependencies(
        ("a", "b", "c", "d"), ("e<2", "g<3", "f<2")
    )


def test_a_requirement_file_with_a_byte_order_mark_and_crlf_is_read(tmp_path: Path) -> None:
    root = checkout(tmp_path, {})
    (root / "requirements.txt").write_bytes(b"\xef\xbb\xbfruff==0.17.2\r\nmypy==2.4.1\r\n")
    deps = read_dependencies(make_case(REQUIREMENTS), root)
    assert deps.requirements == ("ruff==0.17.2", "mypy==2.4.1")


def test_packages_are_installed_by_name_without_a_pyproject(tmp_path: Path) -> None:
    install = Install(packages=("ruff==0.17.2", "mypy[faster-cache]==2.4.1"))
    assert read(tmp_path, {}, install) == Dependencies(
        ("ruff==0.17.2", "mypy[faster-cache]==2.4.1"), ()
    )


def test_a_requirement_found_twice_is_installed_once(tmp_path: Path) -> None:
    files = {"pyproject.toml": PYPROJECT, "requirements.txt": "ruff==0.17.2\n"}
    install = Install(
        groups=("lint",), requirements=("requirements.txt",), packages=("ruff==0.17.2",)
    )
    assert read(tmp_path, files, install).requirements == ("ruff==0.17.2",)


def test_a_case_that_installs_nothing_needs_no_pyproject(tmp_path: Path) -> None:
    assert read(tmp_path, {}, Install()) == Dependencies((), ())


DYNAMIC = '[project]\nname = "x"\ndynamic = ["dependencies", "optional-dependencies"]\n'
GROUP_CYCLE = '[dependency-groups]\na = [{include-group = "b"}]\nb = [{include-group = "a"}]\n'


@pytest.mark.parametrize(
    ("files", "install", "message"),
    [
        (
            {"requirements.txt": "--index-url https://example.com/simple\n"},
            REQUIREMENTS,
            "requirements.txt: the option --index-url is not followed here",
        ),
        (
            {"requirements.txt": "-ihttps://example.com/simple\n"},
            REQUIREMENTS,
            "the option -i is not followed here",
        ),
        (
            {"requirements.txt": "--extra-index-url=https://example.com/simple\n"},
            REQUIREMENTS,
            "the option --extra-index-url is not followed here",
        ),
        (
            {"requirements.txt": "--find-links ./wheels\n"},
            REQUIREMENTS,
            "the option --find-links is not followed here",
        ),
        (
            {"requirements.txt": "--no-binary :all:\n"},
            REQUIREMENTS,
            "the option --no-binary is not followed here",
        ),
        (
            {"requirements.txt": "-e ../other\n"},
            REQUIREMENTS,
            "requirements.txt: installs a path or a URL (../other)",
        ),
        (
            {"requirements.txt": "-e git+https://github.com/o/r.git#egg=r\n"},
            REQUIREMENTS,
            "installs a path or a URL",
        ),
        (
            {"requirements.txt": "./wheels/r-1.0-py3-none-any.whl\n"},
            REQUIREMENTS,
            "installs a path or a URL",
        ),
        (
            {"requirements.txt": "r @ https://example.com/r-1.0-py3-none-any.whl\n"},
            REQUIREMENTS,
            "installs a path or a URL",
        ),
        (
            {"requirements.txt": "r==${VERSION}\n"},
            REQUIREMENTS,
            "not a PEP 508 requirement: 'r==${VERSION}'",
        ),
        ({"requirements.txt": "-r\n"}, REQUIREMENTS, "requirements.txt: -r without a file"),
        (
            {"requirements.txt": "-r requirements.txt\n"},
            REQUIREMENTS,
            "requirement files include each other more than 5 deep",
        ),
        ({}, REQUIREMENTS, "no requirement file requirements.txt in the repository"),
        (
            {
                "pyproject.toml": PYPROJECT,
                "requirements.txt": "-c constraints.txt\n",
                "constraints.txt": ".\n",
            },
            REQUIREMENTS,
            "constraints.txt: a constraint on the project itself",
        ),
        (
            {
                "pyproject.toml": PYPROJECT,
                "requirements.txt": "-c constraints.txt\n",
                "constraints.txt": "universal-pathlib<1\n",
            },
            REQUIREMENTS,
            "a constraint on the project itself",
        ),
        (
            {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["r @ https://e.com/r.whl"]'},
            Install(dependencies=True),
            "a requirement with a URL is not installed: r",
        ),
        (
            {"pyproject.toml": '[project]\nname = "x"\ndependencies = "fsspec"\n'},
            Install(dependencies=True),
            "project.dependencies is not a list of strings",
        ),
        ({}, Install(dependencies=True), "the case installs from pyproject.toml, which is missing"),
        ({"pyproject.toml": "[project\n"}, Install(groups=("a",)), "pyproject.toml is not valid"),
        (
            {"pyproject.toml": DYNAMIC},
            Install(dependencies=True),
            "the project's dependencies are dynamic",
        ),
        (
            {"pyproject.toml": DYNAMIC},
            Install(extras=("tests",)),
            "the project's extras are dynamic",
        ),
        (
            {"pyproject.toml": PYPROJECT},
            Install(extras=("docs",)),
            "the project has no extra 'docs'",
        ),
        (
            {"pyproject.toml": PYPROJECT},
            Install(groups=("docs",)),
            "the project has no dependency group 'docs'",
        ),
        (
            {"pyproject.toml": GROUP_CYCLE},
            Install(groups=("a",)),
            "the dependency group 'a' includes itself",
        ),
        (
            {"pyproject.toml": '[dependency-groups]\na = [{path = "x"}]\n'},
            Install(groups=("a",)),
            "the dependency group 'a' has an entry that is not understood",
        ),
        (
            {"pyproject.toml": '[dependency-groups]\na = "ruff"\n'},
            Install(groups=("a",)),
            "the dependency group 'a' is not a list",
        ),
    ],
)
def test_what_cannot_be_installed_safely_is_refused(
    tmp_path: Path, files: dict[str, str], install: Install, message: str
) -> None:
    root = checkout(tmp_path, files)
    with pytest.raises(ImageError, match=re.escape(message)):
        read_dependencies(make_case(install), root)


def test_a_requirement_file_outside_the_repository_is_not_read(tmp_path: Path) -> None:
    root = checkout(tmp_path, {"requirements.txt": "-c ../outside.txt\n"})
    (tmp_path / "outside.txt").write_bytes(b"urllib3<3\n")
    with pytest.raises(ImageError, match=re.escape("no requirement file ../outside.txt")):
        read_dependencies(make_case(REQUIREMENTS), root)


def test_requirements_beyond_the_limit_are_refused(tmp_path: Path) -> None:
    root = checkout(tmp_path, {})
    requirements = root / "requirements.txt"
    requirements.write_bytes("".join(f"package-{n}\n" for n in range(MAX_REQUIREMENTS)).encode())
    assert len(read_dependencies(make_case(REQUIREMENTS), root).requirements) == MAX_REQUIREMENTS
    requirements.write_bytes(b"one-more\n" + requirements.read_bytes())
    with pytest.raises(ImageError, match=f"more than {MAX_REQUIREMENTS} requirements"):
        read_dependencies(make_case(REQUIREMENTS), root)


def test_the_image_installs_wheels_as_they_were_on_the_day_of_the_failure() -> None:
    two_hours_east = timezone(timedelta(hours=2))
    case = make_case(
        python="3.11", failed_at=datetime(2026, 8, 14, 12, 22, 31, tzinfo=two_hours_east)
    )
    lines = dockerfile(case).splitlines()
    base = PYTHON_IMAGES["3.11"]
    assert lines[0] == f"FROM {base} AS build"
    assert UV in lines[1]
    [install] = [line for line in lines if "uv pip install" in line]
    assert "--only-binary :all:" in install
    assert "--exclude-newer 2026-08-14T10:22:31Z" in install
    assert "--no-config" in install
    # The final stage is the base and the environment, nothing of the repository.
    assert lines[-2:] == [f"FROM {base}", "COPY --from=build /venv /venv"]
    copies = [line for line in lines if line.startswith(("COPY", "ADD"))]
    assert copies == ["COPY requirements.txt constraints.txt /deps/", lines[-1]]


def test_the_tag_names_the_case_and_a_hash_of_what_the_image_is_built_from() -> None:
    tag = image_tag(make_case(), DEPS)
    assert re.fullmatch(r"ci-agent-case:upath-4c1d2e9-[0-9a-f]{12}", tag)
    same = Dependencies(("ruff==0.17.2", "pytest==9.2.0"), ("urllib3<3",))
    assert image_tag(make_case(), same) == tag


@pytest.mark.parametrize(
    ("case", "dependencies"),
    [
        (make_case(python="3.13"), DEPS),
        (make_case(failed_at=FAILED_AT + timedelta(days=1)), DEPS),
        (make_case(), Dependencies(("ruff==0.17.3", "pytest==9.2.0"), ("urllib3<3",))),
        (make_case(), Dependencies(("ruff==0.17.2",), ("pytest==9.2.0", "urllib3<3"))),
        (make_case(), Dependencies(("ruff==0.17.2", "pytest==9.2.0"), ())),
    ],
)
def test_the_tag_changes_with_what_the_image_is_built_from(
    case: Case, dependencies: Dependencies
) -> None:
    assert image_tag(case, dependencies) != image_tag(make_case(), DEPS)


def test_an_image_is_built_from_a_context_of_three_files() -> None:
    context: dict[str, bytes] = {}

    def answer(call: Call) -> Completed:
        if call.args[:2] == ("image", "inspect"):
            return done(1, "Error: No such image")
        if call.args[:1] == ("build",):
            context.update({path.name: path.read_bytes() for path in Path(call.args[-1]).iterdir()})
        return done()

    docker = FakeDocker(answer)
    case = make_case()
    tag = build_image(case, DEPS, docker=docker)
    assert tag == image_tag(case, DEPS)
    build = docker.calls[-1]
    assert build.args[:-1] == (
        "build", "--progress", "plain", "--tag", tag,
        "--label", "ci-agent=1", "--label", "ci-agent-case=upath-4c1d2e9",
    )  # fmt: skip
    assert build.timeout_s == BUILD_TIMEOUT_S
    assert context == {
        "Dockerfile": dockerfile(case).encode(),
        "requirements.txt": b"ruff==0.17.2\npytest==9.2.0\n",
        "constraints.txt": b"urllib3<3\n",
    }
    assert not Path(build.args[-1]).exists()


def test_an_image_already_built_is_reused() -> None:
    docker = FakeDocker()
    tag = build_image(make_case(), DEPS, docker=docker)
    assert [call.args for call in docker.calls] == [
        ("image", "inspect", "--format", "{{.Id}}", tag)
    ]


@pytest.mark.parametrize(
    ("exit_code", "ending"), [(1, "it failed"), (None, "the time limit was reached")]
)
def test_a_build_that_fails_says_how_and_shows_the_end_of_its_output(
    exit_code: int | None, ending: str
) -> None:
    output = "".join(f"step {n}\n" for n in range(1, 31))

    def answer(call: Call) -> Completed:
        return done(exit_code, output) if call.args[:1] == ("build",) else done(1)

    with pytest.raises(ImageError) as failed:
        build_image(make_case(), DEPS, docker=FakeDocker(answer))
    assert str(failed.value).splitlines() == [
        f"the image could not be built, {ending}:",
        *(f"step {n}" for n in range(6, 31)),
    ]


def test_only_the_image_of_a_case_is_removed() -> None:
    docker = FakeDocker()
    tag = "ci-agent-case:upath-4c1d2e9-0123456789ab"
    assert remove_image(tag, docker=docker)
    assert [call.args for call in docker.calls] == [("image", "rm", tag)]
    with pytest.raises(ValueError, match="not the image of a case"):
        remove_image(IMAGE, docker=docker)
    assert len(docker.calls) == 1


def test_an_image_docker_cannot_remove_says_so() -> None:
    docker = FakeDocker(lambda call: done(1, "image is being used"))
    assert not remove_image("ci-agent-case:upath-4c1d2e9-0123456789ab", docker=docker)


def test_each_python_version_has_a_base_image_pinned_by_digest() -> None:
    assert tuple(PYTHON_IMAGES) == PYTHON_VERSIONS
    for version, image in PYTHON_IMAGES.items():
        assert re.fullmatch(rf"python:{re.escape(version)}-slim@sha256:[0-9a-f]{{64}}", image)
    assert PYTHON_IMAGES["3.12"] == IMAGE
