# Antigravity CLI (`antigravity`)

Antigravity is Google's CLI for individual Google AI accounts. Follow Google's instructions to install `agy`, then run it interactively once to sign in. [Installation and setup](https://antigravity.google/docs/getting-started/)

From your repository, preview a task before running it.

```bash
millstone --cli antigravity --task "Add input validation" --dry-run
```

To make Antigravity the default, add this setting at the top level of `.millstone/config.toml`.

```toml
cli = "antigravity"
```

Use `--model-builder` with an Antigravity builder or `--model-reviewer` with an Antigravity reviewer. Run `agy models` to list the model IDs available to your account. If your shell cannot find an installation in a custom location, set `MILLSTONE_AGY_EXECUTABLE` to the full executable path.

Millstone sends prompts over stdin, reads structured review and sanity-check results, and resumes each conversation by ID during fix cycles. Antigravity applies its own headless permissions. Workspace edits and Git commands need permission for any roles that perform them. [Headless permissions](https://antigravity.google/docs/cli/headless/#permissions-in-headless-mode)

Existing `cli = "gemini"` configurations continue to select Gemini CLI. For Google AI consumer accounts, switch the default and any per-role overrides to `"antigravity"` after setting up `agy`. [Google's transition announcement](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/)
