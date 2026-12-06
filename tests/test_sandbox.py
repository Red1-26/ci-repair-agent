"""Tests for the sandbox, without Docker: a fake docker records the calls, and a small Python
program stands in for the docker command where the process handling is tested."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ci_agent.allowlist import DEFAULT_ALLOWLIST, AllowedCommand
from ci_agent.sandbox import (
    IMAGE,
    VENV,
    WORK,
    Completed,
    DockerCli,
    Limits,
    Sandbox,
    SandboxError,
    check_docker,
    dependency_volume,
    docker_environment,
    ensure_image,
    mount_source,
)
from fake_docker import Call, FakeDocker, done

ADR_0002_OPTIONS = [
    "--rm",
    "--read-only",
    "--init",
    ("--user", "65534:65534"),
    ("--cap-drop", "ALL"),
    ("--security-opt", "no-new-privileges"),
    ("--pull", "never"),
]


def has_options(call: Call, options: list[str | tuple[str, str]]) -> bool:
    for option in options:
        if isinstance(option, tuple):
            if call.option(option[0]) != option[1]:
                return False
        elif option not in call.args:
            return False
    return True


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    return tmp_path


def test_a_command_runs_in_a_container_of_its_own(checkout: Path) -> None:
    docker = FakeDocker(answer=lambda call: done(1, "F401 unused import\n", 1.5))
    sandbox = Sandbox(checkout, "ci-agent-deps-x", docker=docker)
    result = sandbox.run(DEFAULT_ALLOWLIST["lint"])
    assert (result.name, result.command, result.exit_code) == ("lint", "ruff check .", 1)
    assert result.output == "F401 unused import\n"
    assert (result.passed, result.timed_out, result.duration_s) == (False, False, 1.5)
    [call] = docker.calls
    assert call.args[0] == "run"
    assert call.timeout_s == 60
    assert call.container is not None
    assert call.option("--name") == call.container


def test_the_container_options_are_those_of_adr_0002(checkout: Path) -> None:
    docker = FakeDocker()
    limits = Limits(cpus=1.5, memory_mb=1024, pids=128, tmp_mb=256)
    Sandbox(checkout, "ci-agent-deps-x", docker=docker, limits=limits).run(
        DEFAULT_ALLOWLIST["test"]
    )
    [call] = docker.calls
    assert has_options(call, ADR_0002_OPTIONS)
    assert call.option("--network") == "none"
    assert call.option("--tmpfs") == "/tmp:rw,exec,nosuid,nodev,size=256m"
    assert (call.option("--cpus"), call.option("--pids-limit")) == ("1.5", "128")
    # No swap: the memory limit and the memory-and-swap limit are the same.
    assert call.option("--memory") == call.option("--memory-swap") == "1024m"
    assert call.options("--mount") == [
        f"type=bind,source={checkout.resolve()},target={WORK},readonly",
        f"type=volume,source=ci-agent-deps-x,target={VENV},readonly",
    ]
    assert call.option("--workdir") == WORK


def test_an_image_that_holds_the_dependencies_gets_no_volume(checkout: Path) -> None:
    docker = FakeDocker()
    sandbox = Sandbox(checkout, None, docker=docker, image="ci-agent-case:0123abcd")
    sandbox.run(DEFAULT_ALLOWLIST["test"])
    [call] = docker.calls
    assert has_options(call, ADR_0002_OPTIONS)
    assert call.option("--network") == "none"
    assert call.options("--mount") == [
        f"type=bind,source={checkout.resolve()},target={WORK},readonly"
    ]
    assert "ci-agent-case:0123abcd" in call.args
    environment = dict(entry.split("=", 1) for entry in call.options("--env"))
    assert environment["PATH"].startswith(f"{VENV}/bin:")


def test_the_command_is_its_argument_list_without_a_shell(checkout: Path) -> None:
    docker = FakeDocker()
    Sandbox(checkout, "v", docker=docker).run(DEFAULT_ALLOWLIST["format"])
    [call] = docker.calls
    assert call.entrypoint == "ruff"
    image_at = call.args.index(IMAGE)
    assert call.args[image_at + 1 :] == ("format", "--check", ".")
    assert not any(shell in call.args for shell in ("sh", "bash", "-c", "/bin/sh"))


def test_the_environment_is_fixed_and_never_taken_from_the_host(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI_AGENT_GITHUB_TOKEN", "github_pat_host_secret")
    docker = FakeDocker()
    Sandbox(checkout, "v", docker=docker).run(DEFAULT_ALLOWLIST["typecheck"])
    [call] = docker.calls
    environment = dict(entry.split("=", 1) for entry in call.options("--env"))
    assert set(environment) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
        "NO_COLOR",
        "TERM",
        "RUFF_CACHE_DIR",
        "MYPY_CACHE_DIR",
        "COVERAGE_FILE",
        "PYTEST_ADDOPTS",
        "PYTHONPATH",
    }
    assert environment["PATH"].startswith(f"{VENV}/bin:")
    assert environment["PYTHONPATH"] == f"{WORK}/src"
    # Caches stay out of the read-only checkout.
    assert environment["HOME"] == "/tmp"
    assert environment["RUFF_CACHE_DIR"].startswith("/tmp/")
    assert environment["MYPY_CACHE_DIR"].startswith("/tmp/")
    assert environment["COVERAGE_FILE"].startswith("/tmp/")
    assert "github_pat_host_secret" not in " ".join(call.args)


def test_a_flat_project_is_found_at_the_checkout_root(tmp_path: Path) -> None:
    docker = FakeDocker()
    Sandbox(tmp_path, "v", docker=docker).run(DEFAULT_ALLOWLIST["test"])
    assert f"PYTHONPATH={WORK}" in docker.calls[0].options("--env")


def test_a_command_past_its_time_limit_has_no_exit_code(checkout: Path) -> None:
    docker = FakeDocker(answer=lambda call: done(None, "started\n", 300.2))
    result = Sandbox(checkout, "v", docker=docker).run(DEFAULT_ALLOWLIST["test"])
    assert result.timed_out
    assert not result.passed


def test_a_docker_failure_is_not_a_command_result(checkout: Path) -> None:
    docker = FakeDocker(answer=lambda call: done(125, "Unable to find image locally"))
    with pytest.raises(SandboxError, match=r"docker could not start 'lint'.*Unable to find image"):
        Sandbox(checkout, "v", docker=docker).run(DEFAULT_ALLOWLIST["lint"])


def test_the_checkout_must_be_a_directory(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="not a directory"):
        mount_source(tmp_path / "missing")


def test_a_checkout_path_that_would_break_the_mount_option_is_refused(tmp_path: Path) -> None:
    odd = tmp_path / "a,readonly=false"
    odd.mkdir()
    with pytest.raises(SandboxError, match="cannot be mounted"):
        mount_source(odd)


def test_the_dependencies_are_installed_then_the_volume_is_removed() -> None:
    docker = FakeDocker()
    requirements = ("mypy==2.4.1", "pytest==9.2.0")
    with dependency_volume(requirements, docker=docker) as volume:
        assert volume.startswith("ci-agent-deps-")
        create, chown, install = docker.calls
    assert create.args == ("volume", "create", "--label", "ci-agent=1", volume)
    # The volume goes to the unprivileged user, by root with no capability but CHOWN.
    assert chown.entrypoint == "chown"
    assert chown.args[-2:] == ("65534:65534", VENV)
    assert chown.option("--network") == "none"
    assert (chown.option("--cap-drop"), chown.options("--cap-add")) == ("ALL", ["CHOWN"])
    # The install is the only container with network access, and it mounts no checkout.
    assert has_options(install, ADR_0002_OPTIONS)
    assert install.option("--network") == "bridge"
    assert install.options("--mount") == [f"type=volume,source={volume},target={VENV}"]
    assert install.entrypoint == "python"
    assert install.args[-2:] == requirements
    assert install.container == install.option("--name")
    assert install.timeout_s == Limits().install_timeout_s
    assert docker.calls[-1].args == ("volume", "rm", "--force", volume)


def test_the_install_script_passes_the_requirements_to_pip_after_a_double_dash() -> None:
    docker = FakeDocker()
    with dependency_volume(("pytest",), docker=docker):
        install = docker.calls[2]
    script = install.args[install.args.index("-c") + 1]
    assert "--only-binary" in script
    assert '":all:", "--"]' in script
    assert "sys.argv[1:]" in script


def test_a_failed_install_stops_and_still_removes_the_volume() -> None:
    def answer(call: Call) -> Completed:
        if call.entrypoint == "python":
            return done(1, "ERROR: Could not find a version that satisfies humanize==99")
        return done()

    docker = FakeDocker(answer=answer)
    with (
        pytest.raises(SandboxError, match=r"exit code 1.*humanize==99"),
        dependency_volume(("humanize==99",), docker=docker),
    ):
        pytest.fail("the volume must not be given")
    assert docker.calls[-1].args[:3] == ("volume", "rm", "--force")


def test_an_install_past_its_time_limit_stops() -> None:
    docker = FakeDocker(answer=lambda call: done(None) if call.entrypoint == "python" else done())
    with (
        pytest.raises(SandboxError, match="took longer than 600 s"),
        dependency_volume(("pytest",), docker=docker),
    ):
        pytest.fail("the volume must not be given")


def test_a_volume_that_cannot_be_created_stops_everything() -> None:
    docker = FakeDocker(answer=lambda call: done(1, "no space left on device"))
    with (
        pytest.raises(SandboxError, match=r"create the dependencies volume.*no space"),
        dependency_volume((), docker=docker),
    ):
        pytest.fail("the volume must not be given")
    assert len(docker.calls) == 1


def test_check_docker_gives_the_server_version() -> None:
    assert check_docker(FakeDocker()) == "29.10.1"


def test_check_docker_says_to_start_docker_when_it_does_not_answer() -> None:
    docker = FakeDocker(answer=lambda call: done(1, "Cannot connect to the Docker daemon"))
    with pytest.raises(SandboxError, match="start Docker Desktop"):
        check_docker(docker)


def test_ensure_image_pulls_only_a_missing_image() -> None:
    present = FakeDocker()
    ensure_image(present)
    assert [call.args[0] for call in present.calls] == ["image"]
    missing = FakeDocker(answer=lambda call: done(1) if call.args[0] == "image" else done())
    ensure_image(missing)
    assert missing.calls[-1].args == ("pull", "--quiet", IMAGE)


def test_the_image_is_pinned_by_digest() -> None:
    assert "@sha256:" in IMAGE


def test_the_makefile_pulls_the_same_image() -> None:
    makefile = (Path(__file__).parents[1] / "Makefile").read_text("utf-8")
    assert f"SANDBOX_IMAGE := {IMAGE}" in makefile


def test_secrets_are_kept_from_the_docker_command(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CI_AGENT_ANTHROPIC_API_KEY",
        "ANTHROPIC_API_KEY",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "ACTIONS_RUNTIME_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "DB_PASSWORD",
    ):
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/docker_engine")
    environment = docker_environment()
    assert "secret" not in environment.values()
    assert environment["DOCKER_HOST"] == "npipe:////./pipe/docker_engine"
    assert "PATH" in {name.upper() for name in environment}


# The docker command, played by a Python program: "spew N", "sleep S NAME", "exit N", "env",
# and "kill NAME", which writes the file NAME so that the test can see it was called.
FAKE_CLI = r"""
import os, pathlib, sys, time
command, *args = sys.argv[1:]
if command == "spew":
    sys.stdout.buffer.write(b"<" + b"a" * int(args[0]) + b">")
elif command == "sleep":
    # Like an attached "docker run": it ends when its container is killed (the file appears).
    print("started", flush=True)
    end = time.monotonic() + float(args[0])
    while time.monotonic() < end and not pathlib.Path(args[1]).exists():
        time.sleep(0.05)
elif command == "exit":
    print("bye")
    sys.exit(int(args[0]))
elif command == "env":
    print("\n".join(sorted(os.environ)))
elif command == "kill":
    pathlib.Path(args[0]).write_text("killed")
"""


@pytest.fixture
def cli() -> DockerCli:
    return DockerCli(executable=(sys.executable, "-c", FAKE_CLI))


def test_the_cli_gives_the_exit_code_and_the_output(cli: DockerCli) -> None:
    completed = cli.run(["exit", "3"], timeout_s=30)
    assert completed.exit_code == 3
    assert completed.output.strip() == b"bye"
    assert completed.omitted_bytes == 0


def test_the_cli_keeps_the_beginning_and_the_end_of_a_long_output(cli: DockerCli) -> None:
    completed = cli.run(["spew", "1000000"], timeout_s=30, max_output_bytes=1000)
    head, tail = completed.output.split(b"\n[... 999002 bytes omitted ...]\n")
    assert head == b"<" + b"a" * 499
    assert tail == b"a" * 499 + b">"
    assert completed.omitted_bytes == 999_002


def test_the_cli_kills_the_container_at_the_time_limit(cli: DockerCli, tmp_path: Path) -> None:
    killed = tmp_path / "killed"
    completed = cli.run(["sleep", "60", str(killed)], timeout_s=1, container=str(killed))
    assert completed.exit_code is None
    assert completed.duration_s < 20
    assert killed.read_text() == "killed"
    assert completed.output.startswith(b"started")


def test_the_cli_gets_no_secret(cli: DockerCli, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_AGENT_GITHUB_TOKEN", "github_pat_host_secret")
    names = cli.run(["env"], timeout_s=30).output.decode().split()
    assert "CI_AGENT_GITHUB_TOKEN" not in names


def test_a_missing_docker_command_is_a_sandbox_error() -> None:
    cli = DockerCli(executable=("ci-agent-no-such-docker-command",))
    with pytest.raises(SandboxError, match="cannot run docker"):
        cli.run(["version"], timeout_s=5)


def test_a_command_with_its_own_time_limit(checkout: Path) -> None:
    docker = FakeDocker()
    command = AllowedCommand("quick", ("python", "-V"), 5, "the Python version")
    Sandbox(checkout, "v", docker=docker).run(command)
    assert docker.calls[0].timeout_s == 5
