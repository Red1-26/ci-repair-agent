# ci-repair-agent

An agent that reads a failed CI run, finds the cause and proposes a verified fix.

Work in progress: so far `ci-agent show-failure` reads a failed GitHub Actions run and shows the step
that failed, its command and its errors, and the agent loop of
[ADR-0001](docs/decisions/0001-own-agent-loop-on-messages-api.md) is written; the `ci-agent fix`
command that runs it, verifies the fix and reports it comes next. The rules it
is built under (pull requests only on its owner's repositories, read-only analysis, allowlisted
commands, no secrets in its output) are in [CLAUDE.md](CLAUDE.md).

## Run it
Prerequisites: [uv](https://docs.astral.sh/uv/) and `make`; [Docker](https://docs.docker.com/get-started/get-docker/)
for the commands the agent runs on the analyzed code, each in a disposable container
([ADR-0002](docs/decisions/0002-allowlisted-commands-in-disposable-containers.md)).

```sh
make setup              # dependencies and pre-commit hooks
uv run ci-agent --help
# with CI_AGENT_GITHUB_TOKEN in .env (see .env.example):
uv run ci-agent show-failure Red1-26/ci-repair-playground --branch break/lint
make check              # lint, type check, tests
make test-docker        # the tests that start real containers
```

## License
[MIT](LICENSE)
