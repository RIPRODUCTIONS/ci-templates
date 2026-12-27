# ci-templates

Reusable GitHub Actions workflows (`workflow_call`) for RIPRODUCTIONS repos.

**Status (2026-12-24):** in use. Callers that reference `@main` get every merge at once, so a change here must stay
compatible with all of them: add optional inputs, never rename or remove an input or a job.

| Template | Steps |
|---|---|
| `node-web.yml` | setup-node -> `npm ci` -> lint -> typecheck -> test -> build (each script optional, `--if-present`) |
| `pnpm.yml` | same as node-web with pnpm (`--frozen-lockfile`, optional `recursive`) |
| `expo.yml` | `npm ci` -> `tsc --noEmit` -> `expo-doctor` -> Expo SDK package versions -> `expo export` for ios + android (Linux) |
| `python.yml` | uv venv -> install requirements/pyproject -> ruff -> pytest (`allow-no-tests`) -> `uv pip check` |
| `checks.yml` | secret scan of the whole history (pinned gitleaks, fails if it read no commits) -> shell syntax + shellcheck -> a hint on lines that lose a failure before `\| tee` |
| `security.yml` | non-blocking `npm audit` / `pnpm audit` / `pip-audit`, results in the job summary |

Every template: `runs-on` input (JSON, default `"ubuntu-latest"`), `timeout-minutes` 30 (see Time limits),
dependency caching on GitHub-hosted runners only (`checks.yml` caches nothing), `concurrency` per ref, plus directory and (except `security.yml`)
language version for the templates that have them (cancel-in-progress on PRs), and `permissions: contents: read`. All but `security.yml` and `checks.yml` also set a
random `PORT` and take a `dummy-env` input (newline-separated `KEY=VALUE` placeholders; never put real secrets
there).
No secrets are required.

`security.yml` never blocks. Its warning says either that vulnerabilities were found or that the audit "did not
complete", in which case nothing was checked.

## Using `checks.yml`

| Expect | What to do |
|---|---|
| The scan covers the history of every branch and tag: one old finding, also on somebody else's branch, turns every pull request red | Cancel a real key first. Then record a reviewed finding by its fingerprint in `.gitleaksignore`, with a comment saying why |
| A `.gitleaks.toml`, a `.gitleaksignore` entry or a `gitleaks:allow` comment switches the scan off for what it names, also from inside a pull request | Review changes to these like changes to the check itself |
| A `.sh` file with no `#!` line fails the lint (SC2148); one whose first line names another shell, such as zsh, is listed as a warning and not checked, with or without an extension. A script name with a control character fails the step. A file without `.sh` or `.bash` is linted when its first line names `sh`, `bash` or `dash` | No `#!` line: add `#!/usr/bin/env bash`, or a `.shellcheckrc` with `shell=bash` |
| What git warns about during the scan turns it red (gitleaks lets the rename-limit warning through; nothing is lost then) | Fix what the ERR line names, such as a bad line in `.gitattributes` |
| A finding in a merge conflict fix is reported under a path such as `b/src/x` | In `.gitleaks.toml` path rules, write `(?:^\|/)src/`, not `^src/` |
| Binary files are read too: a history with very large ones scans slowly (60 MB took about 2 minutes) | Allow those paths in `.gitleaks.toml`, or raise `timeout-minutes` |
| The scan ignores the runner's global git config, also `safe.directory` | The runner user must own the checkout |
| A line such as `npm test \| tee log` in a step without pipefail gets a warning, never a red run: it passes when the command fails. Only a line that is nothing but `command \| tee file` is seen, in the repo's own `.github/workflows`. A line with more after `tee` is left alone on purpose: in `npm test \| tee log && grep -q PASS log`, `shell: bash` would hide the failure. No warning does not mean that nothing is lost | `shell: bash` if the failure must count, `\|\| true` if the step is meant not to block |
| It needs a Linux runner with `shellcheck`. The `tee` hint reads workflows with `python3` and PyYAML, and only says so when they are missing | `shellcheck: false`, `pipelines: false` |
| Unlike the other templates it caches nothing, and has one concurrency group per ref | |

**What the secret scan does not read.** A green tick says nothing about these:

- commit and tag messages, branch names and git notes;
- what gitleaks' default configuration skips: images, fonts, Word and Excel files and PDFs, `.bin` and `.exe` files, lock files (`package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `poetry.lock`, `go.sum` and others), `node_modules`, Go and Ruby `vendor` folders, `lib` in virtualenvs, common JavaScript libraries, and files named like `gitleaks.toml`;
- what is inside compressed files (zip, tar, gzip), in UTF-16 text, in Git LFS objects or in submodules;
- what a merge of three or more branches at once (an octopus merge) adds by itself;
- a file moved unchanged out of one of those skipped paths (the move adds no lines);
- commits reachable only from deleted branches or from other pull requests;
- a secret that matches none of gitleaks' rules.

It needs git 2.36 or newer on the runner.

Callers on our own runners pin a commit, not `@main`: a change here then reaches them only by a reviewed bump.

```yaml
jobs:
  checks:
    uses: RIPRODUCTIONS/ci-templates/.github/workflows/checks.yml@<commit on main>
    with:
      runs-on: '["tower"]'
```

## Time limits

`timeout-minutes` limits work, not waiting. Our own runners hold a job in "Set up runner" until a slot is free (up to
90 minutes), and GitHub counts that against the job's limit, so:

| | Each step | Whole job |
|---|---|---|
| Our own runners (`runs-on` contains `self-hosted` or `"tower"`) | `timeout-minutes` | at least 100 minutes more |
| Anything else (GitHub-hosted) | `timeout-minutes` | `timeout-minutes` |

A hanging step is stopped after `timeout-minutes`. GitHub expressions can't add, so the job limit comes from a table
that rounds up: exactly +100 for 10, 15, 20, 30, 45, 60, 90, 120 and 180 minutes, more for values between them, and
1440 above 360. A new own-runner label that is neither `self-hosted` nor `tower` must be added to the expression in all
six templates, or its jobs get the short limit.

## Caller example

```yaml
# .github/workflows/ci.yml
name: CI
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  ci:
    uses: RIPRODUCTIONS/ci-templates/.github/workflows/node-web.yml@main
    with:
      build-script: ""            # skip a step
      # runs-on: '["self-hosted","linux","x64"]'   # on our own runners, also pin a commit instead of @main
      # dummy-env: |
      #   NEXTAUTH_SECRET=ci-dummy
  security:
    uses: RIPRODUCTIONS/ci-templates/.github/workflows/security.yml@main
```

The required status check name is `<caller job id> / <template job>`, e.g. `ci / node-web`.

## Expo version drift (`expo.yml`)

`expo-doctor` compares your pinned Expo packages with Expo's live expected list for the installed SDK
(`api.expo.dev`), so a new SDK patch release could turn CI red with no code change. The template now skips only that
one check inside `expo-doctor` (`EXPO_DOCTOR_SKIP_DEPENDENCY_VERSION_CHECK`, documented in the expo-doctor README) and
re-runs the same comparison (`npx expo install --check --json`) in the **Expo SDK package versions** step:

| Drift from the expected version | Result |
|---|---|
| major or minor (or a version that cannot be parsed, or an answer that cannot be read) | job fails |
| patch only | warning annotation + job summary table, job passes |
| the command prints nothing and exits 0 or 1 (e.g. Expo's API unreachable) | warning "NOT checked", job passes (`expo-doctor` itself passes here) |

Every other `expo-doctor` check is unchanged and still blocks. Fix drift with `npx expo install --fix`. Set
`expo-patch-drift-blocking: true` to make patch drift fail too. `expo-doctor-blocking: false` still makes both steps report-only.
On Expo SDK below 54 (no `--json`) the step runs plain `expo install --check`, so any mismatch fails, as `expo-doctor` did.
Callers pinned to a commit SHA keep the old behaviour until they bump the pin.

## Access

This repo is public so both public and private RIPRODUCTIONS repos can call it. It contains only generic workflow steps — never add secrets or project-specific values here.

## Check, release, take back

- Check: `scripts/check.sh` runs `actionlint` and the tests in `tests/`. It needs `uv`, and `actionlint` or Go. `.github/workflows/ci.yml` runs it, and `checks.yml`, on every pull request and on `main` (GitHub-hosted: this repo is public).
- Release: merging to `main` is the release; there are no tags.
- Take back: `git revert` the merge commit on `main`. A single caller can pin an older commit SHA instead of `@main`.
