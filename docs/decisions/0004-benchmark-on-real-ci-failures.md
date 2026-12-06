# ADR-0004 — Benchmark the agent on 20 real CI failures, offline, judged like a repair

- Status: Accepted
- Date: 2026-12-06

## Context
Phase 1 measured the agent on five failures made for it, in the playground. Phase 2 measures it on
real failures of public Python repositories, against two other systems, within a total budget. The
owner set the principles in the Phase 2 brief:
- 20 real CI failures of public Python repositories, more recent than the training cutoff of the
  models compared, each with the fix a human made;
- the failing command (pytest, ruff, mypy, pyright…) fails again in our container; the human fix
  is short; no flaky test, no external service, no secret;
- only references are stored (repository, failing commit, fix commit, command), never code
  (project rules, rule 6); the list is shown to the owner before any run;
- one Docker image per failure, built once with its dependencies and reused by every run: the runs
  have no network, as in ADR-0002;
- a failure is repaired when the command that failed passes again in a fresh container, with no
  regression and no cheating (a test deleted or skipped, a configuration weakened);
- the systems: our agent with Haiku 5.5 (3 runs per failure) and with Sonnet 5.5 (1 run per
  failure), and Claude Code headless (`claude -p`, 1 run per failure);
- $10 at most for the whole benchmark, estimated on 2 failures and shown to the owner first;
- a static HTML report, and the three key numbers in the README; `make bench` reproduces the
  report.

The models overview of the Claude documentation gives June 2026 as the training data cutoff and the
reliable knowledge cutoff of Haiku 5.5, Sonnet 5.5, Opus 5.5 and Fable 5.2 (read on 2026-12-06):
the failures and their fixes must date from 2026-07-01 or later.

## Decision

### The cases
`bench/cases.toml` lists the cases. A case holds references and nothing else:
- the repository, the failed GitHub Actions run, its date, the failing commit and the fix commit
  (full SHAs; the fix commit is the human fix, a child of the failing commit);
- the Python version and the dependencies to install: the extras, dependency groups and
  requirement files of the failing commit, plus the packages its CI installs by name (a pinned
  linter, for instance);
- the failing command and the checks, each a name and an argument list;
- the files the human fix changes.

A failure becomes a case only if every one of these holds, checked by `ci-agent bench prepare`:
- the repository is public; the failed run and the fix commit date from 2026-07-01 or later;
- the failing command fails twice out of twice at the failing commit, in the case's image, without
  network; at the fix commit, it passes twice out of twice, and so does every check;
- the human fix is short: at most 3 files and 30 changed lines; it changes no dependency, no CI
  workflow, and the rules of ADR-0003 accept it, so a fix without masking exists;
- nothing needs a service, a secret or the network: the runs have none, so such a failure does not
  pass at the fix commit and drops out.

A failure that breaks a rule is dropped, never adjusted. Candidates are found from the GitHub API
by a script: a failed run (a push to the default branch, or a pull request) followed by a
successful run of the same workflow whose head is the failing commit's child, with a short fix in
Python or configuration files, and no other run of the failing commit that passed (a flaky run).

### One image per case
`ci-agent bench prepare` builds the image of each case once, with network access, and tags it with
a hash of what it is built from:
- from `python:3.X-slim` pinned by digest;
- uv installs the case's dependencies into `/venv`, wheels only, with `--exclude-newer` set to the
  failed run's date: the versions the CI could install that day;
- the analyzed project is neither built nor installed: as in ADR-0002, it is put on `PYTHONPATH`,
  and the image holds no code of it.

Every run of every system reuses the image, in containers with the options of ADR-0002 and no
network. The image takes the place of ADR-0002's dependency volume: the only networked step
happens once per case, before any run.

### A run
1. The failing commit's archive is extracted into a new temporary directory.
2. The failing command runs in the case's image: its output, quoted as data, makes the task. The
   task is the same text for the three systems; it replaces the CI log that `ci-agent fix` quotes,
   because the log comes from another machine and another environment.
3. The system works on the checkout with the case's commands, which are its allowlist: our agent
   through `run_command`, Claude Code through its `Bash` tool limited to them (ADR-0005).
4. Every system has the same limits: 30 steps (turns), $0.50 and 15 minutes.

### Success
A run succeeds when its diff passes the verification of ADR-0003, with the case's image in place of
a new install:
- the diff is applied, whole, to a fresh extraction of the failing commit;
- it is refused before anything runs if it masks the failure (ADR-0003) or changes the dependencies
  (the image cannot change; the human fix needed no such change);
- in new containers from the case's image, without network: the failing command passes, every check
  passes, and the test run passes at least as many tests as at the failing commit.

A failed run gets the first category that applies: no change; masking; dependency change; still
failing (the failing command); regression (a check fails, or fewer tests pass). How its loop ended
(finished, a limit, an API error) is kept beside the category.

### The systems
- our agent with Haiku 5.5: 3 runs per case, to see how much a cheap model varies;
- our agent with Sonnet 5.5: 1 run per case;
- Claude Code headless (`claude -p`) with Sonnet 5.5, the model of our second system, rather than
  its default: 1 run per case, isolated as ADR-0005 decides. It runs only once that ADR is
  accepted.

### Budget
The benchmark has its own ledger, `var/bench/spend.json`, capped at $10. A run starts only if what
is left covers its maximum cost ($0.50). Our agent's runs are priced from `data/prices.toml`; Claude
Code's from its own report. The cost and duration of the whole benchmark are estimated from 2
cases and shown to the owner before the full run.

### What is kept
- `bench/results/`, committed: one JSON file per run with the case, the system, the run number,
  success, failure category, cost, duration, steps, tokens, the files changed and whether they are
  the files of the human fix. Numbers and references: no code, no diff, no explanation (they quote
  the code), no secret.
- `var/bench/`, never committed: the archives, the tasks, the diffs, the explanations and the
  transcripts, for reading a run.
- `docs/bench/index.html`, committed: a static report built from `bench/results/` alone, with the
  success rate, median cost and median duration per system, the failures by category, and the
  comparison with the human fixes.
- `make bench` prepares what is missing, runs what has no result yet, then builds the report: with
  every result committed, it rebuilds the same report without spending anything.

## Consequences
- 20 cases is a small sample: one case is 5 points of success rate. The report gives the counts
  beside the rates.
- Only failures with a human fix that our rules accept and that runs offline are measured: failures
  that need the network, a service or a dependency change are left out by construction.
- `--exclude-newer` approximates the CI's environment; the validation shows that the failure and
  its fix behave in it as they did in the CI.
- Projects that must be installed to run (compiled extensions, generated version files, entry
  points read at import) drop out at validation, since the project is never built (ADR-0002).
- The task quotes our reproduction rather than the CI log, so the benchmark does not measure the
  reading of real CI logs; `ci-agent fix` keeps doing that on the owner's repositories.
- Models do not answer the same way twice: the medians and the three Haiku runs show the spread,
  not a confidence interval.
- Images take disk space (a few hundred MB each) and the first `make bench` needs network to build
  them; the runs themselves never do.
