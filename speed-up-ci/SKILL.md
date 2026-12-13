---
name: speed-up-ci
description: Measure, speed up, and trim GitHub Actions CI workflows and heavy repository checkouts without weakening checks. Use when CI is slow or spiky, workflows serialize independent jobs, tests spend minutes on setup or downloads, or a repository carries bloated media and fixtures.
---

# Speed up CI

Speed up GitHub Actions workflows and heavy checkouts while keeping **the gate** intact: every check, test assertion, retry budget, and required branch-protection status check stays active.

Read [GOTCHAS.md](GOTCHAS.md) before editing workflows, test runners, or database harnesses.

## Steps

1. **Measure the baseline.** Pull the last 20–30 completed runs (`gh api repos/<owner>/<repo>/actions/runs?per_page=30`) to compute median, p90, and worst spikes. Inspect step-level timings on both a typical green run and a spike run (`gh api .../runs/<id>/jobs`). Record branch-protection and ruleset required check names (`branches/<default>/protection` and `rulesets`), and rank tracked folder sizes (`git ls-tree -r -l HEAD`).
   **Done when** every bottleneck has a duration in seconds, every spike has a root cause, every required check name is recorded, and every tracked folder over 10 MB has a byte total and file count.

2. **Audit heavy folders before changing files.** When tracked media, visual baselines, screenshots, or vendor folders exceed 25 MB or slow checkouts, follow [PLAYBOOK-ASSETS.md](PLAYBOOK-ASSETS.md). Separate live **protected surfaces** (bundled assets, test fixtures, doc-linked evidence, external-storage copies) from proven unreferenced scratch output.
   **Done when** every heavy folder is classified as *sparse-exclude in CI*, *proven unreferenced scratch (safe to remove + `.gitignore`)*, or *protected live asset (leave intact and report concrete options)*.

3. **Apply only the playbooks that match the stack.**
   - Node, TypeScript, pnpm/npm, Vitest, Playwright, ESLint, Prettier, Turborepo, or Next.js → [PLAYBOOK-JS.md](PLAYBOOK-JS.md)
   - Postgres, Supabase, or pgTAP tests → [PLAYBOOK-DB.md](PLAYBOOK-DB.md)
   - Swift, Xcode, macOS, Rust, or Tauri → [PLAYBOOK-NATIVE.md](PLAYBOOK-NATIVE.md)
   **Done when** independent checks run in parallel, repeated downloads and builds are cached or scoped, slow suites are balanced across runners without CPU starvation, and every original check still executes.

4. **Preserve the gate.** Whenever a required job splits into parallel jobs, keep a final `if: always()` aggregator job with the exact required check name that requires every upstream job to succeed (or match an explicitly allowed skip). Keep full checks on the default branch and release tags, fail open on path-filter diff or API errors, and scope concurrency cancellation to pull requests (`cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}`).
   **Done when** every workflow validates with `actionlint` (or a YAML parser), every required check name resolves to an enforcing job, and local runs confirm exact test-count parity across shards and sparse checkouts.

5. **Ship and measure before vs. after.** Open a ready PR (or land per repo workflow), verify live CI passes, and compare live **cold** and **warm** run durations against the Step 1 baseline. Fix any review or runner findings directly and re-measure.
   **Done when** every check passes on GitHub and the handoff reports real before/after timings, cold-vs-warm expectations, and any runner/cost tradeoffs.

## Handoff Shape

Report every completed speedup with four sections, in order:

1. **Measured impact:** baseline median/p90/spikes vs. new live timings (noting cold vs. warm cache), plus percent and multiplier change.
2. **What changed:** workflow splits, caches, runner/test config updates, and sparse-checkout savings.
3. **Assets audited:** exact files and MB removed (if any) vs. protected heavy folders kept intact and concrete follow-up options.
4. **Tradeoffs & follow-ups:** added runner concurrency, pre-existing failures untouched, and any external blockers.
