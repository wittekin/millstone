# Changelog

All notable changes to this project are documented in this file.

The format is based on Keep a Changelog and this project follows Semantic Versioning.

## [Unreleased]

## [0.6.36] - 2026-12-12

### Added

- Configure `verification_command` and `verification_timeout` to run a trusted host command before each code review. Failed checks block approval. Reviewers and builders revising a rejected change receive the result and output tail, including on resume.

### Fixed

- Preserve the failure summary and exit code when Windows redirects output to a legacy encoding.
- Keep inline task context separate from explicit `<!-- context: path -->` file references in tk and Markdown backlogs.

## [0.6.35] - 2026-12-12

### Fixed

- Warn when a design header is missing its closing `---` and treat the design as unreviewed until the header is repaired.
- Read and update status only in the leading design header. Examples and horizontal rules in the body cannot grant approval or cause example text to be rewritten.

## [0.6.34] - 2026-12-12

### Changed

- Keep tk and Markdown plan drafts private until required approvals pass. Validate proposed tasks before writing tickets and resume interrupted publication without replacing unrelated work.
- Run local planning and review in disposable source snapshots. This requires Codex, Claude or Antigravity. Custom local planning prompts should retain the provider instructions for structured proposals.
- Separate builder tasks from operator prerequisites and post-release checks. Inspect pending checks with `--status` and acknowledge a verified prerequisite with `--confirm-prerequisite <ID>`.

### Added

- Select an analyzer model and configure reasoning effort by role for Codex and Antigravity.

### Fixed

- Return invalid ticket statuses to the planner for correction. Preserve recognized dated design approvals and warn on ambiguous status values.
- Report the active tk queue and its task counts, handle legacy Windows output encodings and keep routine startup changes out of tracked `.gitignore` files.

## [0.6.33] - 2026-12-12

### Changed

- Plan only the design's current scope. Give plan reviewers and revision agents the proposed task records, including provider dependencies.
- Keep execution and resume within the approved task IDs, including provider-assigned IDs after staged tasks are published.

### Fixed

- Roll back mechanically invalid plans and require removal of reviewer-identified deferred tasks before approval.
- Request plan review scores on a 0–10 scale and display out-of-range scores as unavailable.

## [0.6.32] - 2026-12-11

### Changed

- Ask designers to keep related acceptance cases together and develop only the first useful milestone when work can ship separately. Ask reviewers to flag material issues in the current milestone.
- Carry the selected opportunity and its evidence through design, review, revision, and resume. Check that a draft retains its design ID and links to the selected opportunity. Direct objectives leave the opportunity reference blank.

## [0.6.31] - 2026-12-11

### Changed

- Show the source revision and availability of automated analysis signals. Carry reported issues and rollback context through review and revision.
- Select opportunities by priority tier, then ROI. An explicit zero-finding outcome finishes analysis without selecting an earlier opportunity.

## [0.6.30] - 2026-12-11

### Changed

- Ask the commit agent to draft a message from the pinned task and approved diff. Millstone stages the reviewed content and verifies the resulting commit's parent and tree.
- Keep unrelated files that appear after review out of the commit and fail when the expected commit is missing.

Custom `commit_prompt.md` templates should now return a plain-text commit message. Millstone handles staging, committing, and the generated footer.

## [0.6.29] - 2026-12-11

### Changed

- Give the implementation sanity check the pinned task and its acceptance criteria so it can flag concrete discrepancies for the reviewer.
- Give the fallback review sanity check and the builder the same feedback excerpt and mark truncated excerpts. Clarify that sanity flags are advisory and approval requires a structured review verdict.

## [0.6.28] - 2026-12-11

### Changed

- Ask builders to verify the final diff after updating task status and to check saved review findings against the current checkout before applying them.
- Give reviewers the verification instructions before the candidate diff and require evidence for material requirements and scope findings.

## [0.6.27] - 2026-12-11

### Fixed

- Give the builder, reviewer, and revision prompts the same pinned task ID and acceptance criteria. An empty criteria list stays empty even when the backlog order changes.
- Present the candidate diff and its base before the builder's report. Resume pending review revisions by task ID and reject stale task records.
- Validate tasklist completion against the pinned ID so a reordered backlog cannot redirect the checkoff.

## [0.6.26] - 2026-12-11

### Fixed

- Require an explicit structured reviewer verdict before approving changes or advancing a planning stage. Reject malformed, ambiguous, or failed reviewer responses.
- Preserve pending tasks, their metadata, and their section and group assignments during tasklist compaction. Restore the original file if the rewrite fails validation or is interrupted.
- Validate release proposals before updating the changelog. Preserve release history, create the local tag on the commit containing the validated update, and report commit and tag failures.

## [0.6.25] - 2026-12-10

### Fixed
- Report explicit Claude Code agent errors, including usage limits and their reset times. Stop the current loop without treating those errors as empty responses or spending reviewer calls on them.
- Preserve pending reviewer feedback when an agent fails during a revision.

## [0.6.24] - 2026-12-10

### Fixed
- Preserve reviewer-confirmed task repair across `--continue`, including the latest revision feedback. Repair still requires `--allow-tasklist-fix`.
- Mark an approved Markdown task repair complete in the same step that applies it, so the next task can start without repeating the repaired one.

## [0.6.23] - 2026-12-10

### Fixed
- Report unfinished Markdown and tk tasks after a halt or batch limit using the backlog itself.

## [0.6.22] - 2026-12-10

### Fixed
- Preserve reviewer feedback when a task exhausts its review cycles. Resume revisions with `--continue` and rerun mechanical checks before approval.

## [0.6.21] - 2026-12-10

### Fixed
- Include structured reviewer findings in revision prompts, preserving exact defects and reproduction steps when they are absent from the review prose.

## [0.6.20] - 2026-12-10

### Fixed
- Reopen a Markdown task provisionally checked off by the builder if review or completion fails, preserving the working changes and other tasklist entries.

## [0.6.19] - 2026-12-10

### Fixed
- Use the configured reviewer CLI and model to review proposed plans.

## [0.6.18] - 2026-12-10

### Fixed
- Preserve a rejected design and its reviewer feedback across `--continue`. Re-review a draft that changed after the saved feedback.
- Resume the next pipeline stage after a checkpoint and enter task execution without replaying the outer checkpoint.
- Allow a design from a raw objective to omit an opportunity reference while validating any reference it supplies.

## [0.6.17] - 2026-12-09

### Fixed
- Write run logs, full agent responses, and diff logs as UTF-8 on Windows.
- Use UTF-8 for agent output, Git output used in reviews, and Markdown artifacts passed between design, planning, and implementation.

## [0.6.16] - 2026-12-09

### Fixed
- Send Claude Code prompts over stdin so long design revisions and reviews work on Windows.

## [0.6.15] - 2026-12-09

### Added
- Select builder and reviewer models independently with `--model-builder` and `--model-reviewer`.

## [0.6.14] - 2026-12-09

### Added
- Support Antigravity CLI for coding and review, and discover the Codex CLI bundled with ChatGPT Desktop.

### Changed
- Lead the README with supported coding agents, ticket systems, and workflows.

### Fixed
- Read structured results from current Claude Code and retain separate Claude Code, Codex, and Antigravity sessions for the builder and reviewer.
- Let Codex builders edit within the workspace sandbox and have Millstone commit after approval.

## [0.6.13] - 2026-12-09

### Added
- Use native tk tickets as the tasklist for sequential execution and planning.

## [0.6.12] - 2026-12-09

### Security
- Reject unreadable or invalid repository policy files. Install the TOML parser needed to enforce repository policies on Python 3.10.
- Refresh vulnerable locked dependencies and audit all extras in CI. Remove Requests from the runtime install and keep it in the test extra for the Linear smoke tests.
- Require setuptools 84.1.0 or later for source builds.
- Keep evidence records for the same task from overwriting each other when they share a timestamp.

### Fixed
- Keep redirected CLI help readable on Windows.
- Scan TODO comments with Git and respect repository ignore rules.
- Reject parallel worktree execution on Windows before starting workers. Worktree previews remain available.

## [0.6.11] - 2026-04-26

### Fixed
- Non-MCP remote tasklist providers (notably the new `beads` backend, but also any future provider that is neither file- nor MCP-backed) are no longer silently routed through the local-file code path. Three orchestrator branches that special-cased `MCPTasklistProvider` now invert the dispatch — `FileTasklistProvider` is the only special case, and every other provider is routed to its own methods:
  - `has_remaining_tasks()` no longer reports "NO MORE TASKS" when a remote backend has open work (`bd ready` showed open tasks while millstone exited with 0 tasks executed).
  - `preflight_checks()` no longer requires a local `.millstone/tasklist.md` stub for remote backends — beads/jira/etc. source tasks from their backend.
  - Task selection now prefers `provider.list_ready_tasks()` for providers that implement `ReadyAwareTasklistProvider` (beads), so the orchestrator can no longer pick a blocked task and ship it to the builder. Falls back to status-filtered `list_tasks()` for providers without ready-aware capability.
- `BeadsTasklistProvider` / `BeadsOpportunityProvider` docstring config example now shows the correct flat top-level TOML keys instead of an erroneous `[millstone]` table — `load_config()` reads from the top level only, so the previous example was silently ignored.

## [0.6.10] - 2026-04-25

### Added
- New `beads` artifact provider backed by the [beads](https://github.com/gastownhall/beads) graph issue tracker. Implements both `TasklistProvider` and `OpportunityProvider` via direct subprocess calls to the `bd` CLI — no LLM/MCP round-trip required. Configure via `tasklist_provider = "beads"` / `opportunity_provider = "beads"` in `.millstone/config.toml`. Supports label-based scoping (default `millstone-task` / `millstone-opportunity`) so tasks and opportunities coexist in one beads repo.
- Tasks appended through the beads provider with an `opportunity_ref` set are automatically linked to their source opportunity via `bd dep add ... --type discovered-from`, preserving the build-from-opportunity relationship in the beads dependency graph.
- New optional capability protocols `ReadyAwareTasklistProvider` (exposes `list_ready_tasks()` for backends with native dependency tracking) and `DependencyLinker` (exposes typed `link(from_id, to_id, kind)` for cross-artifact links). Both are `@runtime_checkable` and consumed via feature detection — providers without the capability remain fully supported through the base contracts.
- New `DependencyKind` enum (`blocks`, `related`, `parent-child`, `discovered-from`) with values matching the beads CLI dependency-type vocabulary.

## [0.6.9] - 2026-04-14

### Fixed
- Codex structured-output resume commands now keep `--output-schema` ahead of the positional follow-up prompt, preventing Codex from misparsing schema-backed reviewer and sanity runs on resumed sessions.
- Added regression coverage to lock down Codex structured-output command shapes for both resumed sessions and sanity-role executions.

## [0.6.8] - 2026-04-14

### Changed
- Codex CLI provider no longer passes `--yolo` by default. Users can now opt in explicitly with `--codex-yolo` or `codex_yolo = true` in `.millstone/config.toml`, and that setting is forwarded through parallel/worktree workers.

## [0.6.7] - 2026-04-08

### Fixed
- `cleanup()` no longer deletes user-created files in `.millstone/`. Previously it removed everything except a hardcoded allowlist, silently destroying `policy.toml`, `project.toml`, and any user files. Now it only removes known transient files (`STOP.md`).

## [0.6.6] - 2026-04-07

### Added
- Dangerous pattern policy is now configurable per-pattern. Each pattern can specify `action = "block"` (halt the run) or `action = "flag"` (pass to reviewer as advisory context). A default action can be set for all patterns, with per-pattern overrides.
- Dangerous pattern flags (action=flag) are merged with sanity check flags and injected into the reviewer prompt.
- Backward compatible: legacy `block = true/false` config maps to `action = "block"/"flag"`.

## [0.6.5] - 2026-04-06

### Changed
- Sanity checks are now advisory instead of blocking. Implementation sanity flags are injected into the reviewer prompt as context rather than halting the session. Review sanity flags for unparseable reviews are surfaced in builder feedback and treated as REQUEST_CHANGES.

## [0.6.4] - 2026-04-02

### Fixed
- MCP-backed task completion finalization now only performs a direct provider-side status update when the active profile permits `C2_remote_bounded` transactional effects, avoiding false task failures under the default `C1_local_write` profile while preserving explicit remote close-out for C2-capable runs.
- Corrected MCP provider documentation to reflect the actual default profile behavior for direct provider-side remote writes.

## [0.6.3] - 2026-04-02

### Fixed
- Single-task scope validation now accepts compacted tasklists that move the selected completed item into the `Completed` summary section, avoiding false scope violations after compaction.
- Inner-loop `--continue` now preserves selected-task identity so resumed builder/reviewer work cannot drift to a different task after a mid-task halt.
- Successful MCP-backed task runs now explicitly mark the selected remote task done after commit, instead of relying only on the builder prompt to do it.
- Automatic compaction on tracked tasklists now finalizes its own tasklist rewrite immediately, preventing compaction-only changes from leaking into the next task's diff, review, or commit.

## [0.6.2] - 2026-03-31

### Fixed
- OpenCode provider no longer forces a nonexistent default model (`opencode/trinity-large-preview-free`); it now defers to opencode's configured default unless overridden via `--model` or config.

## [0.6.1] - 2026-03-31

### Fixed
- Task re-selection bug: freeze task identity at the start of each task run so that marking a task complete mid-cycle no longer shifts the orchestrator's scope to the next unchecked task during review/fix loops.

## [0.6.0] - 2026-03-29

### Added
- `--required-approvals N` flag and `required_approvals` config option: require N independent reviewer approvals per task before committing. Each reviewer gets a fresh session and up to `--max-cycles` fix loops; the builder retains context across all rounds.

### Changed
- Reviewer now retains session context across fix cycles within a task (previously reset every cycle in the default `new_each_task` mode). Sessions are still reset between tasks.

## [0.5.9] - 2026-03-29

### Added
- Elapsed-time reporting on agent calls: each builder, reviewer, and sanity check call now prints a "done (Xm Ys)" line on completion, with a heartbeat every 60 seconds during long-running calls.
- Resume hint (`Resume with: millstone --continue`) printed on all halt paths — STOP.md, sanity failures, task failures, and CLI errors.
- Run summary printed at exit showing tasks completed/failed/remaining and total elapsed time.
- Enriched task-completion line showing cycle count, reviewer findings, lines changed, and elapsed time.
- Actionable CLI error guidance: common failure patterns (OOM, rate limit, auth, timeout) now include a one-line suggestion and resume command.
- Compact 2-line startup header enabled by default; full header available via `--verbose-header` or `verbose_header = true` in config.

## [0.5.8] - 2026-03-28

### Changed
- LoC gating now treats `0` as disabled across task execution and merge safety checks, and the default `loc_threshold` is now `0`.

### Fixed
- Startup auto-compaction now skips dirty working trees on fresh runs, avoiding tasklist rewrites after a crash or interrupted task until the operator resumes cleanly.

## [0.5.7] - 2026-03-28

### Fixed
- Builder no longer silently drops unchecked tasks when rewriting `.millstone/tasklist.md`. The builder prompt now explicitly forbids modifying, reorganizing, or removing other task text.
- Added inter-task compaction: the orchestrator compacts completed tasks between cycles when the threshold is met, reducing file verbosity that motivated builders to reorganize.

## [0.5.6] - 2026-03-28

### Added
- Added stdin-safe decision gates for high-risk tasks, eval-regression prompt mode, and critical effect approvals, with explicit resume flags `--approve-high-risk` and `--approve-effects`.

### Changed
- `--continue` now re-surfaces saved decision gates deterministically and resolves them only through explicit approval or eval-regression policy flags.
- Updated the README and operator docs to document decision-gate resumes and the new exit-code contract.

## [0.5.5] - 2026-03-28

### Added
- Added `--on-eval-regression=prompt|rollback|ignore` so supervising automation can choose a deterministic post-eval policy without relying on interactive stdin prompts.

### Fixed
- `--no-approve` now reaches inner-loop high-risk approvals and effect approval hooks instead of only disabling the outer analyze/design/plan gates.
- Kept `--auto-rollback` as a compatibility alias while routing eval regression handling through the new explicit policy model.

## [0.5.4] - 2026-03-28

### Fixed
- Scope local tasklist `-n 1` runs more tightly by carrying the selected task line into builder, reviewer, and fix-cycle prompts.
- Guide reviewers to narrow later-task spillover instead of only rejecting it, so follow-up cycles stay focused on the selected task.
- Fix Codecov coverage upload configuration by enabling branch coverage, supplying the Codecov token, and failing CI on upload errors.

### Changed
- Strengthened planning prompts so generated tasks are explicitly single-concern, low-fanout, fully specified at their boundaries, and independently verifiable.

## [0.5.3] - 2026-03-27

### Fixed
- Preserve explicit `--max-cycles` and configured `max_cycles` values when risk settings are applied, so the inner builder-reviewer loop honors the requested cycle budget.
- Treat `roadmap` as a first-class configured artifact alongside `tasklist`, including config loading, cleanup preservation for `.millstone/roadmap.md`, and CLI/config parity.
- Keep no-code verification test harnesses aligned with the current prompt contracts so read-only task coverage stays stable.

### Changed
- Simplified built-in prompts to be shorter, more general-purpose, and less role-specific.
- Shifted prompt emphasis toward correctness, completeness, verification quality, and concrete output contracts, leaving repo-specific guidance to `AGENTS.md`, user input, and local context.

## [0.5.2] - 2026-03-20

### Fixed
- Fixed plan review context for provider-backed tasklists so planning review sees the correct task provider state.

## [0.5.1] - 2026-03-14

### Fixed
- MCP sync now raises on missing staging files instead of silently skipping (previously lost pending writes).
- MCP sync now raises on corrupt staging files that parse to zero items instead of silently archiving them.
- `run_eval()` internal commands (pytest fallback, python/pytest mode paths) now use `shell=False` with argument lists.
- `git()` helpers in inner loop and eval manager now raise on failed git operations instead of returning silent empty strings.
- `json.loads` calls in eval comparison, eval summary, and hard signal collection are now guarded against corrupt JSON with safe fallbacks.

### Added
- Unit tests for `summarize_diff()` and `progress()` in utils.py.
- Contract tests for MCP staging file corruption/missing edge cases.
- Unit tests for git helper error handling and JSON parse guards.

## [0.5.0] - 2026-03-14

### Added
- Introduced a composable outer-loop pipeline with typed handoff edges, checkpointed resume, and extensible stage registration.
- Added `--through` to chain `--analyze`, `--design`, or `--plan` forward through `design`, `plan`, or `execute`.
- Added batch outer-loop execution, injected artifact entry points, and pipeline-aware `--continue` resume support.

### Changed
- Replaced duplicated CLI outer-loop chaining logic with a single pipeline dispatcher.
- Preserved `--cycle` triage semantics and `--deliver` backlog protections while routing both through the new pipeline architecture.
- Updated user and maintainer docs to describe the pipeline-based outer loop and `--through` workflows.

## [0.4.2] - 2026-03-07

### Fixed
- Show MCP provider name and labels in startup header instead of local file path (#56).
- `--status` now shows live open task count from remote provider (#57).
- `--research` mode now closes remote tasks via MCP after completing research output (#58).
- `tasklist_prompt.md` now explicitly forbids builder from committing during implementation (#60).
- Orchestrator detects when builder commits early and uses committed diff for review (#60).

## [0.4.1] - 2026-03-07

### Added
- `--worktrees` support for MCP tasklist providers (GitHub Issues, Linear, Jira backends) (#46).

### Fixed
- Show provider info in `--dry-run` and `--status` with remote backends instead of missing file path (#44).
- Populate `{{COMPLETED_TASKS}}` with real content in `--prepare-release` instead of literal placeholder (#48).
- Exclude `build/` and `tests/` from mypy to eliminate false-positive duplicate-module errors in `--eval` (#50).
- Use exit code to determine lint error count in `--eval`, reporting correct `lint: 1.00 (errors=0)` on clean codebase (#51).
- Graceful error for `--split-task` with remote MCP providers instead of crashing (#53).

## [0.4.0] - 2026-03-07

### Added
- `--complete` flag to chain any outer-loop entry point through all remaining stages to implementation (#32).
- Generalized `--continue` to resume any interrupted outer-loop run (analyze/design/plan/cycle) (#32).
- Deferred MCP artifact writes: when `approve_*=True` with MCP backends, agent writes are staged locally until approval and synced on the next run (#38).

### Fixed
- Compact `list_tasks`/`list_designs` responses to avoid 80KB payload crashes with large MCP backends (#36).
- Plan validation for MCP-backed tasklists now uses `get_task()` instead of parsing title-only snapshots (#36).
- Replaced deprecated `datetime.utcnow()` calls with timezone-aware alternatives (#40).

## [0.3.5] - 2026-03-06

- Added `--deliver "OBJECTIVE"` for a discoverable design -> plan -> execute flow that skips analyze.
- Added `--migrate-tasklist PATH` to convert local backlog files into canonical tasklist format.
- Simplified Quick Start documentation around five common user entry points.
- Clarified Quick Start prerequisites: install/authenticate at least one supported coding agent CLI.
- Fixed documentation command references to the default `.millstone/tasklist.md` path.

## [0.3.4] - 2026-03-05

- Updated branding assets and README header rendering.
- Improved docs and release/badge wiring reliability.

## [0.3.3] - 2026-03-03

Initial public release.
