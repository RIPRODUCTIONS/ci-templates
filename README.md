# ci-templates

Reusable GitHub Actions workflows (`workflow_call`) for RIPRODUCTIONS repos.

| Template | Steps |
|---|---|
| `node-web.yml` | setup-node -> `npm ci` -> lint -> typecheck -> test -> build (each script optional, `--if-present`) |
| `pnpm.yml` | same as node-web with pnpm (`--frozen-lockfile`, optional `recursive`) |
| `expo.yml` | `npm ci` -> `tsc --noEmit` -> `expo-doctor` -> Expo SDK package versions -> `expo export` for ios + android (Linux) |
| `python.yml` | uv venv -> install requirements/pyproject -> ruff -> pytest (`allow-no-tests`) -> `uv pip check` |
| `security.yml` | non-blocking `npm audit` / `pnpm audit` / `pip-audit`, results in the job summary |

Every template: `runs-on` input (JSON, default `"ubuntu-latest"`), `timeout-minutes` 15,
dependency caching, a random `PORT`, `concurrency` per ref (cancel-in-progress on PRs),
`permissions: contents: read`, and a `dummy-env` input (newline-separated `KEY=VALUE`
placeholders; never put real secrets there). No secrets are required.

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
      # runs-on: '["self-hosted","linux","x64"]'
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

Validate changes with `actionlint` before pushing.
