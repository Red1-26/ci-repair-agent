# ci-repair-agent

An agent that reads a failed CI run, finds the cause and proposes a verified fix.

Work in progress. `ci-agent show-failure` reads a failed GitHub Actions run and shows the step that
failed, its command and its errors. `ci-agent fix` repairs it: it reproduces the failure in a
container, lets Claude find and fix the cause with five tools
([ADR-0001](docs/decisions/0001-own-agent-loop-on-messages-api.md)), verifies the fix in fresh
containers and refuses one that hides the failure
([ADR-0003](docs/decisions/0003-verify-a-fix-in-a-fresh-container.md)), then writes a JSON and a
Markdown report: the diff, a short explanation, the cost, the duration and the steps. It never
writes to GitHub. The rules it is built under (pull requests only on its owner's repositories,
read-only analysis, allowlisted commands, no secrets in its output) are in [docs/project-rules.md](docs/project-rules.md).

## Run it
Prerequisites: [uv](https://docs.astral.sh/uv/) and `make`; [Docker](https://docs.docker.com/get-started/get-docker/)
for the commands the agent runs on the analyzed code, each in a disposable container
([ADR-0002](docs/decisions/0002-allowlisted-commands-in-disposable-containers.md)).

```sh
make setup              # dependencies and pre-commit hooks
uv run ci-agent --help
# with CI_AGENT_GITHUB_TOKEN in .env (see .env.example):
uv run ci-agent show-failure Red1-26/ci-repair-playground --branch break/lint
# with CI_AGENT_ANTHROPIC_API_KEY in .env as well; the reports go to var/reports/:
uv run ci-agent fix Red1-26/ci-repair-playground --branch break/lint
uv run ci-agent fix Red1-26/ci-repair-playground --run 47549252529 --model claude-sonnet-5-5
make check              # lint, type check, tests
make test-docker        # the tests that start real containers
```

`ci-agent fix` exits with 0 when the fix is verified, 1 otherwise. Every call to Claude is priced
from `data/prices.toml` and added to `var/spend.json`. A repair stops at 30 steps, $0.50 or 10
minutes of loop, and no call starts once the total budget (`CI_AGENT_BUDGET_USD`: $10 in
`.env.example`, $20 when unset) is used up.

## Benchmark
Work in progress ([ADR-0004](docs/decisions/0004-benchmark-on-real-ci-failures.md)): real CI
failures of public Python repositories, each with the fix a human made, kept as references only.
`ci-agent bench prepare` checks each case against GitHub, builds its image with the dependencies of
its failing commit, then checks offline that the failure reproduces and that the human fix passes
the verification. The archives and what happened to each case stay in `var/bench/`.

## License
[MIT](LICENSE)
