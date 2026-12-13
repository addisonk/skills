---
name: remove-dead-code
description: Use when asked to delete dead code, prune unused files, exports, dependencies, packages, one-off scripts, or stale agent doc sediment without breaking runtime routes, tests, or durable agent context.
---

# Remove Dead Code

Prune in **staged passes**, never one blind sweep. Static scanners produce leads, not verdicts; verify every candidate against runtime entrypoints, disk reads, and the **protected surface** before deleting.

Read [PASSES.md](PASSES.md) for discovery commands, fixture relocation steps, and lock-in guard templates.

## Protected Surface (Never Delete in Code Passes)

Keep these intact even when Knip or `rg` reports zero imports:

| Category | Why scanners miss it |
|---|---|
| **Durable agent context** (`AGENTS.md`, `PRODUCT.md`, `GLOSSARY.md`, `README.md`, `.agents/{rules,skills}/**`, agent prompt/instruction `.md` files) | Loaded by harnesses or runtime prompt readers, not JS imports |
| **Database migrations & schemas** (`migrations/**`, `schemas/**`) | Append-only history required for resets and branch deploys |
| **Design-system primitives** (e.g., `components/ui/**`) | Shared component-library contract |
| **Indirect & deployed code** (setup side-effects, `await import()`, inline `import('...').Type`, deployed workers/crons/queues/webhooks) | Invisible to static import graphs |
| **Contract tests & fixtures** (`readFileSync` paths, JSON indexes, hash-sealed snapshots, static-source tests) | Loaded by path string; break tests if deleted or reformatted |
| **Interpolated public assets** (e.g., `` `/awards/award-${tier}.png` ``, DB/CMS media) | Dynamic prefixes leave zero exact-filename matches |

Violating the letter of the protected surface violates safe pruning.

## Staged Passes

Ship one focused PR per pass from a clean branch/worktree. Never combine dead-file passes, dead-export refactors, and doc-sediment removal into one mega-PR.

1. **Pass 1 — Dead files, packages, scripts, assets, & deps.** Trace reachability from every live entrypoint (routes, layouts, middleware/proxy, workers/crons, CLI bins, package exports). Confirm zero refs across exact path, basename/stem, folder prefix, dynamic imports, CI workflows, and live docs. **Done when:** typecheck, lint, guards, build, and tests pass, lockfile is synced, and affected ratchet baselines are shrunk.
2. **Pass 2 — Dead exports & unreachable local helpers.** After Pass 1 merges, prune unused exports and private helpers inside live files, then delete newly orphaned files that cascade out. Check static-source tests asserting export names as strings before deleting. **Done when:** all checks pass, plus post-merge worker deploy if worker code changed.
3. **Pass 3 — Doc sediment & workflow drift (*only when asked to prune docs*).** Separate durable truth (`project/`, `operations/`, `knowledge/`) from ephemeral **sediment** (`plans/`, `todos/`, brainstorm/design/prototype dumps, raw benchmarks). **Relocate before retire:** add hash-sealed fixture destinations to `.prettierignore` first, move test-pinned fixtures beside their tests, delete unreferenced sediment, remove drift-causing harness settings (`.claude/settings.json` `plansDirectory`), update stale doc rules/skills to point at the issue tracker, and **lock in** a commit + CI guard blocking retired folders (both nested paths and exact-path symlinks). **Done when:** zero test fixtures remain in agent docs, the guard rejects files and symlinks at or under retired paths, and all JS/TS and secondary-language tests pass.

## Rationalizations

| Excuse | Reality |
|---|---|
| "`.claude/settings.json` sets `plansDirectory`, so keep `plans/`" | When work lives in GitHub Issues / Linear, `plansDirectory` is the drift bug. Remove it so scratch plans stay outside the repo. |
| "Knip flagged it, so it's dead" | Knip misses side-effect setup files, `readFileSync` fixtures, template-string assets, deployed queues, and static-source tests. Verify with `rg`. |
| "I'll comment on open issues to preserve deleted plans" | Git history preserves deleted files. Never comment on or edit external issues unless explicitly asked. |
| "Prettier failed on a moved fixture, so I'll format it" | Reformatting a SHA256-sealed fixture breaks its tests. Add sealed fixture dirs to `.prettierignore` before moving. |
| "Baselines can wait for a follow-up" | Shrink ratchet baselines (`retired-terms`, `eslint-suppressions`, etc.) in the same PR. |

## Handoff Shape

Report every completed pass with four sections, in order:
1. **Removed:** git-measured deleted files, net lines, disk space freed, and removed packages/deps.
2. **Relocated / Edited:** fixtures moved, baselines shrunk, drift settings/guards added.
3. **Intentionally Kept:** scanner false positives and protected surfaces preserved.
4. **Verification:** checks run, CI/review status, and post-merge worker deploy status.
