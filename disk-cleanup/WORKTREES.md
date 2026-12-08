# Retire finished checkouts

Use only for an exact enumerated checkout. Preserve primary repositories and every
branch ref. Keep native “any local files” protections enabled. A clean status,
settled badge, deleted chat, or retention setting does not prove disposability.

## 1. Reconcile all owners

Discover registered checkouts and their owning tasks through current supported
interfaces. Group references by the exact real checkout path. Include attachments
as well as thread cwd; cwd alone is incomplete. Retain a shared checkout if any
owner is active, unarchived where archival is required, pinned, unsettled, or
unknown. Preserve conversations instead of changing their status to qualify work.
For live SQLite ownership reads, use `mode=ro` with the WAL visible; do not use
`immutable=1`. See [Gotchas](GOTCHAS.md#make-the-right-retention-decision).

- **Codex:** keep managed automatic cleanup enabled. Use supported ownership-aware
  lifecycle operations for archived/completed owners when available. Read Codex
  ownership read-only (for example `threads.cwd` and `updated_at` in
  `~/.codex/state_5.sqlite`); never edit its state. Do not attach another chat's
  checkout to the cleanup chat or fabricate ownership. A checkout is **stale** when
  every owning chat has had no update for the stale period, or when it has no
  owning chat and its Git metadata (`HEAD`, `index`, `logs/HEAD`) is unchanged for
  that period. The stale period defaults to three days; the machine configuration
  may override it. A stale checkout is a retirement candidate even while its chat
  is unarchived: apply steps 2 to 4 unchanged, back up ignored files under
  `~/.codex/worktree-recovery`, and remove it with `git worktree remove`. Preserve
  every non-stale checkout and every checkout that fails a Git check.
- **T3 Code:** when available, inspect current
  `orchestration_v2_projection_threads` and `orchestration_v2_projection_runs` in
  the configured `statev2.sqlite` read-only; legacy `projection_threads` is stale.
  Validate the current schema. Enumerate only registered linked worktrees within
  the configured T3 worktree root. Require every referencing thread to be settled,
  archived, or deleted, none pinned/unsettled, and no active run. Retain uncertain
  status transitions. Keep **Any local files** protection enabled.
- **T3 scheduled-run threads:** a thread created by a recurring scheduled task
  may finish its run without ever being settled, so it never passes the
  settled-or-archived gate. Don't treat it as settled. Report the task title,
  its cadence and the checkouts its threads hold, and suggest the user run that
  task in the main checkout or have it settle its own thread. T3's
  `schedule_task` tool can change a task's prompt but not its workspace; new
  tasks it creates also get a worktree. Moving a task to the main checkout
  needs T3's own settings.
- **Claude Code subagent worktrees** (`<repo>/.claude/worktrees/agent-*`): Claude
  Code removes these automatically only when they have no changes, so any
  subagent that commits leaves one behind. Record branch, HEAD, status, last
  commit date and whether HEAD is reachable from a remote branch. The owning
  session is usually unknown, so flag them; a missing owner is a blocker.
- **Manual checkouts:** discover configured locations and supported ownership
  records; establish every owner has finished. Missing ownership is a blocker,
  not abandonment proof. Apply the same recovery checks below.

Completion: each existing checkout has a recorded owner classification and every
retirement candidate has only verified finished owners.

## 2. Validate Git and inactivity

Validate user ownership, real paths without symlink traversal, and Git
registration. Retain checkouts with submodules, embedded repositories, ambiguous
registration, tracked changes, or untracked files. Require HEAD to be reachable
from a verified main branch or from a remote-tracking branch, so every checkout
commit is already on the remote. Squash-merged pull requests leave HEAD off main
for good, but their commits stay on the pushed branch, so they qualify. Use the
existing remote-tracking refs (`git branch -r --contains HEAD`); a fetch is not
required. Preserve unpushed commits; uncertainty about merge or remote recovery
blocks removal. Preserve branches even when merged.

Check associated runs, processes, cwd, open files, previews, development servers,
builds, media workers, and simulator sessions. Both application/task state and OS
evidence must establish inactivity. An open-file command failure is uncertainty.

**Settled-owner work.** When every owning chat is settled, archived or deleted,
local work doesn't keep the checkout. Switch it to a local branch named
`do-not-merge/<branch or folder name>` (add a suffix if the name exists) and
commit every change that is not ignored, with hooks off. Never push it. Verify the
branch points at that commit, then continue with step 3: the local
`do-not-merge/*` branch counts as recovery for this check. Skip the save and keep
the checkout if a merge, rebase or cherry-pick is in progress, it has submodules,
or any process uses it.

Completion: recorded HEAD, clean tracked/untracked status, verified recovery,
registration, and no active association.

## 3. Inspect ignored files and preserve local data

Enumerate ignored files separately. Classify contents rather than trusting names.
Verified generated dependencies/caches such as `node_modules`, `.next`, `.turbo`,
and `__pycache__` may be discarded with an otherwise eligible finished checkout;
the standalone seven-day cache rule does not apply to this retirement branch.

Regenerable build caches (for example DerivedData, including project-registered
caches) count as generated: discard them with the checkout. Never move them into
recovery. A move within the same volume frees nothing.

Preserve every other ignored file, including private environment/configuration,
assets, and unique outputs, in a dated owner-only recovery directory. Use the
configured recovery root (for T3, typically `~/.t3/worktree-recovery`). Check total
backup size and sufficient free-space reserve before copying. Verify regular-file
hashes and symlink targets without following links. Reject special files,
ownership ambiguity, symlink escapes, and unsafe backup paths; conservatively
retain unhandled links. Keep contents and secrets out of reports.

Completion: every ignored file is either verified generated or covered by a
verified backup receipt; all backup limits and headroom requirements pass.

## 4. Recheck, remove, verify

Immediately before removal, refresh all thread/run/attachment state, HEAD, Git
status, ignored-file inventory, processes/open files, and backup verification.
Require these to match the approved candidate. If anything changes, retain it.

Use the supported app lifecycle operation. For an eligible registered Git linked
worktree where standard retirement is supported, use `git worktree remove` on its
exact path **without `--force`**. Keep branch refs intact. Never use `git clean`,
manual app-database edits, or arbitrary folder removal to bypass a refusal. A
supported lifecycle tool that snapshots changes still requires the ignored-file
backup gate above.

Verify the checkout is actually absent, registration is consistent, branch refs
remain, and recovery receipts are intact. Record removed checkouts, backed-up
file count/bytes, and retained dirty/unmerged/shared/active/unknown categories.
Counts and directory sizes do not establish unique bytes reclaimed.
