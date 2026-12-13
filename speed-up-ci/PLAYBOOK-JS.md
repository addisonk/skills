# JS, TypeScript, Vitest, Playwright & Next.js Playbook

Load when the repository uses Node, pnpm/npm, Vitest, Playwright, ESLint, Prettier, Turborepo, or Next.js.

## 1. Vitest: Stop Booting `jsdom` for Pure-Node Tests

- Measure `environment` and `setup` times in Vitest's summary line. Global `environment: 'jsdom'` and DOM `setupFiles` (`@testing-library/jest-dom`) often spend more time initializing fake browsers than running tests.
- Default `environment` to `'node'` and remove global DOM `setupFiles`. Split into explicit projects:
  - `unit-node`: pure `.test.ts` files (no `jsdom`, no DOM setup file). Keep `// @vitest-environment jsdom` on the few `.test.ts` files that touch `window`/`document`.
  - `unit-dom`: `.test.tsx` and DOM-only test files (`jsdom` + `vitest.setup.ts`).
- Separate non-DB unit tests from Postgres/contract tests so unit-test runners skip database installation and boot completely.

## 2. Test Sharding & Smart PR Lanes

- On 2-vCPU GitHub runners, pair `--maxWorkers=1` with 2–4+ parallel shards instead of raising workers per runner.
- Balance shards so heavy files do not cluster in shard 1: use a deterministic snake-order `BaseSequencer` sorted by file size (or round-robin over selected files), and verify exact file-count and test-count parity locally across all shards.
- For large monorepos with related-test selection:
  - Small PRs (e.g., `<= 20` selected files): run inline inside the selector job to skip a second runner checkout and install.
  - Medium PRs (e.g., `21–160` files): shard selected files round-robin across 2–6 runners while running flake repeats in parallel.
  - Large PRs (`> 160` files or shared-config edits) and `main`: run the full sharded suite.
- Hunt real `setTimeout` sleeps in tests (e.g., retry tests switching to `vi.useRealTimers()`) and switch them to `vi.runAllTimersAsync()` without weakening assertions.

## 3. Playwright & Browser Verification

- Cache `~/.cache/ms-playwright` with `actions/cache@v4` keyed on `${{ runner.os }}-<playwright-version>` (read from the lockfile or `node_modules`).
- Prefer `playwright install --only-shell chromium` when headless shell suffices.
- Replace unconditional `--with-deps` on `ubuntu-latest` with an `ldd` check on the Chromium binary that calls `playwright install-deps chromium` only when a shared library is missing.
- Split non-browser jobs (lint, typecheck, unit tests, build) away from browser jobs so only browser jobs install Chromium.
- Inside Playwright suites: enable `fullyParallel: true` with per-test temp output directories so workers never collide on shared build files; replace blind `waitForTimeout(...)` sleeps with condition waits; transfer fixture images via `toDataURL` instead of serialized byte arrays over CDP.

## 4. Lint, Formatting, Typecheck & Build

- **Lint/Prettier:** Scope JSX/component ESLint rules and cross-file caches to JSX-capable files (`.js`, `.jsx`, `.tsx`). On PRs, run Prettier only on changed files unless Prettier config, ignore files, manifests, or shared stylesheets changed. Run independent lint/guard scripts concurrently.
- **Typecheck:** Run typechecking in parallel with lint and tests, never sequentially ahead of them. In `turbo.json`, remove `dependsOn: ["^typecheck"]` when internal packages export `.ts` source with `"noEmit": true` so all workspaces typecheck in parallel. Run independent `tsconfig.*.json` checks concurrently.
- **Caches:** Enable `"incremental": true` in TypeScript configs and cache `.turbo/cache` (`TURBO_CACHE_DIR=.turbo/cache`), `**/tsconfig*.tsbuildinfo`, and `.next/cache` (with `NEXT_TELEMETRY_DISABLED: '1'`). Prune stale cache entries older than 7 days to keep archives compact.
- **Installs:** For workflows that only test one workspace, use filtered installs (`pnpm install --frozen-lockfile --filter . --filter <pkg>...`) and workflow-scoped `actions/cache` keys with `restore-keys` instead of one giant cross-workflow cache. Pass `--prefer-offline`; for independent `npm ci` subpackages, run installs in parallel with `--prefer-offline --no-audit --no-fund` and aggregate exit codes.
