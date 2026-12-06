"""One Docker image per benchmark case, built once with its dependencies (ADR-0004).

The dependencies are read from the failing commit's files, statically, as in ADR-0002: the
``[project]`` dependencies, extras and groups the case names, its requirement files, and the
packages its CI installs by name. Each requirement is parsed as PEP 508 and written back by
``packaging``: nothing pip or uv would read as an option gets through, and the project itself is
never built or installed. A requirement on the project itself (``-e .[test]`` in a requirement
file, ``name[test]`` in an extra) stands for its dependencies and those extras.

The image is built in two stages. The first installs uv, then, with it, the requirements into
``/venv``: wheels only, as they were on the day of the failed run (``--exclude-newer``). The second
starts again from the same base and copies ``/venv`` alone. The build context holds the Dockerfile
and the two requirement lists, never a file of the repository. The tag names the case and a hash of
what the image is built from: the same inputs give the same tag, and a built image is reused.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path, PurePosixPath
from typing import Any, cast

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from ci_agent.bench.cases import Case
from ci_agent.checkout import temporary_directory
from ci_agent.sandbox import IMAGE, Docker

#: python:3.X-slim, pinned by digest, one per Python version a case may name; 3.12 is the image of
#: the sandbox (ADR-0002).
PYTHON_IMAGES = {
    "3.10": "python:3.10-slim"
    "@sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d",
    "3.11": "python:3.11-slim"
    "@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34",
    "3.12": IMAGE,
    "3.13": "python:3.13-slim"
    "@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7",
    "3.14": "python:3.14-slim"
    "@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604",
}
#: The installer, in the first stage only.
UV = "uv==0.13.12"
REPOSITORY = "ci-agent-case"
MAX_REQUIREMENTS = 400
MAX_INCLUDE_DEPTH = 5
BUILD_TIMEOUT_S = 1800

#: Options of a requirement file that change nothing here: every package is a wheel already.
_HARMLESS_OPTIONS = frozenset({"--prefer-binary", "--only-binary=:all:"})
_INCLUDE_OPTIONS = {"-r": False, "--requirement": False, "-c": True, "--constraint": True}
_EDITABLE_OPTIONS = frozenset({"-e", "--editable"})
#: A comment: ``#`` at the start of a line or after a space (pip's rule).
_COMMENT = re.compile(r"(?:^|\s+)#.*$")
#: The hashes pip-compile writes after a requirement.
_HASH = re.compile(r"\s+--hash[=\s]+\S+")
#: The project itself, as pip reads it from the repository's root: ``.`` with optional extras.
_PROJECT = re.compile(r"\.(?:\[(?P<extras>[A-Za-z0-9._, -]*)\])?")


class ImageError(Exception):
    """The case's image cannot be built: its dependencies cannot be read safely, or the build
    failed. The case drops out."""


@dataclass(frozen=True)
class Dependencies:
    """What the image installs: PEP 508 requirements and constraints, each written back by
    ``packaging``, in the order they were found and without repeats."""

    requirements: tuple[str, ...]
    constraints: tuple[str, ...]


def read_dependencies(case: Case, checkout: Path) -> Dependencies:
    """The case's requirements and constraints, from the files of ``checkout``, its failing
    commit."""
    reader = _Reader(checkout)
    install = case.install
    if install.dependencies or install.extras:
        reader.add_project(install.dependencies, install.extras)
    for group in install.groups:
        reader.add_group(group, ())
    for path in install.requirements:
        reader.add_file(path, constraint=False, depth=0)
    for package in install.packages:
        reader.add(package, constraint=False)
    return reader.result()


def dockerfile(case: Case) -> str:
    base = PYTHON_IMAGES[case.python]
    exclude_newer = case.failed_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    install = shlex.join(
        [
            "uv", "pip", "install", "--python", "/venv/bin/python", "--no-config", "--no-cache",
            "--link-mode", "copy", "--compile-bytecode", "--only-binary", ":all:",
            "--exclude-newer", exclude_newer,
            "--constraints", "/deps/constraints.txt", "--requirements", "/deps/requirements.txt",
        ]
    )  # fmt: skip
    return "\n".join(
        [
            f"FROM {base} AS build",
            "RUN python -m pip install --no-cache-dir --disable-pip-version-check "
            f"--root-user-action=ignore --only-binary :all: {UV}",
            "COPY requirements.txt constraints.txt /deps/",
            "RUN uv venv --no-config --python /usr/local/bin/python /venv "
            f"&& if [ -s /deps/requirements.txt ]; then {install}; fi",
            f"FROM {base}",
            "COPY --from=build /venv /venv",
            "",
        ]
    )


def image_tag(case: Case, dependencies: Dependencies) -> str:
    """``ci-agent-case:<id>-<hash>``, the hash of everything the image is built from."""
    digest = hashlib.sha256(dockerfile(case).encode())
    for line in (*dependencies.requirements, "--", *dependencies.constraints):
        digest.update(line.encode() + b"\n")
    return f"{REPOSITORY}:{case.id}-{digest.hexdigest()[:12]}"


def build_image(case: Case, dependencies: Dependencies, *, docker: Docker) -> str:
    """The case's image, built unless it is here already; its tag."""
    tag = image_tag(case, dependencies)
    if docker.run(["image", "inspect", "--format", "{{.Id}}", tag], timeout_s=30).exit_code == 0:
        return tag
    with temporary_directory() as context:
        (context / "Dockerfile").write_bytes(dockerfile(case).encode())
        (context / "requirements.txt").write_bytes(_lines(dependencies.requirements))
        (context / "constraints.txt").write_bytes(_lines(dependencies.constraints))
        built = docker.run(
            ["build", "--progress", "plain", "--tag", tag, "--label", "ci-agent=1",
             "--label", f"ci-agent-case={case.id}", str(context)],
            timeout_s=BUILD_TIMEOUT_S,
        )  # fmt: skip
    if built.exit_code != 0:
        ending = "the time limit was reached" if built.exit_code is None else "it failed"
        output = built.output.decode("utf-8", errors="replace").strip().splitlines()[-25:]
        raise ImageError(f"the image could not be built, {ending}:\n" + "\n".join(output))
    return tag


def remove_image(tag: str, *, docker: Docker) -> bool:
    """Remove a case's image, to give its disk space back; whether Docker did."""
    if not tag.startswith(f"{REPOSITORY}:"):
        raise ValueError(f"not the image of a case: {tag}")
    return docker.run(["image", "rm", tag], timeout_s=120).exit_code == 0


def _lines(values: Sequence[str]) -> bytes:
    return "".join(f"{value}\n" for value in values).encode()


class _Reader:
    """Gathers the requirements and constraints, following the repository's files."""

    def __init__(self, checkout: Path) -> None:
        self.checkout = checkout.resolve()
        self.requirements: list[str] = []
        self.constraints: list[str] = []
        self._pyproject: dict[str, Any] | None = None
        self._extras_added: set[str] = set()
        self._dependencies_added = False

    def result(self) -> Dependencies:
        requirements = tuple(dict.fromkeys(self.requirements))
        if len(requirements) > MAX_REQUIREMENTS:
            raise ImageError(f"more than {MAX_REQUIREMENTS} requirements")
        return Dependencies(requirements, tuple(dict.fromkeys(self.constraints)))

    def add(self, text: str, *, constraint: bool) -> None:
        """One requirement; a requirement on the project itself adds its dependencies instead."""
        try:
            requirement = Requirement(text)
        except InvalidRequirement as error:
            raise ImageError(f"not a PEP 508 requirement: {text!r} ({error})") from None
        if requirement.url is not None:
            raise ImageError(f"a requirement with a URL is not installed: {requirement.name}")
        if canonicalize_name(requirement.name) == self._own_name():
            if constraint:
                raise ImageError("a constraint on the project itself")
            self.add_project(True, tuple(sorted(requirement.extras)))
            return
        (self.constraints if constraint else self.requirements).append(str(requirement))

    def add_project(self, dependencies: bool, extras: Sequence[str]) -> None:
        project = self._project()
        dynamic = project.get("dynamic", [])
        dynamic = cast("list[object]", dynamic) if isinstance(dynamic, list) else []
        if dependencies and not self._dependencies_added:
            if "dependencies" in dynamic:
                raise ImageError(
                    "the project's dependencies are dynamic: only static ones are read"
                )
            self._dependencies_added = True
            for text in _list(project.get("dependencies", []), "project.dependencies"):
                self.add(text, constraint=False)
        optional: object = project.get("optional-dependencies", {})
        # Extras are compared by their normalized names (PEP 685), as pip and uv do.
        known = (
            {canonicalize_name(key): key for key in cast("dict[str, object]", optional)}
            if isinstance(optional, dict)
            else {}
        )
        for extra in extras:
            name = canonicalize_name(extra)
            if name in self._extras_added:
                continue
            if "optional-dependencies" in dynamic:
                raise ImageError("the project's extras are dynamic: only static ones are read")
            if name not in known:
                raise ImageError(f"the project has no extra {extra!r}")
            self._extras_added.add(name)
            values = cast("dict[str, object]", optional)[known[name]]
            for text in _list(values, f"the extra {extra}"):
                self.add(text, constraint=False)

    def add_group(self, name: str, seen: tuple[str, ...]) -> None:
        """A dependency group, with the groups it includes (PEP 735)."""
        if name in seen:
            raise ImageError(f"the dependency group {name!r} includes itself")
        groups: object = self._load().get("dependency-groups", {})
        if not isinstance(groups, dict) or name not in groups:
            raise ImageError(f"the project has no dependency group {name!r}")
        entries: object = cast("dict[str, object]", groups)[name]
        if not isinstance(entries, list):
            raise ImageError(f"the dependency group {name!r} is not a list")
        for entry in cast("list[object]", entries):
            if isinstance(entry, str):
                self.add(entry, constraint=False)
                continue
            include: object = (
                cast("dict[str, object]", entry).get("include-group")
                if isinstance(entry, dict)
                else None
            )
            if not isinstance(include, str):
                raise ImageError(
                    f"the dependency group {name!r} has an entry that is not understood"
                )
            self.add_group(include, (*seen, name))

    def add_file(self, path: str, *, constraint: bool, depth: int) -> None:
        """A requirement file, and the files it includes."""
        if depth > MAX_INCLUDE_DEPTH:
            raise ImageError(
                f"requirement files include each other more than {MAX_INCLUDE_DEPTH} deep"
            )
        file = (self.checkout / path).resolve()
        if not file.is_relative_to(self.checkout) or not file.is_file():
            raise ImageError(f"no requirement file {path} in the repository")
        text = file.read_bytes().decode("utf-8-sig", errors="replace")
        for line in _logical_lines(text):
            line = _COMMENT.sub("", line).strip()
            if not line:
                continue
            if not line.startswith("-"):
                self._add_line(path, _HASH.sub("", line).strip(), constraint=constraint)
                continue
            option, value = _option(line)
            if option in _INCLUDE_OPTIONS:
                if not value:
                    raise ImageError(f"{path}: {option} without a file")
                # pip reads an included file's path from the including file's directory.
                included = (PurePosixPath(path).parent / value).as_posix()
                self.add_file(
                    included, constraint=constraint or _INCLUDE_OPTIONS[option], depth=depth + 1
                )
            elif option in _EDITABLE_OPTIONS:
                self._add_line(path, value or "", constraint=constraint)
            elif (f"{option}={value}" if value else option) not in _HARMLESS_OPTIONS:
                raise ImageError(f"{path}: the option {option} is not followed here")

    def _add_line(self, path: str, text: str, *, constraint: bool) -> None:
        project = _PROJECT.fullmatch(text)
        if project is not None:
            if constraint:
                raise ImageError(f"{path}: a constraint on the project itself")
            extras = [e.strip() for e in (project.group("extras") or "").split(",") if e.strip()]
            self.add_project(True, extras)
        elif text.startswith((".", "/", "~")) or "://" in text:
            raise ImageError(
                f"{path}: installs a path or a URL ({text}): only requirements are read"
            )
        else:
            self.add(text, constraint=constraint)

    def _own_name(self) -> str | None:
        name: object = self._project(required=False).get("name")
        return canonicalize_name(name) if isinstance(name, str) else None

    def _project(self, *, required: bool = True) -> dict[str, Any]:
        project: object = self._load(required=required).get("project", {})
        return cast("dict[str, Any]", project) if isinstance(project, dict) else {}

    def _load(self, *, required: bool = True) -> dict[str, Any]:
        if self._pyproject is None:
            path = self.checkout / "pyproject.toml"
            if not path.is_file():
                if required:
                    raise ImageError("the case installs from pyproject.toml, which is missing")
                return {}
            try:
                text = path.read_bytes().decode("utf-8-sig", errors="replace")
                self._pyproject = tomllib.loads(text)
            except tomllib.TOMLDecodeError as error:
                raise ImageError(f"pyproject.toml is not valid TOML: {error}") from None
        return self._pyproject


def _logical_lines(text: str) -> list[str]:
    """The file's lines, those ending with a backslash joined to the next."""
    lines: list[str] = []
    current = ""
    for raw in text.splitlines():
        stripped = raw.rstrip()
        if stripped.endswith("\\"):
            current += stripped[:-1] + " "
            continue
        lines.append(current + raw)
        current = ""
    if current:
        lines.append(current)
    return lines


def _option(line: str) -> tuple[str, str | None]:
    """An option line's option and its value: ``-r file``, ``--requirement=file``, ``-rfile``."""
    first, _, rest = line.partition(" ")
    if first.startswith("--") and "=" in first:
        name, _, value = first.partition("=")
        return name, value.strip() or None
    if not first.startswith("--") and len(first) > 2:
        return first[:2], first[2:]
    return first, rest.strip() or None


def _list(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in cast("list[object]", value)
    ):
        raise ImageError(f"{where} is not a list of strings")
    return list(cast("list[str]", value))
