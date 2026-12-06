# ADR-0001 — Run the agent in a loop of our own on the Messages API

- Status: Accepted
- Date: 2026-12-04 (proposed and accepted)

## Context
The agent reads a failed CI run, looks for the cause in a checkout of the repository, edits it, then
runs the failing command again to check the fix before proposing it. Claude has to call tools in a
loop, and every tool call has to respect the non-negotiable rules of the project
([docs/project-rules.md](../project-rules.md)): what the agent
reads is data, never instructions; the analysis has no write access; only allowlisted commands run,
each with a time limit, in a temporary directory; no secret reaches a log or an artifact.
The agent must also be tested without the network, and its runs measured for the benchmark.

## Options
1. **A loop of our own on the Messages API**, through the Anthropic Python SDK, with five tools:
   - `list_files`: list a directory of the checkout;
   - `read_file`: read a file, or some of its lines;
   - `search`: find a regular expression in the checkout's files;
   - `run_command`: run one command of the allowlist, named by Claude, with its time limit;
   - `apply_patch`: apply a unified diff to the checkout.
2. **The Claude Agent SDK** (`claude-agent-sdk`): Claude Code's agent loop as a library. It runs the
   Claude Code binary it bundles, with built-in tools (`Read`, `Edit`, `Bash`, `Glob`, `Grep`, …)
   that can be restricted, custom tools served by an in-process MCP server, permission rules and
   hooks, automatic compaction, `max_turns` and `max_budget_usd`.
3. **Claude Code headless**: `claude -p` in the CI job, or the `anthropics/claude-code-action@v1`
   GitHub Action. No code of ours: a prompt and flags (`--allowedTools`, `--permission-mode`,
   `--max-turns`, `--output-format json`).

## Comparison
| | 1. Loop of our own | 2. Agent SDK | 3. Claude Code headless |
| --- | --- | --- | --- |
| Only allowlisted commands | `run_command` can only name a command of the allowlist | the built-in `Bash` runs any command line: the allowlist becomes permission rules on its text or a `PreToolUse` hook, unless `Bash` is removed and our five tools come in as custom tools | permission rules on the text of `Bash` commands |
| The analyzed repository's instructions | nothing is loaded: the loop sends what it chooses, marked as data | with `setting_sources` omitted, it loads the user, project and local settings, `CLAUDE.md` included: it must be set to `[]` | without `--bare`, it loads the checkout's `CLAUDE.md` (its `AGENTS.md` when it has none), runs the hooks of its `.claude/settings.json` and starts the servers of its `.mcp.json`, with no trust prompt |
| The agent's key | passed to the client from `CI_AGENT_ANTHROPIC_API_KEY` | `ANTHROPIC_API_KEY`, set for the Claude Code process through the `env` option | `ANTHROPIC_API_KEY`, or an `apiKeyHelper` |
| Tests without the network | recorded responses replay through a mock HTTP transport, under the real SDK | a local fake API behind `ANTHROPIC_BASE_URL`, with the binary in between | the same as 2 |
| Measuring a run | the `usage` of each response, logged with each tool call | `usage`, and `total_cost_usd`, an estimate made by the client | what `--output-format json` reports |
| What we maintain | the loop: dispatch, errors, limits, long outputs | options, hooks and custom tools, under the defaults of each new binary | a prompt and flags |

## Decision
Option 1.

Restricted to our five tools, what the Agent SDK still brings is the loop and its compaction. In
exchange it puts a binary between us and the API, with defaults we have to switch off: the default
of `setting_sources` changed in v0.1.0 and was changed back. Its key goes in `ANTHROPIC_API_KEY`,
and its tests go through a fake server. Claude Code headless loads by default what rule 2 forbids,
and a hook of the analyzed repository runs a command of that repository's choosing, outside the
allowlist. `--bare` turns that off, which leaves it with the drawbacks of option 2 and less control
over each step.

The loop:
- sends Claude only our prompt, the five tools and what they return, quoted as data;
- validates every tool input: paths stay inside the temporary checkout, and `run_command` takes only
  the name of an allowlisted command, which it runs as an argument list, never through a shell;
- caps each tool output before it goes back to Claude;
- stops on `end_turn`, or at a step, token or time limit, and handles the other stop reasons
  (`max_tokens`, `pause_turn`, `refusal`, `model_context_window_exceeded`).

## Consequences
- We write the loop and test it offline, with recorded responses.
- Trimming long logs and outputs is our job: there is no Agent SDK compaction. If the loop grows
  into a copy of the Agent SDK (compaction, subagents), the Agent SDK restricted to our five tools
  is the option to reopen. The SDK's tool runner (beta) automates the same loop and could replace
  ours if nothing of our own is left in it.
- An allowlisted command such as `pytest` still runs the analyzed repository's code: the temporary
  directory limits where it runs, not what it does. Where the analysis runs (a disposable CI runner,
  a container), and with which network access and secrets, needs an ADR of its own: ADR-0002.
- Rule 3: the loop runs with a read-only token. Opening the pull request is a separate step that
  receives only the verified patch.
- Verification: the failing command must pass after the patch, in a fresh checkout. How to reject a
  fix that only silences the failure (a skipped test, an edited workflow) is decided with the
  benchmark.

## Sources (read on 2026-12-04)
- Agent SDK: [Python reference](https://code.claude.com/docs/en/agent-sdk/python),
  [migration guide](https://code.claude.com/docs/en/agent-sdk/migration-guide),
  [hooks](https://code.claude.com/docs/en/agent-sdk/hooks).
- Claude Code: [headless mode](https://code.claude.com/docs/en/headless),
  [permissions](https://code.claude.com/docs/en/permissions),
  [GitHub Actions](https://code.claude.com/docs/en/github-actions).
- Messages API: [stop reasons](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons),
  [tool runner](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-runner).
