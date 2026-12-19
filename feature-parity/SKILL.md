---
name: feature-parity
description: Decide where a new, changed, or removed feature belongs across product surfaces. Use when planning feature work and again before completion, including changes to shared behavior, APIs, or agent tools.
---

# Feature parity

Make the coverage decision twice, even for a request that names one platform. Surfaces can ship independently. Match the user outcome while respecting each platform's conventions.

## When planning

1. **Define a testable outcome.** Who can do what, with which data, and what should another client see afterward? Include denial and recovery where relevant. An editor might archive a document from a web menu, an iOS swipe action, or a macOS keyboard shortcut. All three should preserve the same document and enforce the same roles.
2. **Find the actual surfaces.** Read the project's instructions and `PRODUCT.md` or equivalent for supported platforms, planned clients, and intentional differences. Cross-check routes, build targets, schemas, tool registrations, feature flags, tests, and release evidence as needed. If docs are missing or stale, work from those sources and label assumptions. Keep uncertain coverage **unknown** until verified. A target in source alone doesn't establish shipment.
3. **Trace the change beyond the entry point.** Check the web app, native iOS and macOS apps, and any other clients you discover. Follow shared reads and writes through APIs, storage, and MCP tools, including consumers that only display the result. Check the marketing site's availability claims, user docs, tool descriptions, and agent rules when promises or instructions could change. Expose actions to agents only where the product intends it.
4. **Decide scope per relevant surface.** Separate the surface's status (shipped, in development, planned, unknown) from the feature decision below. Record the reason and how to verify it in the existing plan or work notes.

| Decision | When to use it |
| --- | --- |
| Change now | Implement and verify the outcome within the requested scope. |
| Already covered | The outcome works today. Identify the check that proves it. |
| Intentional difference | A product decision or platform constraint justifies different behavior. Cite the reason. |
| Gap | The outcome belongs here but is missing. Identify the follow-up. |
| Not applicable | This surface has no role in the outcome or its claims. |

For a planned client, record a future acceptance check. Leave the build for its own project unless requested. On a shipped client, treat missing expected behavior as a gap even when the request names only another platform. If only one surface matters, a sentence is enough. Skip the exercise for internal changes with no effect on behavior, contracts, or claims.

For substantial independent work, suggest a parallel split. Agree on the shared contract and test cases first. Give one owner the schema and permissions, separate owners the affected clients or tools, and one integrator the cross-client checks. Start agents only with existing authorization. Keep tightly coupled edits together.

## Before completion

- Revisit the decisions against the actual diff and rollout. Exercise the outcome on changed surfaces and verify any claimed existing coverage. For shared data, write on one client, read and edit on another, then reopen on the first. Include supported older versions. Check allowed and denied paths through each affected entry point, including direct API or MCP calls.
- **Block release for permission or data compatibility regressions.** A viewer gaining write access, an authorized role losing access, or an older client silently dropping new fields on save must be fixed or safely isolated and retested. If the fix falls outside scope, report the blocker. If a critical check is unavailable, flag the unresolved risk and withhold clearance. A missing shortcut or a later client rollout alone needn't block a safe release.
- When scope allows, record changes to platform coverage and lasting exceptions in the project's `PRODUCT.md` or equivalent. Correct affected claims and guidance or flag the needed edits. Distinguish what's live from what was implemented, tested, or deferred.
- For each gap, give the next action, acceptance check, and responsible owner or role. Mark unconfirmed ownership explicitly. Follow project rules for issue tracking. Search for an existing issue before filing, reuse a match, and create or update issues only when authorized. Otherwise leave the follow-up in the handoff.
- Summarize the result in the existing PR or handoff. Include evidence by surface, what was simulated or untested, any blockers, and remaining gaps with owners. Keep unrelated platforms out of the report.
