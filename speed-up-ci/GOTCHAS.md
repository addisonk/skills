# CI Speedup Gotchas

Known failure modes across GitHub Actions, test runners, databases, and asset trims. Check these before editing.

## Gate & Workflow Traps

- **Splitting a required check breaks merge protection.** GitHub matches required checks by exact job display name. When splitting a required job into parallel jobs, add a lightweight `if: always()` aggregator job with the exact original name that exits non-zero unless every upstream `needs.<job>.result` is `success` (or an explicitly allowed skip).
- **Skipping a required path-scoped job leaves PRs stuck pending.** If a job is required on `main`, never skip it with a job-level `if:`. Instead, when unaffected on a PR, run a ~2 s step on `ubuntu-latest` that exits 0 so the required check turns green; keep full runs on `push` to `main` and releases.
- **Path filters that silently fail closed skip needed tests.** In custom PR file classifiers, fail open (run everything) on GitHub API errors, pagination limits, or parse failures, and run `git diff --no-renames` so both the old and new paths of a moved file trigger matching lanes.
- **Canceling `main` pushes loses post-merge signal.** Always guard concurrency cancellation with `cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}` (or `github.event_name == 'pull_request'`).

## Runner & Tooling Traps

- **2-vCPU GitHub runners starve `--maxWorkers=2` suites.** Private `ubuntu-latest` runners have 2 vCPUs. Running Vitest `--pool=forks --maxWorkers=2` on CPU-heavy suites doubles test durations and triggers 5 s timeouts. Run `--maxWorkers=1` across more balanced shards instead.
- **Uncached `apt-get` and `playwright install --with-deps` cause 6–21 minute mirror spikes.** Ubuntu/Azure mirrors throttle unpredictably. Cache Playwright browsers (`~/.cache/ms-playwright`) and `.deb` packages keyed on OS + image/package version, and inspect Chromium shared libs with `ldd` before invoking `install-deps`.
- **Fresh runners have no `.next/` build directory.** Tests that start `next start` or read build output pass locally because `.next/` already exists, then fail in CI if placed before the build step. Order the build step before server-backed tests.
- **ESLint `--concurrency=auto` can regress warm caches.** Worker-pool startup overhead can slow warm-cache ESLint runs 2–3× and emit `ESLintPoorConcurrencyWarning`. Keep single-threaded ESLint per process and parallelize across separate lint, typecheck, and test processes.
- **Vitest evaluates `--project` CLI filters before Vite plugins run.** Adding a project alias inside a Vite plugin hook will not satisfy `--project <old-name>`. When splitting `unit` into `unit-node` and `unit-dom`, update callers and docs to `--project 'unit*'`.

## Database & Checkout Traps

- **`CREATE DATABASE ... TEMPLATE` drops `ALTER DATABASE` settings.** PostgreSQL template cloning does not copy `pg_db_role_setting` rows (`search_path`, custom GUCs), causing extensions in non-`public` schemas (such as pgTAP in `extensions`) to fail with missing-function errors. Query `pg_db_role_setting` on the template DB and replay `ALTER DATABASE <clone> SET ...` on every worker clone.
- **Sparse checkouts break `fs.existsSync` in scope selectors.** When a scope/selector job runs in a sparse checkout, probe repository paths via `git ls-tree -rtz --name-only HEAD` instead of checking the working tree so excluded or renamed test files stay visible.
- **Removing tracked files from `HEAD` does not shrink `.git` pack history.** Deleting big assets speeds up working trees, shallow clones, and `filter: blob:none` checkouts immediately, while reclaiming historical `.git` pack size requires a separate history rewrite (`git filter-repo`).
