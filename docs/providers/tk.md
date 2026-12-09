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

`--plan` writes tickets to the same directory. Include Millstone's planning metadata as Markdown bullets in the ticket description. A native `## Acceptance Criteria` section is also supported.

This backend supports sequential execution. `--worktrees` and `--compact` require another tasklist backend.
