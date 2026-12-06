# ADR-0002 — Run allowlisted commands in disposable Docker containers

- Status: Accepted
- Date: 2026-12-04

## Context
ADR-0001 leaves one question open: an allowlisted command such as `pytest` runs the analyzed
repository's code. The temporary directory limits where that code runs, not what it does, and the
code is untrusted input (project rules). It must not reach the agent's keys, the network or the machine
that runs the agent.

## Decision
Decided by the owner on 2026-12-04:
- Allowlisted commands run in a disposable Docker container, without any secret, without network,
  with CPU, memory and time limits.
- Only the installation of the analyzed repository's dependencies has network access, before the
  agent starts.
- The loop, which holds the key, runs outside the container and sends it nothing but allowlisted
  commands.
- On GitHub Actions the same principle applies, and the agent never runs on code that comes from a
  fork.

### Commands
Each command gets its own `docker run --rm`: the container is gone when the command ends, and the
next command starts from a clean one.

| `docker run` option | Why |
| --- | --- |
| `--network none` | no network |
| `--read-only`, `--tmpfs /tmp` | nothing is writable outside `/tmp`, which dies with the container |
| the checkout bind-mounted read-only at `/work` | a command cannot change the files the patch is made of: only `apply_patch`, in the loop, writes the checkout |
| the dependencies volume mounted read-only at `/venv` | a command cannot change what the next one runs with |
| `--user 65534:65534`, `--cap-drop ALL`, `--security-opt no-new-privileges` | not root, no capability, no way to gain one |
| `--cpus`, `--memory` equal to `--memory-swap`, `--pids-limit` | CPU, memory (no swap) and process limits |
| `--init` | stray processes are reaped and the command gets the stop signal |
| a fixed list of `--env` | Docker passes no host variable unless asked: the container gets `PATH`, `HOME=/tmp` and the variables that keep the tools' caches out of `/work`, nothing else |
| `--name` | the loop kills the container by name when the command's time is up |

The loop runs `docker` with an argument list, and the command inside the container is the argument
list of its allowlist entry: no shell, on the host or in the container. Each allowlisted command has
its own time limit; the output the loop keeps is capped.

### Dependencies
Before the loop starts, one container with network access installs the analyzed repository's
dependencies into a Docker volume that belongs to this repair alone:
- it gets no secret and no host variable, and has the same kind of limits, with its own time limit;
- it installs only the requirements that `pyproject.toml` declares statically, each one parsed as a
  PEP 508 requirement: no direct URL, nothing pip would read as an option;
- it installs wheels only (`--only-binary :all:`): no `setup.py` and no build backend runs. The
  analyzed project is never built or installed; it is put on `PYTHONPATH`.

The command containers then mount that volume read-only. The install command is on the allowlist
too, with a fixed argument list, but Claude cannot call it.

Verification (ADR-0001: the failing command must pass in a fresh checkout) starts over with a fresh
checkout, a fresh volume installed the same way from the patched `pyproject.toml`, and fresh
containers. That install is the only other step with network access, and it starts after the loop
has ended.

### The loop
The loop runs on the host and holds the Anthropic key and the read-only GitHub token; neither is
ever passed to Docker. It reads files and applies patches itself, in Python, and starts containers
with fixed argument lists: the analyzed repository's code never runs on the host. Claude names an
allowlisted command; a name that is not on the allowlist runs nothing.

### GitHub Actions
When the agent runs in CI, the same split holds. The analysis job has read-only permissions; its
commands run in containers with the same options; the key is given to the loop's step only. The job
starts only for runs of the repository itself (a `workflow_run` whose head repository is the
repository): never on a fork's code, and never through `pull_request_target` with a fork's head
checked out.

## Consequences
- Docker is a prerequisite: Docker Desktop with WSL 2 on the owner's Windows PC, the Docker engine
  of GitHub's Ubuntu runners in CI. A repair checks that Docker answers before it starts.
- Containers share their host's kernel (on Windows, the WSL 2 virtual machine's): a kernel exploit is
  outside this protection. A stronger runtime, such as gVisor, can come later under the same rules.
- The install container has network access: a malicious dependency could reach the internet or the
  local network, although it finds no secret there. Phase 1 repairs only the owner's repositories.
- Phase 1 handles Python projects whose dependencies are declared statically in `pyproject.toml` and
  published as wheels. Other repositories stop before Claude is called.
- A fix that changes the dependencies cannot be tried inside the loop, which has no network: only
  the verification, which installs them again, validates it.
- A container per command costs about a second of start-up each time, for a clean state every time.
- The tests of ci-repair-agent stay off the network: `make test` replaces Docker with a fake. Tests
  that start real containers are opt-in and use an image pulled beforehand.
