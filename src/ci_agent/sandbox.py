"""Disposable Docker containers for the allowlisted commands and the dependency install (ADR-0002).

Each allowlisted command runs in a container of its own, removed when it ends: no network, a
read-only file system, the checkout mounted read-only at ``/work``, the dependencies at ``/venv``, a
user that is not root, no capability, CPU, memory and process limits, and a fixed environment. The
container is killed by name when the command's time is up.

The dependencies are installed before the agent starts, by the only container that has network
access, into a Docker volume that belongs to one repair and is mounted read-only at ``/venv``. It
gets no secret either. A benchmark case's image holds its dependencies in its own ``/venv`` instead,
installed when the image was built (ADR-0004): no volume is mounted then.

``docker`` itself runs as an argument list, never through a shell, and gets the host environment
without anything that looks like a secret. The ``Docker`` protocol lets the tests replace it.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol

from ci_agent.allowlist import AllowedCommand

#: python:3.12-slim, pinned by digest: the same image every time, until it is updated on purpose.
IMAGE = "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
NOBODY = "65534:65534"
WORK = "/work"
VENV = "/venv"

#: The environment of every command container: nothing else from the host gets in.
_COMMAND_ENV = {
    "PATH": f"{VENV}/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/tmp",
    "TMPDIR": "/tmp",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "NO_COLOR": "1",
    "TERM": "dumb",
    # The tools' caches and data files go to /tmp, which dies with the container: /work is
    # read-only. COVERAGE_FILE is where pytest-cov writes its data when a check asks for it.
    "RUFF_CACHE_DIR": "/tmp/ruff-cache",
    "MYPY_CACHE_DIR": "/tmp/mypy-cache",
    "COVERAGE_FILE": "/tmp/.coverage",
    "PYTEST_ADDOPTS": "-p no:cacheprovider",
}

#: The install container's program: a virtual environment in the volume, then pip, wheels only.
#: The requirements come after ``--``, already parsed and normalized (requirements.py).
_INSTALL_SCRIPT = f"""\
import subprocess, sys, venv
venv.EnvBuilder(with_pip=True).create({VENV!r})
requirements = sys.argv[1:]
if not requirements:
    sys.exit(0)
pip = [{VENV + "/bin/python"!r}, "-m", "pip", "install", "--no-input", "--no-cache-dir",
       "--disable-pip-version-check", "--only-binary", ":all:", "--"]
sys.exit(subprocess.call(pip + requirements))
"""

# Host variables never handed to the docker command: whatever looks like a secret.
_SECRET_NAME = re.compile(
    r"TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL|^CI_AGENT_|^ANTHROPIC_|^GH_|^GITHUB_",
    re.IGNORECASE,
)


class SandboxError(Exception):
    """Docker is missing or failed: nothing ran, or the dependencies could not be installed."""


@dataclass(frozen=True)
class Limits:
    cpus: float = 2.0
    memory_mb: int = 2048
    pids: int = 256
    #: The size of /tmp, a tmpfs counted in the container's memory.
    tmp_mb: int = 512
    #: The output kept from a command: its beginning and its end, this many bytes in all.
    max_output_bytes: int = 256_000
    install_timeout_s: float = 600


@dataclass(frozen=True)
class Completed:
    """What a ``docker`` command gave back."""

    #: None when the time limit was reached and the container was killed.
    exit_code: int | None
    #: The output, stdout and stderr together, cut in the middle if it was too long.
    output: bytes
    omitted_bytes: int
    duration_s: float


class Docker(Protocol):
    def run(
        self,
        args: Sequence[str],
        *,
        timeout_s: float,
        max_output_bytes: int = 64_000,
        container: str | None = None,
    ) -> Completed:
        """Run ``docker *args``. At the time limit, kill ``container`` and return no exit code."""
        ...


@dataclass(frozen=True)
class CommandResult:
    """An allowlisted command's run in the sandbox."""

    name: str
    command: str
    exit_code: int | None
    output: str
    omitted_bytes: int
    duration_s: float

    @property
    def timed_out(self) -> bool:
        return self.exit_code is None

    @property
    def passed(self) -> bool:
        return self.exit_code == 0


class Sandbox:
    """Runs allowlisted commands on one checkout, each in a new container.

    ``volume`` holds the dependencies; None when the image has them already, at ``/venv``.
    """

    def __init__(
        self,
        checkout: Path,
        volume: str | None,
        *,
        docker: Docker,
        image: str = IMAGE,
        limits: Limits | None = None,
    ) -> None:
        self.checkout = mount_source(checkout)
        self.volume = volume
        self.image = image
        self.limits = limits or Limits()
        self._docker = docker

    def run(self, command: AllowedCommand) -> CommandResult:
        container = container_name()
        completed = self._docker.run(
            self.command_args(command, container),
            timeout_s=command.timeout_s,
            max_output_bytes=self.limits.max_output_bytes,
            container=container,
        )
        output = completed.output.decode("utf-8", errors="replace")
        if completed.exit_code == 125:
            # Docker's own failure (a missing image, a refused option): the command never ran.
            raise SandboxError(f"docker could not start {command.name!r}: {_tail(output)}")
        return CommandResult(
            name=command.name,
            command=command.display,
            exit_code=completed.exit_code,
            output=output,
            omitted_bytes=completed.omitted_bytes,
            duration_s=completed.duration_s,
        )

    def command_args(self, command: AllowedCommand, container: str) -> list[str]:
        """The ``docker`` arguments that run ``command`` (ADR-0002, "Commands")."""
        environment = {**_COMMAND_ENV, "PYTHONPATH": self._python_path()}
        dependencies = (
            []
            if self.volume is None
            else ["--mount", f"type=volume,source={self.volume},target={VENV},readonly"]
        )
        return [
            "run",
            *_container_options(container, self.limits),
            "--network",
            "none",
            "--mount",
            f"type=bind,source={self.checkout},target={WORK},readonly",
            *dependencies,
            "--workdir",
            WORK,
            *_env_options(environment),
            # The first argument is the program itself, not a shell, whatever the image's
            # entrypoint is; the others follow the image.
            "--entrypoint",
            command.argv[0],
            self.image,
            *command.argv[1:],
        ]

    def _python_path(self) -> str:
        # The project is never installed: its code is found where it lies (ADR-0002).
        return f"{WORK}/src" if (self.checkout / "src").is_dir() else WORK


@contextmanager
def dependency_volume(
    requirements: Sequence[str],
    *,
    docker: Docker,
    image: str = IMAGE,
    limits: Limits | None = None,
) -> Generator[str]:
    """A new volume with the requirements installed, removed on exit (ADR-0002, "Dependencies")."""
    limits = limits or Limits()
    volume = f"ci-agent-deps-{secrets.token_hex(6)}"
    _check(
        docker.run(["volume", "create", "--label", "ci-agent=1", volume], timeout_s=60),
        "create the dependencies volume",
    )
    try:
        _check(docker.run(chown_args(volume, image), timeout_s=120), "prepare the volume")
        container = container_name()
        completed = docker.run(
            install_args(volume, requirements, container, image, limits),
            timeout_s=limits.install_timeout_s,
            max_output_bytes=limits.max_output_bytes,
            container=container,
        )
        if completed.exit_code != 0:
            output = completed.output.decode("utf-8", errors="replace")
            reason = (
                f"took longer than {limits.install_timeout_s:g} s"
                if completed.exit_code is None
                else f"exit code {completed.exit_code}"
            )
            raise SandboxError(
                f"the dependencies could not be installed ({reason}): {_tail(output)}"
            )
        yield volume
    finally:
        docker.run(["volume", "rm", "--force", volume], timeout_s=60)


def chown_args(volume: str, image: str = IMAGE) -> list[str]:
    """Give a new volume to the unprivileged user: root, with no capability but CHOWN."""
    return [
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--user",
        "0:0",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CHOWN",
        "--security-opt",
        "no-new-privileges",
        "--mount",
        f"type=volume,source={volume},target={VENV}",
        "--entrypoint",
        "chown",
        image,
        NOBODY,
        VENV,
    ]


def install_args(
    volume: str,
    requirements: Sequence[str],
    container: str,
    image: str = IMAGE,
    limits: Limits | None = None,
) -> list[str]:
    """The ``docker`` arguments of the install: the only container with network access."""
    environment = {"HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8", "NO_COLOR": "1"}
    return [
        "run",
        *_container_options(container, limits or Limits()),
        "--network",
        "bridge",
        "--mount",
        f"type=volume,source={volume},target={VENV}",
        "--workdir",
        "/tmp",
        *_env_options(environment),
        "--entrypoint",
        "python",
        image,
        "-c",
        _INSTALL_SCRIPT,
        *requirements,
    ]


def check_docker(docker: Docker) -> str:
    """The Docker server's version, or ``SandboxError`` if Docker does not answer."""
    completed = docker.run(["version", "--format", "{{.Server.Version}}"], timeout_s=30)
    version = completed.output.decode("utf-8", errors="replace").strip()
    if completed.exit_code != 0 or not version:
        raise SandboxError(
            "Docker does not answer: start Docker Desktop (or the Docker engine) and try again"
        )
    return version


def ensure_image(docker: Docker, image: str = IMAGE) -> None:
    """Pull the image if it is not here yet: before the agent starts, never during a command."""
    if docker.run(["image", "inspect", "--format", "{{.Id}}", image], timeout_s=30).exit_code == 0:
        return
    _check(docker.run(["pull", "--quiet", image], timeout_s=600), f"pull {image}")


def mount_source(checkout: Path) -> Path:
    """The checkout as a bind mount source: an absolute directory with no character that
    ``--mount`` would read as a separator."""
    path = checkout.resolve()
    if not path.is_dir():
        raise SandboxError(f"the checkout is not a directory: {path}")
    if any(character in str(path) for character in ',"\n\r'):
        raise SandboxError(f"the checkout's path cannot be mounted: {path}")
    return path


def container_name() -> str:
    return f"ci-agent-{secrets.token_hex(8)}"


def docker_environment() -> dict[str, str]:
    """The host environment without anything that looks like a secret, for the docker command.

    Docker passes no host variable to a container unless told to, and the agent only ever passes
    ``NAME=value`` pairs of its own; this keeps secrets away from the docker command as well.
    """
    return {name: value for name, value in os.environ.items() if not _SECRET_NAME.search(name)}


class DockerCli:
    """The real ``docker`` command."""

    def __init__(self, executable: Sequence[str] = ("docker",)) -> None:
        self._executable = tuple(executable)

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_s: float,
        max_output_bytes: int = 64_000,
        container: str | None = None,
    ) -> Completed:
        start = time.monotonic()
        try:
            process = subprocess.Popen(
                [*self._executable, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=docker_environment(),
            )
        except OSError as error:
            raise SandboxError(f"cannot run docker: {error}") from None
        assert process.stdout is not None
        output = _CappedOutput(max_output_bytes)
        reader = threading.Thread(target=output.read_all, args=(process.stdout,), daemon=True)
        reader.start()
        exit_code: int | None
        try:
            exit_code = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            exit_code = None
            if container is not None:
                self._kill(container)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        reader.join(timeout=30)
        return Completed(exit_code, output.value(), output.omitted, time.monotonic() - start)

    def _kill(self, container: str) -> None:
        # If this fails too, the docker command itself is killed next.
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                [*self._executable, "kill", container],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=docker_environment(),
                timeout=30,
                check=False,
            )


class _CappedOutput:
    """Keeps the beginning and the end of an output, whatever its length."""

    def __init__(self, limit: int) -> None:
        self._head_limit = limit // 2
        self._tail_limit = limit - self._head_limit
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def read_all(self, stream: IO[bytes]) -> None:
        while chunk := stream.read(65_536):
            self.add(chunk)

    def add(self, chunk: bytes) -> None:
        self._total += len(chunk)
        room = self._head_limit - len(self._head)
        if room > 0:
            self._head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            self._tail += chunk
            if len(self._tail) > self._tail_limit:
                del self._tail[: len(self._tail) - self._tail_limit]

    @property
    def omitted(self) -> int:
        return self._total - len(self._head) - len(self._tail)

    def value(self) -> bytes:
        if not self.omitted:
            return bytes(self._head + self._tail)
        marker = f"\n[... {self.omitted} bytes omitted ...]\n".encode()
        return bytes(self._head) + marker + bytes(self._tail)


def _container_options(container: str, limits: Limits) -> list[str]:
    """The options every container shares: removed at the end, unprivileged, limited."""
    return [
        "--rm",
        "--pull",
        "never",
        "--name",
        container,
        "--label",
        "ci-agent=1",
        "--read-only",
        "--tmpfs",
        f"/tmp:rw,exec,nosuid,nodev,size={limits.tmp_mb}m",
        "--user",
        NOBODY,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--cpus",
        f"{limits.cpus:g}",
        "--memory",
        f"{limits.memory_mb}m",
        "--memory-swap",
        f"{limits.memory_mb}m",
        "--pids-limit",
        str(limits.pids),
        "--init",
    ]


def _env_options(environment: dict[str, str]) -> list[str]:
    # Always NAME=value: a bare NAME would copy the host's value into the container.
    return [part for name, value in environment.items() for part in ("--env", f"{name}={value}")]


def _check(completed: Completed, what: str) -> None:
    if completed.exit_code != 0:
        output = completed.output.decode("utf-8", errors="replace")
        raise SandboxError(f"docker could not {what}: {_tail(output)}")


def _tail(output: str, lines: int = 20) -> str:
    return "\n".join(output.strip().splitlines()[-lines:]) or "(no output)"
