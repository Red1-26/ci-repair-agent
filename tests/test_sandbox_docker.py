"""Tests that start real containers: opt-in, with ``make test-docker`` (ADR-0002).

They need Docker and the sandbox image pulled beforehand (``make test-docker`` pulls it), and they
never need the network: the install they run has no requirement, so it only creates the virtual
environment.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from ci_agent.allowlist import AllowedCommand
from ci_agent.sandbox import (
    IMAGE,
    Docker,
    DockerCli,
    Limits,
    Sandbox,
    SandboxError,
    check_docker,
    dependency_volume,
)

pytestmark = pytest.mark.docker

# What a command sees from inside its container.
PROBE = r"""
import errno, json, os, socket, sys

def write(path):
    try:
        with open(path, "w") as file:
            file.write("x")
        return "written"
    except OSError as error:
        return errno.errorcode[error.errno]

try:
    socket.create_connection(("1.1.1.1", 53), timeout=3).close()
    network = "reached"
except OSError as error:
    network = type(error).__name__

print(json.dumps({
    "uid": os.getuid(),
    "gid": os.getgid(),
    "cwd": os.getcwd(),
    "prefix": sys.prefix,
    "environment": sorted(os.environ),
    "network": network,
    "work": write("/work/written"),
    "venv": write("/venv/written"),
    "root": write("/written"),
    "tmp": write("/tmp/written"),
    "source": open("/work/src/pkg.py").read(),
}))
"""


@pytest.fixture(scope="module")
def docker() -> Docker:
    docker = DockerCli()
    try:
        check_docker(docker)
    except SandboxError as error:
        pytest.fail(str(error))
    inspect = docker.run(["image", "inspect", "--format", "{{.Id}}", IMAGE], timeout_s=30)
    if inspect.exit_code != 0:
        pytest.fail(f"the sandbox image is missing: run make test-docker, which pulls {IMAGE}")
    return docker


@pytest.fixture(scope="module")
def volume(docker: Docker) -> Generator[str]:
    with dependency_volume((), docker=docker) as volume:
        yield volume


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "pkg.py").write_text("VALUE = 1\n")
    # A container's user is not the owner of the files: let it read them (Linux; on Windows,
    # Docker Desktop shows bind-mounted files as readable by everyone anyway).
    for path in (tmp_path, tmp_path / "src"):
        path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    (tmp_path / "src" / "pkg.py").chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    return tmp_path


def python(code: str, timeout_s: float = 120) -> AllowedCommand:
    return AllowedCommand("probe", ("python", "-c", code), timeout_s, "a test program")


def leftover_containers(docker: Docker) -> str:
    listed = docker.run(["ps", "--all", "--quiet", "--filter", "label=ci-agent=1"], timeout_s=30)
    return listed.output.decode().strip()


def test_a_command_is_isolated(
    docker: Docker, volume: str, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI_AGENT_GITHUB_TOKEN", "github_pat_host_secret")
    result = Sandbox(checkout, volume, docker=docker).run(python(PROBE))
    assert result.exit_code == 0, result.output
    seen: dict[str, Any] = json.loads(result.output)
    assert (seen["uid"], seen["gid"]) == (65534, 65534)
    assert seen["cwd"] == "/work"
    assert seen["prefix"] == "/venv"
    assert seen["network"] != "reached"
    assert (seen["work"], seen["venv"], seen["root"]) == ("EROFS", "EROFS", "EROFS")
    assert seen["tmp"] == "written"
    assert seen["source"] == "VALUE = 1\n"
    assert "CI_AGENT_GITHUB_TOKEN" not in seen["environment"]
    assert set(seen["environment"]) <= {
        # Ours, then the image's own (python:3.12-slim) and the runtime's.
        *("PATH", "HOME", "TMPDIR", "LANG", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED"),
        *("NO_COLOR", "TERM", "RUFF_CACHE_DIR", "MYPY_CACHE_DIR", "COVERAGE_FILE"),
        *("PYTEST_ADDOPTS", "PYTHONPATH"),
        *("GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256", "HOSTNAME"),
    }
    assert not (checkout / "written").exists()
    assert leftover_containers(docker) == ""


def test_the_project_is_importable_without_being_installed(
    docker: Docker, volume: str, checkout: Path
) -> None:
    result = Sandbox(checkout, volume, docker=docker).run(python("import pkg; print(pkg.VALUE)"))
    assert (result.exit_code, result.output.strip()) == (0, "1")


def test_a_command_past_its_time_limit_is_killed(
    docker: Docker, volume: str, checkout: Path
) -> None:
    sleeper = python("import time; print('started', flush=True); time.sleep(120)", timeout_s=3)
    result = Sandbox(checkout, volume, docker=docker).run(sleeper)
    assert result.timed_out
    assert result.duration_s < 60
    assert result.output.startswith("started")
    assert leftover_containers(docker) == ""


def test_a_command_past_its_memory_limit_is_killed(
    docker: Docker, volume: str, checkout: Path
) -> None:
    limits = Limits(memory_mb=128, tmp_mb=16)
    hog = python("blocks = [bytearray(16 * 2**20) for _ in range(64)]; print('survived')")
    result = Sandbox(checkout, volume, docker=docker, limits=limits).run(hog)
    assert result.exit_code == 137  # SIGKILL from the kernel's out-of-memory killer
    assert "survived" not in result.output


def test_a_command_cannot_fork_without_end(docker: Docker, volume: str, checkout: Path) -> None:
    limits = Limits(pids=32)
    code = (
        "import subprocess, sys\n"
        "children = []\n"
        "try:\n"
        "    for _ in range(64):\n"
        "        children.append(subprocess.Popen(['sleep', '30']))\n"
        "except OSError as error:\n"
        "    print('refused after', len(children))\n"
        "for child in children:\n"
        "    child.kill()\n"
    )
    result = Sandbox(checkout, volume, docker=docker, limits=limits).run(python(code))
    assert "refused after" in result.output, result.output


def test_the_install_creates_a_virtual_environment_for_the_commands(
    docker: Docker, volume: str, checkout: Path
) -> None:
    result = Sandbox(checkout, volume, docker=docker).run(
        python("import sys, sysconfig; print(sys.prefix, sysconfig.get_path('purelib'))")
    )
    prefix, purelib = result.output.split()
    assert prefix == "/venv"
    assert purelib.startswith("/venv/lib/python3.12/")


@pytest.fixture(scope="module")
def prebuilt(docker: Docker, tmp_path_factory: pytest.TempPathFactory) -> Generator[str]:
    """An image that holds its dependencies at /venv, as a benchmark case's does: here, an empty
    virtual environment, built without network."""
    tag = f"ci-agent-test-prebuilt:{secrets.token_hex(4)}"
    context = tmp_path_factory.mktemp("prebuilt")
    (context / "Dockerfile").write_text(f"FROM {IMAGE}\nRUN python -m venv --without-pip /venv\n")
    built = docker.run(["build", "--network", "none", "--tag", tag, str(context)], timeout_s=300)
    assert built.exit_code == 0, built.output.decode(errors="replace")
    yield tag
    docker.run(["image", "rm", "--force", tag], timeout_s=60)


def test_an_image_that_holds_the_dependencies_needs_no_volume(
    docker: Docker, prebuilt: str, checkout: Path
) -> None:
    result = Sandbox(checkout, None, docker=docker, image=prebuilt).run(python(PROBE))
    assert result.exit_code == 0, result.output
    seen: dict[str, Any] = json.loads(result.output)
    assert seen["prefix"] == "/venv"
    assert seen["network"] != "reached"
    # The image's /venv is part of its read-only file system: no command can change it.
    assert (seen["work"], seen["venv"], seen["root"]) == ("EROFS", "EROFS", "EROFS")
    assert leftover_containers(docker) == ""


def test_the_volume_is_removed_after_the_repair(docker: Docker) -> None:
    with dependency_volume((), docker=docker) as volume:
        listed = docker.run(["volume", "ls", "--quiet", "--filter", f"name={volume}"], timeout_s=30)
        assert volume in listed.output.decode()
    listed = docker.run(["volume", "ls", "--quiet", "--filter", f"name={volume}"], timeout_s=30)
    assert volume not in listed.output.decode()


@pytest.mark.skipif(os.name != "nt", reason="Windows paths")
def test_a_windows_checkout_is_mounted(docker: Docker, volume: str, checkout: Path) -> None:
    assert ":" in str(checkout.resolve())
    result = Sandbox(checkout, volume, docker=docker).run(
        python("print(open('src/pkg.py').read())")
    )
    assert result.output.strip() == "VALUE = 1"
