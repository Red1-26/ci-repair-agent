# ci-repair-agent

An agent that reads a failed CI run, finds the cause and proposes a verified fix.

Work in progress: so far the `ci-agent` command only prints its help, and the agent loop decided in
[ADR-0001](docs/decisions/0001-own-agent-loop-on-messages-api.md) is not written yet. The rules it
is built under (pull requests only on its owner's repositories, read-only analysis, allowlisted
commands, no secrets in its output) are in [CLAUDE.md](CLAUDE.md).

## Run it
Prerequisites: [uv](https://docs.astral.sh/uv/) and `make`.

```sh
make setup              # dependencies and pre-commit hooks
uv run ci-agent --help
make check              # lint, type check, tests
```

## License
[MIT](LICENSE)
