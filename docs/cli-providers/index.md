# CLI Providers

millstone delegates all agent work — building, reviewing, sanity-checking, analyzing — to an external coding CLI. Each supported CLI is a drop-in: install it, authenticate it, point millstone at it.

## Supported CLIs

| Provider | Key | Vendor | Guide |
|----------|-----|--------|-------|
| Claude Code | `claude` | Anthropic | [claude.md](claude.md) |
| Codex CLI / ChatGPT Desktop | `codex` | OpenAI | [Codex setup](codex.md) |
| Antigravity CLI (`agy`) | `antigravity` | Google | [Antigravity setup](antigravity.md) |
| Gemini CLI (existing enterprise and API-key access) | `gemini` | Google | [Gemini CLI setup](gemini.md) |
| OpenCode | `opencode` | Anomaly | [opencode.md](opencode.md) |

## Configuration

### Default CLI

Set the CLI used for all roles in `.millstone/config.toml`:

```toml
cli = "claude"   # default
```

Or pass it on the command line:

```bash
millstone --cli codex
```

### Per-role overrides

Different roles can use different CLIs. This is useful when one provider is better suited for review than build, or when you want to cross-check with a different model vendor:

```toml
cli          = "claude"    # default for any role not explicitly set
cli_builder  = "claude"    # implements tasks
cli_reviewer = "codex"     # reviews the builder's changes
cli_sanity   = "claude"    # sanity-checks builder and reviewer output
cli_analyzer = "antigravity"  # runs --analyze outer loop
```

Or via CLI flags:

```bash
millstone --cli claude --cli-reviewer codex
```

Available role keys: `cli_builder`, `cli_reviewer`, `cli_sanity`, `cli_analyzer`, `cli_release_eng`, `cli_sre`.

### Model selection

Use the model ID accepted by each role's CLI.

```bash
millstone --cli-builder antigravity --model-builder gemini-4-carbon-medium --cli-reviewer codex --model-reviewer gpt-6.2-sol
```

To save the pair for this repo, set these top-level keys in `.millstone/config.toml`.

```toml
cli_builder = "antigravity"
model_builder = "gemini-4-carbon-medium"
cli_reviewer = "codex"
model_reviewer = "gpt-6.2-sol"
```

Command-line values override the repo settings. Each role uses its CLI's default model when its model setting is omitted. On `--continue`, repeat the overrides or use the saved repo settings. Add `--dry-run --verbose-header` to see the selected providers and models.

### Reasoning effort

Set effort separately for each role. The following example uses top-level keys.

```toml
cli_builder = "antigravity"
effort_builder = "high"
cli_reviewer = "codex"
effort_reviewer = "xhigh"
cli_analyzer = "codex"
model_analyzer = "gpt-6.2-sol"
effort_analyzer = "medium"
```

Use `--model-analyzer` or `--effort-reviewer xhigh` to override a saved value for one
invocation. The effort flags also cover builder, analyzer, sanity, release-eng and
sre. Use underscores in config keys. Unset effort leaves the provider default
alone. Codex receives `model_reasoning_effort` and Antigravity receives
`--effort`. Other providers reject configured effort when the role runs.
Choose a level supported by the selected model.
