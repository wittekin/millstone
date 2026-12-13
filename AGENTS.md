# AGENTS.md

If this document is incorrect, fix it. Ensure documentation remains accurate.

## Project Overview

millstone is a Python CLI tool that wraps agentic coding tools (like Claude Code) in a deterministic builder-reviewer workflow. It orchestrates LLM calls to implement tasks from a tasklist, with sanity checks, code review, and automatic commits.

**Key capability**: The system can self-direct through outer loops that discover opportunities, design solutions, and generate tasks - enabling autonomous improvement cycles.

Canonical ontology (roles/artifacts/providers/profiles) for generalized loops:
- `docs/architecture/ontology.md`
- `docs/architecture/scope.md` (task classes, capability tiers, safety boundaries)

## Commands

```bash
# Install in development mode using the lockfile
uv sync --locked --extra dev
# Git hooks require Python 3.11+ and an active development environment
pre-commit install --hook-type pre-commit --hook-type pre-push

# Audit all locked dependencies (uv 0.13.9+)
uv audit --locked

# Run tests
pytest

# Run a single test
pytest tests/test_orchestrator.py::test_function_name -v

# Run tests with coverage
pytest --cov=. --cov-report=term-missing

# Run the local pre-push CI subset
python -m millstone.devtools.local_ci

# Run the orchestrator (requires at least one supported CLI installed:
# claude, codex, agy, gemini, or opencode)
millstone                           # Process tasks from .millstone/tasklist.md
millstone --task "description"      # Single direct task
millstone --migrate-tasklist backlog.md  # Convert a local backlog to tasklist format
millstone --deliver "objective"     # Design -> plan -> execute (skip analyze)
millstone --allow-tasklist-fix      # Repair selected task after reviewer confirms it is impossible
millstone --dry-run                 # Preview prompts without invoking agent
millstone --cli codex               # Use Codex CLI instead of Claude

# Outer loop commands
millstone --eval                    # Run tests, capture results to .millstone/evals/
millstone --eval-compare            # Compare two most recent eval runs
millstone --analyze                 # Scan codebase for improvement opportunities
millstone --design "opportunity"    # Create design doc for an opportunity
millstone --plan .millstone/designs/foo.md  # Break design into tasklist tasks
millstone --analyze --through plan  # Analyze -> design -> plan, then stop
millstone --design "objective" --through execute  # Design -> plan -> execute
millstone --cycle                   # Full autonomous loop with triage (pending tasks, roadmap, or fresh analysis)
```

## Practical Note

If you reply back to the user, you are handing control back to them which means you'll lose control until they respond. Do NOT reply to the user until your objectives are complete or you're hard blocked. For example, don't send the user a message like "Continuing on with millstone -n 1 ..." because you won't be able to continue after sending it.

### Inner Loop (Task Execution)

```
Builder → Mechanical checks → Implementation sanity (advisory) → Optional project verification → Reviewer → Commit if approved
```

1. Builder agent implements task from tasklist or --task
2. Mechanical checks (LoC threshold, sensitive files)
3. Implementation sanity check reads the pinned task and bounded candidate evidence. Any flag goes to the reviewer.
4. Millstone runs any configured project verification command and gives the reviewer its result. A failed check blocks approval. Revision feedback includes the result for the next builder pass.
5. A review that fails to parse triggers an advisory sanity check on the same excerpt sent to the builder. Approval requires a valid structured verdict.
6. Ask the builder to draft a commit message from the approved diff. Millstone stages the approved content and verifies the resulting Git commit.
7. If reviewer returns `TASK_IMPOSSIBLE`: stop early with a recommended tasklist fix by default; with `--allow-tasklist-fix`, let the builder repair the selected tasklist entry and corresponding code in the next cycle through the active tasklist provider

### Outer Loops (Self-Direction)

```
Analyze → Design → Plan → [Inner Loop]
```

1. **Analyze** (`run_analyze()`): Agent verifies repository leads against the current checkout and writes supported opportunities through the active provider. An explicit `NO_OPPORTUNITIES` result finishes the run without selecting an earlier opportunity. Cycle selection uses priority first and ROI within a tier.
2. **Design** (`run_design()`): Agent scopes the implementation and writes it through the active provider. The default file path is `.millstone/designs/<slug>.md`. Linked designs keep the selected opportunity and its evidence through review and resume.
3. **Plan** (`run_plan()`): For Markdown and tk, the planner proposes structured tasks in a disposable source snapshot. Millstone writes private candidates and an operator checklist. Mechanical validation and reviewer approval precede publication. With approve_plans enabled, inspect the candidate path and use `--continue` to publish. Execution and resume use the approved task IDs. Confirm verified operator prerequisites separately with `--confirm-prerequisite ID`.
4. **Eval** (`run_eval()`): Run tests, capture results → `.millstone/evals/<timestamp>.json`
5. **Cycle** (`run_cycle()`): Resolves a pipeline from pending tasks, roadmap goals, or fresh analysis, then chains forward with approval gates

### Key Methods

**Inner loop**:
- `run()` - Main entry point, handles --continue and task loop
- `run_single_task()` - One task through build-review cycle
- `mechanical_checks()` - LoC threshold, sensitive file detection
- `sanity_check_impl()` / `sanity_check_review()` - Advisory checks on implementation evidence and fallback review feedback
- `_commit_reviewed_changes()` - Drafts a message and verifies the commit parent and tree

**Outer loops**:
- `run_eval()` - Run tests, store JSON results
- `compare_evals()` - Diff two eval results, detect regressions
- `run_analyze()` - Invoke analysis agent, persist opportunities via configured provider (default file: `.millstone/opportunities.md`)
- `run_design()` - Invoke design agent, create design doc
- `review_design()` - Review design for completeness
- `run_plan()` - Generate and review tasks, then return the approved task IDs
- `run_cycle()` - Legacy cycle entry point; CLI outer-loop chaining now goes through the pipeline executor

**State management**:
- `save_state()` / `load_state()` - State persistence for --continue

## Prompts

Built-in templates are in `src/millstone/prompts/` with `{{PLACEHOLDER}}` substitution and loaded via `load_prompt()`. A custom prompt directory can be supplied with `--prompts-dir`.

| Prompt | Purpose |
|--------|---------|
| `tasklist_prompt.md` | Builder: implement one task from tasklist |
| `task_prompt.md` | Builder: implement direct --task |
| `review_prompt.md` | Reviewer: evaluate changes |
| `sanity_check_impl.md` | Flag discrepancies between the pinned task and candidate changes |
| `sanity_check_review.md` | Assess fallback feedback after a review fails to parse |
| `commit_prompt.md` | Builder: draft a message for the approved changes |
| `analyze_prompt.md` | Analysis agent: find opportunities |
| `design_prompt.md` | Design agent: create implementation spec |
| `review_design_prompt.md` | Review design for completeness |
| `plan_prompt.md` | Planning agent: break design into tasks |
| `analyze_review_prompt.md` | Reviewer: evaluate opportunities quality |
| `analyze_fix_prompt.md` | Analyzer: revise opportunities from feedback |
| `design_fix_prompt.md` | Designer: revise design from feedback |
| `plan_review_prompt.md` | Reviewer: evaluate generated plan/tasks |
| `plan_fix_prompt.md` | Planner: revise tasks from feedback |
| `compact_tasklist.md` | Compact completed tasks |

Custom `commit_prompt.md` templates supplied with `--prompts-dir` should request only
a commit message in plain text. Use `{{APPROVED_CHANGE}}` to position the approved
diff. Millstone appends the diff when the placeholder is absent and adds the
generated footer to the verified commit.

## Work Directory

`.millstone/` in target repo contains:
- `plans/` - Candidate revisions, operator checklists and publication receipts
- `prerequisites/` - Operator checks and confirmations
- `runs/` - Timestamped logs of each run
- `evals/` - JSON eval results for trend analysis
- `cycles/` - Logs of autonomous cycle decisions
- `tasks/` - Per-task metrics used by eval summary/trend views
- `metrics/` - Review metrics (for `--metrics-report`)
- `research/` - Outputs from `--research` runs
- `locks/` - Lock files used in worktree/parallel execution
- `worktrees/` - Worktree roots in parallel mode
- `state.json` - Saved state for --continue recovery
- `config.toml` - Per-repo configuration
- `policy.toml` - Policy overrides (limits/sensitive/dangerous/tasklist/eval)
- `project.toml` - Project-specific command overrides (tests/lint/typing/etc.)
- `STOP.md` - Legacy external flag file consumed by the sanity checks

## Configuration

Defaults in `DEFAULT_CONFIG` dict, overridden by `.millstone/config.toml`, then CLI args.

Key config options:
- `max_cycles`, `loc_threshold`, `tasklist`, `roadmap`, `max_tasks`
- `required_approvals`, `allow_tasklist_fix`
- `eval_on_commit` - Run tests after each commit
- `eval_scripts` - Custom scripts to run during eval
- `verification_command`, `verification_timeout` - Optional trusted host command as an argument array and timeout in seconds (default 600) before code review
- `approve_opportunities`, `approve_designs`, `approve_plans` - Human-in-loop gates
- `review_designs` - Auto-review designs before planning
- `cli` - Default CLI provider (`claude`, `codex`, `antigravity`, `gemini`, or `opencode`)
- `cli_builder`, `cli_reviewer`, `cli_sanity`, `cli_analyzer`, `cli_release_eng`, `cli_sre` - Per-role CLI overrides
- `model_builder`, `model_reviewer`, `model_analyzer` - Per-role model IDs
- `effort_builder`, `effort_reviewer`, `effort_sanity`, `effort_analyzer`, `effort_release_eng`, `effort_sre` - Optional Codex or Antigravity reasoning effort
- `codex_yolo` - Opt in to passing `--yolo` to the Codex CLI provider
- `opportunity_provider`, `design_provider`, `tasklist_provider` - Artifact backend selection, including `tk` for native local tickets
- `parallel_*` keys - Worktree/parallel execution controls
- `profile` - Active role/profile registry mapping for loop contracts

## Scoping remote backlogs

For a shared backlog in GitHub Issues, Linear, or Jira, connect the tracker's MCP server
to the coding agent and select the `mcp` backend in `.millstone/config.toml`.
The MCP tasklist provider supports label and project filters.

```toml
tasklist_provider = "mcp"

[tasklist_provider_options]
mcp_server = "linear"

[tasklist_filter]
labels = ["sprint-1"]
```

For local work, use the default Markdown checklist or select `tk` or `beads` for a
dependency-aware ticket queue. See `docs/providers/mcp.md`, `docs/providers/tk.md`, and
`docs/providers/beads.md` for setup.

## Testing

Tests are in `tests/` using pytest. Key fixtures in `conftest.py`:
- `temp_repo` - Creates temporary git repo with tasklist
- `mock_claude` - Patches subprocess.run for claude CLI

Integration tests use composable mock factories for response handling.

## Self-Hosting

This project uses itself for development. To run the full autonomous cycle:

```bash
# With human approval gates (default, recommended)
millstone --cycle

# Fully autonomous (use with caution)
millstone --cycle --no-approve
```

## Release and Publishing Workflows

Standard GitHub Actions workflows in this repo:

- `ci.yml` — cross-platform test matrix, coverage artifact, and package build check
- `quality.yml` — lint + dead-code checks, plus advisory format/type checks
- `docs.yml` — MkDocs build on PR; deploy to GitHub Pages on `main`
- `release.yml` — build artifacts, create GitHub Release, publish to PyPI on tag push (`v*`)
- `security.yml` — vulnerability audit of `uv.lock`, including optional extras (`uv audit --locked`)
- `codeql.yml` — static security analysis
- `dependency-review.yml` — PR dependency risk review
- `maintenance.yml` — scheduled weekly matrix tests + security audit + dependency health checks

One-time repository setup requirements:

- Enable GitHub Pages with source set to **GitHub Actions**.
- Configure PyPI trusted publishing for project `millstone`:
  - Owner: `wittekin`
  - Repository: `millstone`
  - Workflow: `release.yml`
  - Environment: `pypi`

Tag-based release flow:

```bash
# 1) Update version/changelog and merge to main
git push origin main

# 2) Create annotated release tag
git tag -a vX.Y.Z -m "Release vX.Y.Z"

# 3) Push tag to trigger release + PyPI publish
git push origin vX.Y.Z
```

Post-release verification:

- Confirm `Release` workflow succeeded.
- Confirm GitHub Release exists with wheel/sdist artifacts attached.
- Confirm package is visible on PyPI.

For automated local preparation, `millstone --prepare-release` requires a clean
`CHANGELOG.md` and preserves its existing entries. If `pyproject.toml` declares a
static project version, commit that version before preparing the release. The
command commits only the validated changelog update and creates a local tag on
that commit. It exits with an error if the tag cannot be created.
