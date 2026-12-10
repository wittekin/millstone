# Claude Code (`claude`)

[Claude Code](https://code.claude.com) is Anthropic's agentic coding CLI. It is the default CLI provider in millstone.

## Install and sign in

Install the `claude` executable for your OS, then sign in using `claude auth login`. [Claude Code quickstart](https://code.claude.com/docs/en/quickstart)

## Claude Desktop

Open the Code tab, start a local session in your repository, and run Millstone from that session or its terminal. Millstone launches `claude` as a separate headless process. Install the CLI if `claude --version` is unavailable in that environment, or set `MILLSTONE_CLAUDE_EXECUTABLE` to the full path of your Claude Code executable. [Claude Code Desktop](https://code.claude.com/docs/en/desktop)

## Configure in millstone

```toml
cli = "claude"   # this is the default — no change needed
```

Or target a specific role:

```toml
cli_builder = "claude"
cli_reviewer = "codex"
```

## Notes

- Millstone invokes `claude -p --dangerously-skip-permissions` and sends the prompt over stdin. This runs Claude Code non-interactively, bypasses per-tool approval prompts, and supports prompts that exceed the OS command-line length limit.
- When millstone itself is running inside a Claude Code session, it strips the `CLAUDE_CODE_SSE_PORT` and related environment variables from the subprocess environment so the child agent runs independently rather than re-attaching to the parent session.
- Structured output (reviewer and sanity check roles) uses `--output-format json --json-schema <schema>`.

## Further reading

- [Claude Code docs](https://code.claude.com/docs)
- [MCP server setup](https://code.claude.com/docs/en/mcp)
