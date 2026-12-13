# Staged Pruning Reference

Consult this reference when executing discovery, fixture relocation, or lock-in guards for `remove-dead-code`.

## Pass 1 & 2 — Verification & Discovery Commands

1. **Workspace packages with zero external consumers:** list every `packages/*/package.json` name and `rg -l --fixed-strings "<pkg-name>"` outside the package directory. Before deleting a zero-consumer package, check root `vitest*.ts`, `tsconfig*.json`, `turbo.json`, `package.json`, and `.github/workflows/**`, then regenerate the lockfile (`pnpm install` / equivalent).
2. **Dead files & unused exports (JS/TS):** run `knip` with `--include-entry-exports` so private workspace package barrels are scanned, plus explicit entrypoint globs for framework files (Next.js App Router, workers/crons, CLI scripts).
3. **Reachability check before deleting any candidate:** search the entire repo for:
   - exact relative/aliased path
   - filename stem (catches dynamic `import()`, `readFileSync()`, `new URL(..., import.meta.url)`, and static-source contract tests)
   - parent folder name for `public/` assets (catches template literals like `` `/awards/award-${tier}.png` `` and CSS `url(...)`)
   - CI/deploy registries (e.g., worker task/queue lists, `package.json` scripts, `.github/workflows/`, `.claude/settings.json`, `.husky/`).
4. **Cascading Pass 2:** pruning unused exports inside live files frequently orphans helper files and dependencies. Re-run reachability once after trimming exports, and delete newly orphaned files in the same PR.
5. **UI evidence CI labels:** if a pass deletes unused `.tsx`/`.css` files with zero rendered UI change, apply the repo's no-visual-change PR label (when configured) so screenshot gates pass cleanly.

## Pass 3 — Relocate Before Retire (Doc Sediment)

Execute in this exact order so tests and formatters never break:

1. **Audit live references first:** scan all code, tests, scripts, workflows, rules, skills, and live runbooks for references into candidate sediment folders (`plans/`, `todos/`, `research/`, `brainstorms/`, `designs/`, `prototypes/`, `outputs/`, `residual-review-findings/`).
2. **Protect hash-sealed fixtures before moving:** if moved fixtures are digest-checked (e.g., SHA256-verified `.json` / `.json.gz` eval snapshots) and previously lived under a `.prettierignore`d folder (like `.agents/**`), add their destination fixture folder to `.prettierignore` *before* moving or staging them.
3. **Relocate test-pinned fixtures beside their tests:** move runtime-read datasets into `packages/<pkg>/tests/fixtures/` or `packages/<pkg>/evals/<suite>/fixtures/` (and active operational baselines into `operations/runbooks/fixtures/`).
   - Trace **transitive** references inside JSON indexes (e.g., `report-index.json`, `review-index.json`) so sibling control/label files move together.
   - Update relative paths inside moved JSON indexes only when the index itself is not whole-file hashed; verify by running both JS/TS and secondary-language (e.g., Python `unittest`) suites.
4. **Update CI path classifiers & rules:** remove retired doc paths from CI test-selection/prompt-source allowlists (moved fixtures now inherit their package's test classification automatically).
5. **Fix root-cause drift sources:**
   - Remove repo-local `"plansDirectory"` from `.claude/settings.json` (lets Claude Code default to user-local `~/.claude/plans/`).
   - Rewrite doc-maintenance rules and issue-investigation skills so plans, todos, specs, and RCAs route to the team's issue tracker (respecting any protected/human-written issue rules).
   - Remove stale links in `README.md` and live runbooks.
6. **Shrink ratchet baselines:** regenerate baselines (`retired-terms`, `topic-literals`, `eslint-suppressions`, `hydration`) and confirm zero baseline growth.

## Lock-In Guard Pattern

Extend the repository's pre-commit + CI instruction/file guard (the one that runs on docs-only PRs too) to reject any file or symlink in retired work-artifact folders.

Match **both** nested paths and the exact folder path without a trailing slash (Git records a directory symlink like `.agents/docs/plans -> project` without a trailing `/`):

```js
export const RETIRED_AGENT_DOC_PREFIXES = Object.freeze([
  '.agents/docs/plans/',
  '.agents/docs/todos/',
  '.agents/docs/residual-review-findings/',
  '.agents/docs/research/',
]);

const isRetiredAgentDoc = (file) =>
  RETIRED_AGENT_DOC_PREFIXES.some(
    (prefix) => file === prefix.slice(0, -1) || file.startsWith(prefix)
  );
```

Check both tracked/staged `files` and `symlinks`, print an actionable fix pointing directly to the team's issue tracker workflow, and add unit tests covering:
- regular files in each retired folder
- symlinks *inside* a retired folder and symlinks *at* the exact retired folder path
- allowed durable homes (using fictional example filenames so repo path-pinning tests never trip).

## Exact Accounting Across Passes

Measure exact totals from git merge commits rather than estimates:

```bash
git diff --numstat -M <sha>^1 <sha>
git diff --name-status -M <sha>^1 <sha>
# Exact deleted byte size from parent tree:
git cat-file --batch-check='%(objectsize)' < <(printf '%s\n' "${deleted[@]/#/${sha}^1:}")
```
