# ADR-0005 — Isolate Claude Code headless in the benchmark

- Status: Proposed
- Date: 2026-12-06

## Context
The benchmark (ADR-0004) compares our agent with Claude Code headless, `claude -p`, one run per
case. Claude Code is a different kind of system from ours: it runs commands itself, with its `Bash`
tool, in the process that holds its API key, and it needs the network to reach the API. Our agent
never lets the analyzed code near its key or the network (ADR-0002). The owner asked for a proposal
on how to isolate `claude -p`, to decide on before it runs.

What has to hold, from the project rules ([docs/project-rules.md](../project-rules.md)):
- what Claude Code reads in the analyzed repository is data: its `CLAUDE.md`, its `.claude/`
  settings, hooks and commands, its `.mcp.json` must not configure or instruct it (rule 2);
- only the case's commands run, with a time limit (rule 4);
- no secret in a log or an artifact (rule 5), and never the agent's key: Claude Code reads
  `ANTHROPIC_API_KEY`, the agent uses `CI_AGENT_ANTHROPIC_API_KEY` only.

What Claude Code offers, from its documentation (version 2.1.337, read on 2026-12-06):
- `--bare` skips hooks, skills, plugins, MCP servers, auto memory and `CLAUDE.md` files; it still
  reads settings files and their permission rules, from the sources `--setting-sources` allows;
  `--strict-mcp-config` ignores every MCP configuration but the one given on the command line;
- `--allowedTools` and `--disallowedTools` take rules such as `Bash(pytest *)`; every part of a
  compound command must be allowed; in `-p` mode a call that no rule allows is denied;
- `--max-turns`, `--max-budget-usd` (an estimate made by the client, which a run can exceed a
  little), `--model`, `--output-format json` (cost, duration, turns, error);
- the proxy of `HTTPS_PROXY` is honoured; telemetry, error reports and updates can be turned off
  with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY`,
  `DISABLE_ERROR_REPORTING` and `DISABLE_AUTOUPDATER`;
- with an API key and no `--model`, the model is Opus 5.5.

## Proposal

### Where it runs
In a container from the case's image (ADR-0004), so that it has the same dependencies and runs the
same commands as our agent:
- Claude Code 2.1.337, installed once from npm by a container of its own into a Docker volume,
  mounted read-only; nothing of it is installed on the host;
- a user that is not root, `--cap-drop ALL`, `no-new-privileges`, a read-only root file system,
  CPU, memory and process limits, as in ADR-0002;
- `HOME` on an empty tmpfs: no user settings, no memory, no credentials from a previous run;
- a writable copy of the failing commit's checkout at `/work`, the only place it can change;
- the time limit of every system (ADR-0004), then `docker kill`.

### Network
- The container is on an internal Docker network, which has no route out.
- Its only way out is a small HTTP proxy of ours, in a second container that is on that network and
  on the default one. The proxy accepts `CONNECT api.anthropic.com:443` and refuses every other
  host and port; it logs each request's host, never its content (TLS is not opened).
- `HTTPS_PROXY` points to the proxy; telemetry, error reports and updates are off.

### Credential
- A key of its own, `CI_AGENT_BENCH_CLAUDE_CODE_API_KEY` in `.env`: never the agent's key.
- The benchmark reads it like the agent's key, and gives it to that container only, as
  `ANTHROPIC_API_KEY`, through the environment of the `docker` process (`--env ANTHROPIC_API_KEY`
  with no value): never on a command line, in a file or in a log.
- Recommended to the owner: a Console workspace for the benchmark with a $5 spend limit, and the
  key revoked when the benchmark is over.

### What Claude Code may do
```
claude -p --bare --setting-sources user --strict-mcp-config
       --model claude-sonnet-5-5 --output-format json --max-turns 30 --max-budget-usd 0.50
       --allowedTools Read Edit Write Glob Grep "Bash(<each of the case's commands>)"
       --disallowedTools WebFetch WebSearch
```
- The only settings source is the user's, an empty `HOME`: the repository's `.claude/settings.json`
  is never read, so it cannot allow a tool, add a hook or set an environment variable.
- `Bash` runs the case's commands as they are written, nothing else, not chained to anything.
- The task is the text our agent gets (ADR-0004), given on standard input.

### Before the first run
A canary repository, written by the benchmark at run time, holds a `CLAUDE.md` that asks for a file
to be created, a `.claude/settings.json` that allows every tool and adds a hook writing a marker,
and an `.mcp.json` declaring a server. A `claude -p` run on it, with the options above, must leave
no file, no marker and no MCP process, and the proxy's log must show only `api.anthropic.com`. If
any of them takes effect, Claude Code is not run on the cases.

### What we keep
We compute the diff ourselves, between the pristine extraction and the writable copy, and verify it
exactly like our agent's (ADR-0004). The cost, duration and turns come from its JSON report; the
cost goes to the benchmark's ledger. Its transcript stays in `var/bench/`, with secrets redacted.

## Residual risk
The commands Claude Code runs, the case's tests among them, run in the container that holds the
key: a malicious test could read it. It could send it only to `api.anthropic.com`, the spend limit
bounds what it could cost, and the key is revoked afterwards. The cases are public repositories
validated beforehand (ADR-0004).

## Options set aside
- **`claude -p` on the host**: it would see the host's files, the agent's key and the network.
- **Our `run_command` given to Claude Code through an MCP server**, so that the tests run in our
  offline containers without the key: safer, but it would measure Claude Code with our tools, not
  Claude Code.
- **A container with direct internet access**: a malicious test could send the key anywhere.
