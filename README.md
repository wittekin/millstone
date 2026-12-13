# Millstone

Millstone runs coding agents in a build-and-review loop for your Git repository. A builder implements a task, a reviewer checks the changes, and Millstone sends feedback back to the builder for revisions. When review and the configured checks pass, Millstone commits the changes.

Coding agents produce dramatically better results when they plan before they code, and when their output is reviewed by a second agent, ideally from a different model provider. Millstone automates that loop, from planning through review.

## Will it work with my setup?

| What you need | What Millstone supports |
|---|---|
| **Coding agents** | Claude Code, Codex (standalone or bundled with ChatGPT Desktop), Google Antigravity, and OpenCode. Gemini CLI remains available for users with existing access. Use one agent for both roles or choose a different reviewer. [Agent setup](https://github.com/wittekin/millstone/blob/main/docs/cli-providers/index.md) |
| **Tasks and tickets** | A one-off prompt, a local Markdown checklist (the default backlog), native `tk` tickets, Beads issues, or a shared backlog in GitHub Issues, Linear, or Jira. Shared trackers use your coding agent's Model Context Protocol (MCP) connection. [Task source setup](#choose-a-task-source) |
| **Planning** | Design and plan before coding, stop after planning for human review, work through a roadmap, or discover improvements from the codebase. [Workflow examples](#choose-a-workflow) |
| **Checks and control** | Preview prompts without launching an agent, require reviewer approvals, run project evaluations, and resume at saved approval gates. [Scope and controls](https://github.com/wittekin/millstone/blob/main/docs/architecture/scope.md) |

## Try a one-off task

You'll need Python 3.10+, Git, and one supported coding agent CLI installed and authenticated for live runs. Run these commands from the Git repository you want to work on.

```bash
pipx install millstone
millstone --cli codex --task "Add input validation to the API client" --dry-run
```

The example selects Codex. Substitute `claude`, `antigravity`, or `opencode` for your CLI. Rerun without `--dry-run` to implement, review, and commit the task. You can set `cli = "codex"` in `.millstone/config.toml` to make that choice persistent. The default is Claude Code.

With **ChatGPT Desktop**, sign in to ChatGPT, switch to Codex, and run the same command from your local project's terminal. Millstone can use the bundled Codex CLI and the models available to your ChatGPT account. [Desktop setup](https://github.com/wittekin/millstone/blob/main/docs/cli-providers/codex.md#chatgpt-desktop)

## Choose a task source

For a backlog, choose a provider, then use `millstone -n 1` to process one task or `millstone` to process up to the configured task limit. Provider settings go in `.millstone/config.toml`.

### Native tk tickets

If you already use `tk`, add this top-level setting:

```toml
tasklist_provider = "tk"
```

Millstone reads the repo's `.tickets/` directory by default. It picks the highest-priority ready ticket, skips tickets with unfinished dependencies, and closes the selected ticket after approval. Run `millstone --dry-run` to check the ticket directory and see ready, blocked, and closed counts. The provider supports sequential execution. [tk setup](https://github.com/wittekin/millstone/blob/main/docs/providers/tk.md)

### Beads

Set `tasklist_provider = "beads"` in a Beads-initialized repo. Millstone uses the `bd` CLI to find ready issues. [Beads setup](https://github.com/wittekin/millstone/blob/main/docs/providers/beads.md)

### GitHub Issues, Linear, or Jira

Configure and authenticate your tracker's MCP server in your coding agent. Then tell Millstone the server name and optionally scope the backlog by label or project. This example uses a server named `linear`:

```toml
tasklist_provider = "mcp"

[tasklist_provider_options]
mcp_server = "linear"

[tasklist_filter]
labels = ["millstone"]
```

The coding agent reads the shared backlog through MCP. Direct updates from Millstone, such as closing a remote ticket after committing, require a profile that permits those writes. [MCP setup and permissions](https://github.com/wittekin/millstone/blob/main/docs/providers/mcp.md)

### Local Markdown checklist

The default `file` provider reads `.millstone/tasklist.md` and starts with the first unchecked item.

```markdown
- [ ] Add input validation to the API client
- [ ] Document API error responses
```

Use `millstone --migrate-tasklist backlog.md` to convert an existing local backlog into this checklist format.

Use `- Context: ...` for inline guidance such as paths, contracts and design references.
To include a file in the tasklist builder prompt, add a separate
`<!-- context: docs/example.md -->` annotation to the task.

## Run a project check before review

When an agent sandbox cannot run a required check, configure Millstone to run it
from the checkout after each builder pass that reaches code review. Add these
top-level keys to `.millstone/config.toml` in a trusted project.

```toml
verification_command = ["bash", ".millstone/remote-check.sh", "all"]
verification_timeout = 600
```

On Windows, if `bash` starts WSL and the check needs Git Bash, use
`"C:/Program Files/Git/bin/bash.exe"` as the first argument.

Millstone runs the argument list directly with the host user's permissions and
environment, outside both agent sandboxes. Use a trusted, noninteractive runner.
Keep credentials out of arguments and output. The command and the last 8 KiB of
combined stdout and stderr can appear in prompts, logs and saved feedback.
Remote checks must test the current working changes and return a nonzero exit code
if verification fails. In parallel mode the runner must be available in each worktree.

The reviewer gets the current result. When a revision is needed, the builder
gets that evidence with the feedback, including on `--continue`. Each revised
candidate gets a new check. A nonzero exit, launch error or timeout blocks
approval. If the check changes the candidate, Millstone stops before review.
This optional check is independent of the post-approval and post-commit evals.

## Choose a workflow

| I want to… | Command |
|---|---|
| Use a different reviewer for the next task | `millstone --cli claude --cli-reviewer codex -n 1` |
| Design, plan, and implement one objective | `millstone --deliver "Add retry logic to the API client"` (the file provider requires an empty pending checklist) |
| Draft a design and plan from an objective, then stop | `millstone --design "Add caching" --through plan` |
| Work through a roadmap of goals | `millstone --cycle --roadmap docs/roadmap.md` |
| Use the backlog, roadmap, or codebase analysis to find work | `millstone --cycle` |
| Run evaluations and compare results | `millstone --eval`, then `millstone --eval-compare` once you have two runs |
| Run independent checklist or MCP tasks in parallel on a POSIX system | `millstone --worktrees --concurrency 4` |

For Markdown and tk, Millstone stages plans in a private directory and prints its path.
With `approve_plans = true`, review the tasks and operator checklist before running
`millstone --continue`. Use `millstone --status` to see any outstanding operator
prerequisites. Record a verified action with `millstone --confirm-prerequisite ID`.

`--cycle` can pause for approval at planning stages. A saved decision gate tells you which flag to pass to `millstone --continue`. Millstone stores run logs and evaluation results under `.millstone/`.

[Documentation](https://wittekin.github.io/millstone/) · [Worktrees](https://github.com/wittekin/millstone/blob/main/docs/worktrees.md) · [Agent operator prompts](https://github.com/wittekin/millstone/blob/main/docs/prompts/index.md) · [Changelog](https://github.com/wittekin/millstone/blob/main/CHANGELOG.md) · [Contributing](https://github.com/wittekin/millstone/blob/main/CONTRIBUTING.md) · [License](https://github.com/wittekin/millstone/blob/main/LICENSE)

[![PyPI version](https://img.shields.io/pypi/v/millstone.svg?cacheSeconds=300)](https://pypi.org/project/millstone/)
[![CI](https://github.com/wittekin/millstone/actions/workflows/ci.yml/badge.svg)](https://github.com/wittekin/millstone/actions/workflows/ci.yml)
