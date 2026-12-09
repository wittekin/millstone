# Codex CLI (`codex`)

[Codex CLI](https://github.com/openai/codex) is OpenAI's agentic coding CLI.

## ChatGPT Desktop

Sign in to the ChatGPT desktop app and choose **Codex**. Open your repository as a local project, then run Millstone from its terminal or ask Codex to run it there. For an account with Codex access, the app's ChatGPT sign-in provides model access through the bundled CLI. [ChatGPT Desktop setup](https://learn.chatgpt.com/docs/quickstart) · [Codex authentication](https://learn.chatgpt.com/docs/auth)

Millstone can use the Codex executable exposed by the app, the standard macOS app bundle, or the Microsoft Store installation on Windows. To choose a specific executable, set `MILLSTONE_CODEX_EXECUTABLE` to its full path. With WSL, use the Linux CLI in the distribution where Millstone runs. [Windows and WSL setup](https://learn.chatgpt.com/docs/app/windows)

```bash
millstone --cli codex --task "Add input validation" --dry-run
```

## Standalone Codex CLI

Install Codex for your OS, then run `codex login` to sign in with your ChatGPT account. Use `codex login status` to check the account connection. API-key sign-in is also available for separately billed OpenAI Platform usage. [Codex CLI setup](https://learn.chatgpt.com/docs/codex/cli) · [Authentication options](https://learn.chatgpt.com/docs/auth)

## Configure in millstone

```toml
cli = "codex"
```

Or target a specific role — for example, using Codex only as the reviewer:

```toml
cli          = "claude"
cli_reviewer = "codex"
```

You can also opt into `--yolo` from the CLI when needed:

```bash
millstone --cli codex --codex-yolo
```

## Notes

- Millstone uses Codex's headless JSON event stream and sends prompts over stdin, including when resuming a session.
- Builder runs request the `workspace-write` sandbox. Millstone commits the approved changes itself, so Codex can work with Git metadata protected. `codex_yolo` opts into bypassing Codex approvals and sandboxing and delegates the commit to Codex.
- Structured review and sanity checks use `--output-schema` with a schema file in `.millstone/`. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

## Further reading

- [Codex CLI repository](https://github.com/openai/codex)
- [Configuration reference](https://github.com/openai/codex/blob/main/docs/config.md)
- [MCP server setup](https://github.com/openai/codex/blob/main/docs/config.md)
