# tk tasklist provider

Use Millstone with the Markdown tickets from [wedow/ticket](https://github.com/wedow/ticket). Run `tk` normally to create and organize the same tickets Millstone sees.

## Configuration

Add this to the top level of `.millstone/config.toml`:

```toml
tasklist_provider = "tk"
```

Millstone reads `.tickets/` at the repository root by default. It also honors `TICKETS_DIR` or an explicit directory:

```toml
[tasklist_provider_options]
tickets_dir = ".tickets"

[tasklist_filter]
labels = ["millstone"]
```

The filter matches tk tags and also accepts `assignees`. Dependencies are resolved across the entire ticket directory, including tickets outside the filter.

## Running tasks

Try `millstone --dry-run` to see ready, blocked, and closed ticket counts. Sequential execution chooses the highest-priority ready ticket, using the ticket ID to break ties. Dependencies must be closed before Millstone selects a ticket. Once review and any configured pre-commit eval gate approve the work, Millstone sets the selected ticket to `closed` and includes changes to tracked tickets in the task commit.


## Plan approval

For native tk and Markdown backlogs, Millstone gives each planner and reviewer
a disposable snapshot of tracked source files. The agent returns a proposal in
JSON. Millstone validates it and writes candidates under
`.millstone/plans/<run>/<revision>/`. Codex, Claude and Antigravity support
this read-only planning workflow. Custom prompts should retain the provider
instruction placeholders. Keep your own notes under `.millstone/context/`.

With `approve_plans = true`, inspect the candidate files and `operators.json`
at the path printed by the CLI. Use `millstone --continue` to publish the
reviewed content. A changed draft or conflicting ID stops publication.
After an interruption, resume the same checkpoint. A partial tk publication
blocks Millstone selection until the batch finishes. External tk readers can
see files individually during publication. Keep other writers idle while
publishing. The `--deliver` shortcut and `--no-approve` skip human plan review.

A human action that must precede work appears in the operator checklist.
Run `millstone --status` to see the pending checks. Once verified, run
`millstone --confirm-prerequisite <ID>`, then resume. Plan approval alone
does not acknowledge these checks. Millstone enforces them locally, so bare
`tk ready` cannot report them. Post-release device checks never block builders.
