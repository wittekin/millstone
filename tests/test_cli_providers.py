"""Tests for CLI provider abstraction."""

import json
from unittest.mock import MagicMock, patch

import pytest

from millstone.agent_providers import (
    PROVIDERS,
    AntigravityProvider,
    ClaudeProvider,
    CLIResult,
    CodexProvider,
    get_provider,
    list_providers,
)


@pytest.mark.parametrize("use_cli_flags", [True, False])
def test_per_role_models_reach_providers(temp_repo, monkeypatch, use_cli_flags):
    """Read per-role models through the CLI and apply the correct overrides on resume."""
    from millstone.runtime.orchestrator import Orchestrator, main

    configured_builder = "gemini-4-carbon-high"
    configured_reviewer = "gpt-6.1-sol"
    (temp_repo / ".millstone" / "config.toml").write_text(
        f'model_builder = "{configured_builder}"\nmodel_reviewer = "{configured_reviewer}"\n',
        encoding="utf-8",
    )
    argv = ["millstone", "--cli", "antigravity", "--cli-reviewer", "codex"]
    if use_cli_flags:
        builder_model, reviewer_model = "gemini-4-carbon-medium", "gpt-6.2-sol"
        argv.extend(["--model-builder", builder_model, "--model-reviewer", reviewer_model])
    else:
        builder_model, reviewer_model = configured_builder, configured_reviewer
    monkeypatch.setattr("sys.argv", argv)

    def exercise_roles(orch):
        orch.run_agent("Build", role="author")
        orch.run_agent("Revise", role="builder", resume="builder-session")
        orch.run_agent("Review", role="reviewer", resume="reviewer-session")
        orch.run_agent("Check", role="sanity")
        orch.run_agent("Check with override", role="reviewer", model="explicit-model")
        return 0

    response = "Completed the requested work and verified the result before returning."
    result = CLIResult(output=response, returncode=0, stdout=response, stderr="")
    with (
        patch.object(Orchestrator, "run", exercise_roles),
        patch.object(AntigravityProvider, "run", return_value=result) as antigravity_run,
        patch.object(CodexProvider, "run", return_value=result) as codex_run,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()

    assert exit_info.value.code == 0
    assert [call.kwargs["model"] for call in antigravity_run.call_args_list] == [
        builder_model,
        builder_model,
        None,
    ]
    assert antigravity_run.call_args_list[1].kwargs["resume"] == "builder-session"
    assert [call.kwargs["model"] for call in codex_run.call_args_list] == [
        reviewer_model,
        "explicit-model",
    ]
    assert codex_run.call_args_list[0].kwargs["resume"] == "reviewer-session"


class TestCLIResult:
    """Tests for CLIResult dataclass."""

    def test_has_expected_fields(self):
        """CLIResult has all expected fields."""
        result = CLIResult(
            output="combined output",
            returncode=0,
            stdout="stdout content",
            stderr="stderr content",
        )
        assert result.output == "combined output"
        assert result.returncode == 0
        assert result.stdout == "stdout content"
        assert result.stderr == "stderr content"


class TestClaudeProvider:
    """Tests for ClaudeProvider implementation."""

    def test_name_is_claude_code(self):
        """ClaudeProvider name is 'Claude Code'."""
        provider = ClaudeProvider()
        assert provider.name == "Claude Code"

    def test_command_is_claude(self):
        """ClaudeProvider command is 'claude'."""
        provider = ClaudeProvider()
        assert provider.command == "claude"

    def test_install_instructions_link_to_claude_code(self):
        provider = ClaudeProvider()
        assert "https://code.claude.com/" in provider.install_instructions

    def test_version_command(self):
        """Version command is ['claude', '--version']."""
        provider = ClaudeProvider()
        assert provider.version_command() == ["claude", "--version"]

    def test_build_command_basic(self):
        """Basic command builds correctly."""
        provider = ClaudeProvider()
        cmd = provider.build_command("fix the bug")
        assert cmd == [
            "claude",
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
        ]

    def test_build_command_with_resume(self):
        """Command with resume session includes --resume."""
        provider = ClaudeProvider()
        cmd = provider.build_command("continue", resume="session-123")
        assert "--resume" in cmd
        assert "session-123" in cmd

    def test_build_command_with_model(self):
        """Command with model override includes --model."""
        provider = ClaudeProvider()
        cmd = provider.build_command("task", model="sonnet")
        assert "--model" in cmd
        assert "sonnet" in cmd

    def test_resume_pipes_long_prompt_to_claude(self, monkeypatch, tmp_path):
        """A resumed Claude turn can exceed the Windows command-line limit."""
        provider = ClaudeProvider()
        prompt = "Revise the design.\n" + "révision " * 5000
        monkeypatch.setenv("CLAUDE_CODE_SSE_PORT", "12345")
        monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "medium")
        with patch("subprocess.run") as run:
            run.return_value.stdout = '{"session_id": "sess-456", "result": "Revised"}'
            run.return_value.stderr = ""
            run.return_value.returncode = 0
            result = provider.run(
                prompt,
                resume="sess-456",
                model="opus",
                cwd=str(tmp_path),
            )

        run.assert_called_once()
        command = run.call_args.args[0]
        assert command[1:] == [
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
            "--resume",
            "sess-456",
            "--model",
            "opus",
        ]
        assert run.call_args.kwargs["input"] == prompt
        assert run.call_args.kwargs["encoding"] == "utf-8"
        assert run.call_args.kwargs["cwd"] == str(tmp_path)
        assert "CLAUDE_CODE_SSE_PORT" not in run.call_args.kwargs["env"]
        assert run.call_args.kwargs["env"]["CLAUDE_CODE_EFFORT_LEVEL"] == "medium"
        assert result.returncode == 0
        assert result.session_id == "sess-456"


class TestCodexProvider:
    """Tests for CodexProvider implementation."""

    def test_name_is_codex_cli(self):
        """CodexProvider name is 'Codex CLI'."""
        provider = CodexProvider()
        assert provider.name == "Codex CLI"

    def test_command_is_codex(self):
        """CodexProvider command is 'codex'."""
        provider = CodexProvider()
        assert provider.command == "codex"

    def test_install_instructions_link_to_codex(self):
        provider = CodexProvider()
        assert "https://learn.chatgpt.com/docs/codex/" in provider.install_instructions

    def test_version_command(self):
        """Version command is ['codex', '--version']."""
        provider = CodexProvider()
        assert provider.version_command() == ["codex", "--version"]

    def test_build_command_basic(self):
        """Basic command uses stdin sentinel without --yolo by default."""
        provider = CodexProvider()
        cmd = provider.build_command("fix the bug")
        assert cmd[0] == "codex"
        assert "exec" in cmd
        assert "-" in cmd
        assert "fix the bug" not in cmd
        assert "--yolo" not in cmd

    def test_build_command_with_yolo(self):
        """CodexProvider can opt into --yolo explicitly."""
        provider = CodexProvider(yolo=True)
        cmd = provider.build_command("fix the bug")
        assert "--yolo" in cmd

    def test_build_command_with_resume(self):
        """Command with resume uses 'codex exec resume'."""
        provider = CodexProvider()
        cmd = provider.build_command("continue", resume="session-123")
        assert cmd[0] == "codex"
        assert "exec" in cmd
        assert "resume" in cmd
        assert "session-123" in cmd
        assert cmd[-1] == "-"
        assert "continue" not in cmd

    def test_build_command_with_model(self):
        """Command with model override includes --model."""
        provider = CodexProvider()
        cmd = provider.build_command("task", model="gpt-5")
        assert "--model" in cmd
        assert "gpt-5" in cmd

    def test_build_command_resume_with_model(self):
        """Resume command with model includes both."""
        provider = CodexProvider()
        cmd = provider.build_command("follow up", resume="sess-789", model="gpt-5")
        assert "resume" in cmd
        assert "sess-789" in cmd
        assert "--model" in cmd
        assert "gpt-5" in cmd

    def test_desktop_binary_is_used_for_preflight_and_resume(self, tmp_path, monkeypatch):
        executable = tmp_path / "codex"
        executable.touch()
        monkeypatch.delenv("MILLSTONE_CODEX_EXECUTABLE", raising=False)
        monkeypatch.setenv("CODEX_APP_RUNTIME_CLI_PATH", str(executable))
        provider = CodexProvider()
        with patch("subprocess.run") as run:
            run.return_value = MagicMock(stdout="codex-cli 0.173.0", stderr="", returncode=0)
            assert provider.check_available()[0]
            assert run.call_args.args[0] == [str(executable), "--version"]

            run.return_value.stdout = (
                '{"type":"thread.started","thread_id":"desktop-thread"}\n'
                '{"type":"item.completed","item":{"type":"agent_message","text":"OK"}}\n'
            )
            result = provider.run("Follow up", resume="desktop-thread")
            assert result.stdout == "OK"
            assert result.session_id == "desktop-thread"
            assert run.call_args.args[0] == [
                str(executable),
                "exec",
                "resume",
                "desktop-thread",
                "--json",
                "-",
            ]
            assert run.call_args.kwargs["input"] == "Follow up"


class TestAntigravityProvider:
    def test_structured_result_and_resume(self, tmp_path, monkeypatch):
        executable = str(tmp_path / "agy")
        monkeypatch.setenv("MILLSTONE_AGY_EXECUTABLE", executable)
        terminal = {
            "event": "result",
            "result": {
                "conversation_id": "conversation-id",
                "status": "SUCCESS",
                "response": "A human-readable summary",
                "structured_output": {"status": "OK"},
            },
        }
        with patch("subprocess.run") as run:
            run.return_value = MagicMock(
                stdout='{"event":"init"}\n' + json.dumps(terminal), stderr="notice", returncode=0
            )
            provider = get_provider("antigravity")
            result = provider.run(
                "Check the implementation\nUse the schema",
                resume="conversation-id",
                model="gemini-test",
                cwd=str(tmp_path),
                output_schema="sanity_check",
            )

        assert result.returncode == 0
        assert json.loads(result.stdout) == {"status": "OK"}
        assert result.session_id == "conversation-id"
        assert result.stderr == "notice"
        command = run.call_args.args[0]
        assert command[:5] == [
            executable,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        assert command[command.index("--conversation") + 1] == "conversation-id"
        assert command[command.index("--model") + 1] == "gemini-test"
        schema = json.loads(command[command.index("--json-schema") + 1])
        assert "status" in schema["properties"]
        assert json.loads(run.call_args.kwargs["input"]) == {
            "event": "user",
            "message": {"content": "Check the implementation\nUse the schema"},
        }

    def test_failed_or_missing_result_is_not_agent_output(self, monkeypatch):
        monkeypatch.setenv("MILLSTONE_AGY_EXECUTABLE", "agy")
        failure = {
            "event": "result",
            "result": {"status": "ERROR", "error": "model unavailable", "response": "partial"},
        }
        with patch("subprocess.run") as run:
            provider = get_provider("antigravity")
            for raw in (json.dumps(failure), '{"event":"init"}\n'):
                run.return_value = MagicMock(stdout=raw, stderr="diagnostic", returncode=0)
                result = provider.run("Check this")
                assert result.returncode != 0
                assert result.stdout == ""
                assert result.session_id is None
                assert "diagnostic" in result.stderr


class TestProviderRegistry:
    """Tests for provider registry functions."""

    def test_list_providers_returns_expected(self):
        """list_providers returns expected providers."""
        providers = list_providers()
        assert "claude" in providers
        assert "codex" in providers

    def test_get_provider_claude(self):
        """get_provider('claude') returns ClaudeProvider."""
        provider = get_provider("claude")
        assert isinstance(provider, ClaudeProvider)

    def test_get_provider_codex(self):
        """get_provider('codex') returns CodexProvider."""
        provider = get_provider("codex")
        assert isinstance(provider, CodexProvider)

    def test_get_provider_codex_with_kwargs(self):
        """get_provider forwards kwargs to provider constructors."""
        provider = get_provider("codex", yolo=True)
        assert isinstance(provider, CodexProvider)
        assert provider.yolo is True

    def test_get_provider_unknown_raises(self):
        """get_provider with unknown name raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            get_provider("unknown_cli")
        assert "unknown_cli" in str(exc_info.value)
        assert "Available" in str(exc_info.value)

    def test_providers_dict_has_expected_entries(self):
        """PROVIDERS dict contains expected entries."""
        assert "claude" in PROVIDERS
        assert "codex" in PROVIDERS
        assert PROVIDERS["claude"] == ClaudeProvider
        assert PROVIDERS["codex"] == CodexProvider


class TestProviderRun:
    """Tests for provider run() method."""

    def test_run_returns_cli_result(self):
        """run() returns CLIResult with correct fields."""
        provider = ClaudeProvider()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="output text", stderr="", returncode=0)
            result = provider.run("test prompt")
            assert isinstance(result, CLIResult)
            assert result.output == "output text"
            assert result.returncode == 0

    def test_run_combines_stdout_stderr(self):
        """run() combines stdout and stderr in output."""
        provider = ClaudeProvider()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                stdout="stdout part", stderr="stderr part", returncode=0
            )
            result = provider.run("test")
            assert result.output == "stdout part\nstderr part"

    def test_run_passes_cwd(self):
        """run() passes cwd to subprocess."""
        provider = ClaudeProvider()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)
            provider.run("test", cwd="/some/path")
            mock_run.assert_called_once()
            call_kwargs = mock_run.call_args[1]
            assert call_kwargs["cwd"] == "/some/path"


class TestProviderCheckAvailable:
    """Tests for provider check_available() method."""

    def test_check_available_returns_true_when_found(self):
        """check_available() returns (True, message) when CLI is found."""
        provider = ClaudeProvider()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="claude v1.0.0", stderr="", returncode=0)
            available, message = provider.check_available()
            assert available is True
            assert "Claude Code available" in message

    def test_check_available_returns_false_when_not_found(self):
        """check_available() returns (False, message) when FileNotFoundError."""
        provider = ClaudeProvider()
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError("not found")
            available, message = provider.check_available()
            assert available is False
            assert "not found" in message
        assert "https://code.claude.com/" in message

    def test_check_available_returns_false_on_error(self):
        """check_available() returns (False, message) on non-zero returncode."""
        provider = ClaudeProvider()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="some error", returncode=1)
            available, message = provider.check_available()
            assert available is False
            assert "error" in message.lower()


class TestStructuredOutputSchema:
    """Tests for structured output schema support."""

    def test_claude_build_command_with_output_schema(self):
        """ClaudeProvider includes --output-format json and --json-schema when output_schema is set."""
        provider = ClaudeProvider()
        cmd = provider.build_command(
            "review changes",
            output_schema="review_decision",
        )
        # Must include --output-format json for Claude Code to return pure JSON
        assert "--output-format" in cmd
        output_format_idx = cmd.index("--output-format")
        assert cmd[output_format_idx + 1] == "json"
        # Must include --json-schema with the schema
        assert "--json-schema" in cmd
        json_schema_idx = cmd.index("--json-schema")
        schema_json = cmd[json_schema_idx + 1]
        # Verify it's valid JSON with expected fields
        import json

        schema = json.loads(schema_json)
        assert "status" in schema.get("properties", {})

    def test_codex_build_command_with_output_schema(self, tmp_path):
        """CodexProvider includes --output-schema with file path."""
        provider = CodexProvider()
        work_dir = tmp_path / ".millstone"
        work_dir.mkdir()
        cmd = provider.build_command(
            "review changes",
            output_schema="review_decision",
            schema_work_dir=str(work_dir),
        )
        assert "--output-schema" in cmd
        # Should be a file path
        output_schema_idx = cmd.index("--output-schema")
        schema_path = cmd[output_schema_idx + 1]
        assert "review_decision.json" in schema_path
        # File should exist
        from pathlib import Path

        assert Path(schema_path).exists()

    def test_codex_output_schema_requires_work_dir(self):
        """CodexProvider ignores output_schema without schema_work_dir."""
        provider = CodexProvider()
        cmd = provider.build_command(
            "review changes",
            output_schema="review_decision",
            # No schema_work_dir
        )
        assert "--output-schema" not in cmd

    def test_codex_resume_with_output_schema_keeps_flags_before_prompt(self, tmp_path):
        """Codex resume keeps --output-schema before the positional follow-up prompt."""
        provider = CodexProvider()
        work_dir = tmp_path / ".millstone"
        work_dir.mkdir()

        cmd = provider.build_command(
            "follow-up prompt",
            resume="session-123",
            output_schema="review_decision",
            schema_work_dir=str(work_dir),
        )

        assert cmd[:4] == ["codex", "exec", "resume", "session-123"]
        assert "--output-schema" in cmd
        assert cmd[-1] == "-"
        assert "follow-up prompt" not in cmd

    def test_claude_output_schema_no_work_dir_needed(self):
        """ClaudeProvider works without schema_work_dir (uses inline JSON)."""
        provider = ClaudeProvider()
        cmd = provider.build_command(
            "review changes",
            output_schema="review_decision",
            # No schema_work_dir - should still work
        )
        assert "--output-format" in cmd
        assert "--json-schema" in cmd


class TestSchemasParsing:
    """Tests for schema parsing functions."""

    def test_parse_review_decision_approved(self):
        """Parses APPROVED status from JSON."""
        from millstone.policy.schemas import ReviewStatus, parse_review_decision

        output = '{"status": "APPROVED", "review": "Looks good", "summary": "No blockers", "impossible_condition": null, "tasklist_fix_recommendation": null}'
        result = parse_review_decision(output)
        assert result is not None
        assert result.status == ReviewStatus.APPROVED
        assert result.is_approved is True

    def test_parse_review_decision_request_changes(self):
        """Parses REQUEST_CHANGES status with findings."""
        from millstone.policy.schemas import ReviewStatus, parse_review_decision

        output = '{"status": "REQUEST_CHANGES", "review": "Needs fixes", "summary": "Blocking issues", "findings": ["fix bug", "add tests"], "impossible_condition": null, "tasklist_fix_recommendation": null}'
        result = parse_review_decision(output)
        assert result is not None
        assert result.status == ReviewStatus.REQUEST_CHANGES
        assert result.is_approved is False
        assert result.findings == ["fix bug", "add tests"]

    def test_parse_review_decision_from_prose(self):
        """Parses approval from surrounding text."""
        from millstone.policy.schemas import ReviewStatus, parse_review_decision

        output = """
        ## Review Summary
        The changes look good.

        ```json
        {"status": "APPROVED", "review": "Looks good", "summary": "Clean implementation", "impossible_condition": null, "tasklist_fix_recommendation": null}
        ```
        """
        result = parse_review_decision(output)
        assert result is not None
        assert result.status == ReviewStatus.APPROVED
        assert result.summary == "Clean implementation"

    def test_parse_review_decision_fallback_safe_to_merge(self):
        """Does not parse prose-only without required JSON fields."""
        from millstone.policy.schemas import parse_review_decision

        output = "The changes are safe to merge."
        result = parse_review_decision(output)
        assert result is None

    @pytest.mark.parametrize(
        "output",
        [
            '{"status": "APPROVED", "review": "Looks good", "summary": "Clean",}',
            '{"status": "REQUEST_CHANGES", "status": "APPROVED", "review": "Fix", "summary": "Bug"}',
            '{"status": "APPROVED", "review": [], "summary": "Clean"}',
            '{"example": {"status": "APPROVED", "review": "Looks good", "summary": "Clean"}}',
        ],
    )
    def test_parse_review_decision_rejects_invalid_approvals(self, output):
        from millstone.policy.schemas import parse_review_decision

        assert parse_review_decision(output) is None

    def test_parse_review_decision_with_findings_by_severity(self):
        """Parses findings_by_severity from JSON."""
        from millstone.policy.schemas import ReviewStatus, parse_review_decision

        output = """{
            "status": "REQUEST_CHANGES",
            "review": "Needs fixes",
            "summary": "Blocking issues",
            "impossible_condition": null,
            "tasklist_fix_recommendation": null,
            "findings_by_severity": {
                "critical": ["security vulnerability in auth"],
                "high": ["missing input validation"],
                "medium": [],
                "low": ["typo in comment"],
                "nit": []
            }
        }"""
        result = parse_review_decision(output)
        assert result is not None
        assert result.status == ReviewStatus.REQUEST_CHANGES
        assert result.findings_by_severity is not None
        assert result.findings_by_severity["critical"] == ["security vulnerability in auth"]
        assert result.findings_by_severity["high"] == ["missing input validation"]
        assert result.findings_by_severity["low"] == ["typo in comment"]

    def test_parse_review_decision_findings_count(self):
        """ReviewDecision.findings_count aggregates all findings."""
        from millstone.policy.schemas import parse_review_decision

        output = """{
            "status": "REQUEST_CHANGES",
            "review": "Needs fixes",
            "summary": "Blocking issues",
            "findings": ["general issue"],
            "impossible_condition": null,
            "tasklist_fix_recommendation": null,
            "findings_by_severity": {
                "critical": ["critical1", "critical2"],
                "high": ["high1"]
            }
        }"""
        result = parse_review_decision(output)
        assert result is not None
        # 1 from findings + 2 critical + 1 high = 4
        assert result.findings_count == 4

    def test_parse_review_decision_severity_counts(self):
        """ReviewDecision.get_severity_counts returns correct counts."""
        from millstone.policy.schemas import parse_review_decision

        output = """{
            "status": "REQUEST_CHANGES",
            "review": "Needs fixes",
            "summary": "Blocking issues",
            "impossible_condition": null,
            "tasklist_fix_recommendation": null,
            "findings_by_severity": {
                "critical": ["a", "b"],
                "high": ["c"],
                "medium": [],
                "low": [],
                "nit": ["d", "e", "f"]
            }
        }"""
        result = parse_review_decision(output)
        assert result is not None
        counts = result.get_severity_counts()
        assert counts["critical"] == 2
        assert counts["high"] == 1
        assert counts["medium"] == 0
        assert counts["low"] == 0
        assert counts["nit"] == 3

    def test_parse_sanity_result_ok(self):
        """Parses OK status from JSON."""
        from millstone.policy.schemas import SanityStatus, parse_sanity_result

        output = '{"status": "OK"}'
        result = parse_sanity_result(output)
        assert result is not None
        assert result.status == SanityStatus.OK
        assert result.should_halt is False

    def test_parse_sanity_result_halt(self):
        """Parses HALT status with reason."""
        from millstone.policy.schemas import SanityStatus, parse_sanity_result

        output = '{"status": "HALT", "reason": "Implementation is gibberish"}'
        result = parse_sanity_result(output)
        assert result is not None
        assert result.status == SanityStatus.HALT
        assert result.should_halt is True
        assert result.reason == "Implementation is gibberish"

    def test_parse_sanity_result_defaults_to_ok(self):
        """Defaults to OK when no HALT signal found."""
        from millstone.policy.schemas import SanityStatus, parse_sanity_result

        output = "The implementation looks reasonable."
        result = parse_sanity_result(output)
        assert result is not None
        assert result.status == SanityStatus.OK

    def test_parse_builder_completion_completed(self):
        """Parses completed builder signal."""
        from millstone.policy.schemas import parse_builder_completion

        output = '{"completed": true, "summary": "Added new feature", "files_changed": ["foo.py"]}'
        result = parse_builder_completion(output)
        assert result is not None
        assert result.completed is True
        assert result.summary == "Added new feature"
        assert result.files_changed == ["foo.py"]

    def test_parse_builder_completion_not_completed(self):
        """Parses incomplete builder signal."""
        from millstone.policy.schemas import parse_builder_completion

        output = '{"completed": false, "summary": "Hit an error"}'
        result = parse_builder_completion(output)
        assert result is not None
        assert result.completed is False

    def test_parse_design_review_approved(self):
        """Parses APPROVED design review."""
        from millstone.policy.schemas import DesignReviewVerdict, parse_design_review

        output = (
            '{"verdict": "APPROVED", "strengths": ["clear scope"], "issues": [], "questions": []}'
        )
        result = parse_design_review(output)
        assert result is not None
        assert result.verdict == DesignReviewVerdict.APPROVED
        assert result.is_approved is True
        assert result.strengths == ["clear scope"]
        assert result.issues == []

    def test_parse_design_review_needs_revision(self):
        """Parses NEEDS_REVISION design review with issues."""
        from millstone.policy.schemas import DesignReviewVerdict, parse_design_review

        output = '{"verdict": "NEEDS_REVISION", "strengths": [], "issues": ["missing tests", "scope too broad"]}'
        result = parse_design_review(output)
        assert result is not None
        assert result.verdict == DesignReviewVerdict.NEEDS_REVISION
        assert result.is_approved is False
        assert result.issues == ["missing tests", "scope too broad"]

    def test_parse_design_review_with_questions(self):
        """Parses design review with questions field."""
        from millstone.policy.schemas import parse_design_review

        output = '{"verdict": "APPROVED", "strengths": ["good"], "issues": [], "questions": ["Why this approach?"]}'
        result = parse_design_review(output)
        assert result is not None
        assert result.questions == ["Why this approach?"]

    def test_parse_design_review_from_code_block(self):
        """Parses design review from markdown code block."""
        from millstone.policy.schemas import DesignReviewVerdict, parse_design_review

        output = """Here is my review:

```json
{"verdict": "APPROVED", "strengths": ["well designed"], "issues": []}
```

That's my assessment."""
        result = parse_design_review(output)
        assert result is not None
        assert result.verdict == DesignReviewVerdict.APPROVED
        assert result.strengths == ["well designed"]

    @pytest.mark.parametrize(
        "output",
        [
            'I cannot return "verdict": "APPROVED" for this design.',
            'After review, "verdict": "NEEDS_REVISION" due to missing details.',
            '{"verdict": "APPROVED", "strengths": [], "issues": "Fix this"}',
        ],
    )
    def test_parse_design_review_requires_a_valid_object(self, output):
        from millstone.policy.schemas import parse_design_review

        assert parse_design_review(output) is None

    def test_parse_design_review_returns_none_for_empty(self):
        """Returns None for empty input."""
        from millstone.policy.schemas import parse_design_review

        assert parse_design_review("") is None
        assert parse_design_review(None) is None

    def test_parse_design_review_returns_none_for_no_verdict(self):
        """Returns None when no verdict can be found."""
        from millstone.policy.schemas import parse_design_review

        output = "This is just some random text without any verdict."
        assert parse_design_review(output) is None

    def test_get_schema_json_returns_valid_json(self):
        """get_schema_json returns valid JSON string."""
        import json

        from millstone.policy.schemas import get_schema_json

        schema_json = get_schema_json("review_decision")
        schema = json.loads(schema_json)
        assert schema["type"] == "object"
        assert "status" in schema["properties"]

    def test_get_schema_json_raises_for_unknown(self):
        """get_schema_json raises ValueError for unknown schema."""
        from millstone.policy.schemas import get_schema_json

        with pytest.raises(ValueError) as exc_info:
            get_schema_json("unknown_schema")
        assert "unknown_schema" in str(exc_info.value)


class TestOrchestratorStructuredOutput:
    """Tests for Orchestrator structured output handling."""

    def test_is_approved_returns_tuple_with_decision(self):
        """is_approved returns (bool, ReviewDecision) tuple."""
        from millstone.policy.schemas import ReviewDecision, ReviewStatus
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test")
            try:
                approved, decision = orch.is_approved(
                    '{"status": "APPROVED", "review": "Looks good", "summary": "No blockers"}'
                )
                assert approved is True
                assert isinstance(decision, ReviewDecision)
                assert decision.status == ReviewStatus.APPROVED
            finally:
                orch.cleanup()

    def test_is_approved_request_changes_returns_findings(self):
        """is_approved returns findings from REQUEST_CHANGES."""
        from millstone.policy.schemas import ReviewStatus
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test")
            try:
                output = '{"status": "REQUEST_CHANGES", "review": "Needs fixes", "summary": "Blocking issues", "findings": ["fix bug"]}'
                approved, decision = orch.is_approved(output)
                assert approved is False
                assert decision.status == ReviewStatus.REQUEST_CHANGES
                assert decision.findings == ["fix bug"]
            finally:
                orch.cleanup()

    def test_is_approved_fallback_patterns_work(self):
        """is_approved returns None for prose-only responses."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test")
            try:
                approved, decision = orch.is_approved("This looks good to me!")
                assert approved is False
                assert decision is None
            finally:
                orch.cleanup()

    def test_is_approved_none_for_unrecognized_output(self):
        """is_approved returns (False, None) for unrecognized output."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test")
            try:
                approved, decision = orch.is_approved("I'm not sure what to say")
                assert approved is False
                assert decision is None
            finally:
                orch.cleanup()

    def test_run_agent_passes_output_schema(self):
        """run_agent passes output_schema to provider."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='{"status": "OK"}', stderr="")
            orch = Orchestrator(task="test")
            try:
                orch.run_agent(
                    "check this",
                    role="sanity",
                    output_schema="sanity_check",
                )
                # Verify --json-schema was passed (for claude provider)
                calls = mock_run.call_args_list
                agent_call = [c for c in calls if c[0][0][0] == "claude"][-1]
                cmd = agent_call[0][0]
                assert "--json-schema" in cmd
            finally:
                orch.cleanup()

    def test_run_agent_sanity_with_codex_uses_exec_output_schema(self, tmp_path, monkeypatch):
        """Sanity runs routed to Codex keep --output-schema on `codex exec`."""
        from millstone.runtime.orchestrator import Orchestrator

        executable = str(tmp_path / "codex")
        monkeypatch.setenv("MILLSTONE_CODEX_EXECUTABLE", executable)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout='{"status": "OK"}', stderr="")
            orch = Orchestrator(task="test", cli="claude", cli_sanity="codex")
            try:
                orch.run_agent(
                    "check this",
                    role="sanity",
                    output_schema="sanity_check",
                )
                calls = [c for c in mock_run.call_args_list if c[0][0][0] == executable]
                assert calls, "expected a codex subprocess call"
                cmd = calls[-1][0][0]
                assert cmd[:2] == [executable, "exec"]
                assert cmd[-1] == "-"
                assert "--sandbox" not in cmd
                assert "--output-schema" in cmd
            finally:
                orch.cleanup()


class TestOrchestratorCLIIntegration:
    """Tests for Orchestrator CLI provider integration."""

    def test_orchestrator_default_cli_is_claude(self):
        """Orchestrator defaults to claude CLI."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test")
            try:
                assert orch._cli_default == "claude"
            finally:
                orch.cleanup()

    def test_orchestrator_accepts_cli_parameter(self):
        """Orchestrator accepts cli parameter."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test", cli="codex")
            try:
                assert orch._cli_default == "codex"
            finally:
                orch.cleanup()

    def test_orchestrator_accepts_role_specific_cli(self):
        """Orchestrator accepts role-specific CLI parameters."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(
                task="test",
                cli="claude",
                cli_builder="codex",
                cli_reviewer="claude",
            )
            try:
                assert orch._cli_default == "claude"
                assert orch._cli_builder == "codex"
                assert orch._cli_reviewer == "claude"
            finally:
                orch.cleanup()

    def test_orchestrator_role_specific_defaults_to_main_cli(self):
        """Role-specific CLI defaults to main cli when not specified."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test", cli="codex")
            try:
                assert orch._cli_builder == "codex"
                assert orch._cli_reviewer == "codex"
                assert orch._cli_sanity == "codex"
                assert orch._cli_analyzer == "codex"
            finally:
                orch.cleanup()

    def test_orchestrator_get_provider_returns_correct_provider(self):
        """_get_provider returns correct provider for role."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(
                task="test",
                cli="claude",
                cli_builder="codex",
            )
            try:
                default_provider = orch._get_provider("default")
                builder_provider = orch._get_provider("builder")
                assert isinstance(default_provider, ClaudeProvider)
                assert isinstance(builder_provider, CodexProvider)
            finally:
                orch.cleanup()

    def test_orchestrator_passes_codex_yolo_to_provider(self):
        """_get_provider wires codex_yolo into the Codex provider."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test", cli="codex", codex_yolo=True)
            try:
                provider = orch._get_provider("builder")
                assert isinstance(provider, CodexProvider)
                assert provider.yolo is True
            finally:
                orch.cleanup()

    def test_orchestrator_get_provider_author_matches_builder(self):
        """_get_provider('author') returns same provider as builder alias."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            orch = Orchestrator(task="test", cli="claude", cli_builder="codex")
            try:
                author_provider = orch._get_provider("author")
                builder_provider = orch._get_provider("builder")
                assert author_provider is builder_provider
                assert isinstance(author_provider, CodexProvider)
            finally:
                orch.cleanup()

    def test_orchestrator_run_agent_uses_provider(self):
        """run_agent uses the correct provider."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="test output", stderr="")
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent("test prompt", role="builder")
                assert "test output" in output
                # Verify claude was called
                calls = [c for c in mock_run.call_args_list if c[0][0][0] == "claude"]
                assert len(calls) > 0
            finally:
                orch.cleanup()

    def test_orchestrator_run_agent_author_dispatches_to_builder_cli(self, tmp_path, monkeypatch):
        """run_agent(role='author') dispatches to builder CLI provider."""
        from millstone.runtime.orchestrator import Orchestrator

        executable = str(tmp_path / "codex")
        monkeypatch.setenv("MILLSTONE_CODEX_EXECUTABLE", executable)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout='{"type":"thread.started","thread_id":"builder-id"}\n'
                '{"type":"item.completed","item":{"type":"agent_message","text":"test output"}}',
                stderr="",
            )
            orch = Orchestrator(task="test", cli="claude", cli_builder="codex")
            try:
                output = orch.run_agent("test prompt", role="author")
                assert output == "test output"
                assert orch._agent_session_id(output) == "builder-id"
                calls = [c for c in mock_run.call_args_list if c[0][0][0] == executable]
                assert len(calls) == 1
                assert calls[0].args[0][2:4] == ["--sandbox", "workspace-write"]
            finally:
                orch.cleanup()

    def test_orchestrator_run_claude_still_works(self):
        """run_claude (deprecated) still works as wrapper."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="legacy output", stderr="")
            orch = Orchestrator(task="test")
            try:
                output = orch.run_claude("test prompt")
                assert "legacy output" in output
            finally:
                orch.cleanup()

    def test_run_agent_retries_on_empty_response(self):
        """run_agent retries once when response is empty."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            # First call returns empty, second call returns valid output
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="", stderr=""),  # Empty response
                MagicMock(returncode=0, stdout="valid output", stderr=""),  # Retry succeeds
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent("test prompt", role="builder")
                assert "valid output" in output
                # Verify claude was called twice (original + retry)
                calls = [c for c in mock_run.call_args_list if c[0][0][0] == "claude"]
                assert len(calls) == 2
            finally:
                orch.cleanup()

    def test_run_agent_retries_on_whitespace_only_response(self):
        """run_agent retries when response is whitespace-only."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="   \n\t  ", stderr=""),  # Whitespace-only
                MagicMock(returncode=0, stdout="retry output", stderr=""),
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent("test prompt", role="builder")
                assert "retry output" in output
            finally:
                orch.cleanup()

    def test_run_agent_no_retry_on_valid_response(self):
        """run_agent does not retry when response has content meeting min_response_length."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            # Response must meet min_response_length (default 50 chars) to avoid retry
            valid_response = (
                "This is a valid response that meets the minimum response length threshold."
            )
            mock_run.return_value = MagicMock(returncode=0, stdout=valid_response, stderr="")
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent("test prompt", role="builder")
                assert valid_response in output
                # Should only be called once since response was valid
                calls = [c for c in mock_run.call_args_list if c[0][0][0] == "claude"]
                assert len(calls) == 1
            finally:
                orch.cleanup()

    def test_run_agent_retries_on_missing_schema_structure(self):
        """run_agent retries when response lacks expected schema structure."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                # Response has content but missing expected sanity_check schema
                MagicMock(returncode=0, stdout="some text without json", stderr=""),
                # Retry returns proper format
                MagicMock(returncode=0, stdout='{"status": "OK", "reason": "test"}', stderr=""),
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent("test prompt", role="sanity", output_schema="sanity_check")
                assert '"status"' in output
                assert '"OK"' in output
                # Should be called twice due to schema mismatch
                calls = [c for c in mock_run.call_args_list if c[0][0][0] == "claude"]
                assert len(calls) == 2
            finally:
                orch.cleanup()

    def test_run_agent_logs_retry_event(self):
        """run_agent logs retry_empty_response event when retrying."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="", stderr=""),
                MagicMock(returncode=0, stdout="valid output", stderr=""),
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                orch.run_agent("test prompt", role="builder")
                # Check the log file contains retry event
                log_content = orch.log_file.read_text()
                assert "empty_response_retry" in log_content
            finally:
                orch.cleanup()

    def test_run_agent_returns_halt_fallback_for_sanity_check_after_retry_fails(self):
        """run_agent returns HALT fallback when retry also returns empty for sanity_check schema."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            # Both attempts return empty responses
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="", stderr=""),
                MagicMock(returncode=0, stdout="", stderr=""),
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent("test prompt", role="sanity", output_schema="sanity_check")
                # Should return HALT fallback verdict
                assert '"status": "HALT"' in output
                assert "empty response" in output.lower()
                # Check the log file contains fallback event
                log_content = orch.log_file.read_text()
                assert "empty_response_fallback" in log_content
            finally:
                orch.cleanup()

    def test_run_agent_fallback_for_review_decision_schema(self):
        """run_agent returns REQUEST_CHANGES fallback when retry also returns empty for review_decision schema."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            # Both attempts return empty responses
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="", stderr=""),
                MagicMock(returncode=0, stdout="", stderr=""),
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent(
                    "test prompt", role="reviewer", output_schema="review_decision"
                )
                # Should return REQUEST_CHANGES fallback verdict
                assert '"status": "REQUEST_CHANGES"' in output
                assert "empty response" in output.lower()
                assert "findings" in output
                assert '"review"' in output
                assert '"summary"' in output
                assert '"impossible_condition": null' in output
                assert '"tasklist_fix_recommendation": null' in output
                # Check the log file contains fallback event
                log_content = orch.log_file.read_text()
                assert "empty_response_fallback" in log_content
            finally:
                orch.cleanup()

    def test_run_agent_no_fallback_for_builder_completion_schema(self):
        """run_agent does NOT return fallback for builder_completion schema (no safety implications)."""
        from millstone.runtime.orchestrator import Orchestrator

        with patch("subprocess.run") as mock_run:
            # Both attempts return empty responses
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout="", stderr=""),
                MagicMock(returncode=0, stdout="", stderr=""),
            ]
            orch = Orchestrator(task="test", cli="claude", retry_on_empty_response=True)
            try:
                output = orch.run_agent(
                    "test prompt", role="builder", output_schema="builder_completion"
                )
                # Should return the empty output, not a fallback
                assert output == ""
                # Check the log file contains fallback event
                log_content = orch.log_file.read_text()
                assert "empty_response_fallback" in log_content
            finally:
                orch.cleanup()


class TestExtractClaudeResult:
    """Tests for extract_claude_result function."""

    def test_extracts_result_from_json_wrapper(self):
        """Extracts result field from Claude Code JSON wrapper."""
        from millstone.runtime.orchestrator import extract_claude_result

        wrapper = '{"type":"result","subtype":"success","result":"Hello world","session_id":"abc"}'
        assert extract_claude_result(wrapper) == "Hello world"

    def test_extracts_result_with_json_in_content(self):
        """Extracts result that contains JSON status."""
        import json

        from millstone.runtime.orchestrator import extract_claude_result

        wrapper = json.dumps(
            {
                "type": "result",
                "result": 'Analysis complete.\n\n```json\n{"status": "OK"}\n```',
                "session_id": "123",
            }
        )
        result = extract_claude_result(wrapper)
        assert '"status": "OK"' in result

    def test_returns_original_when_not_wrapper(self):
        """Returns original output when not a JSON wrapper."""
        from millstone.runtime.orchestrator import extract_claude_result

        plain = "This is just plain text output"
        assert extract_claude_result(plain) == plain

    def test_returns_original_for_other_json(self):
        """Returns original output when JSON doesn't have type=result."""
        from millstone.runtime.orchestrator import extract_claude_result

        other_json = '{"status": "OK", "reason": "test"}'
        assert extract_claude_result(other_json) == other_json

    def test_handles_empty_string(self):
        """Handles empty string gracefully."""
        from millstone.runtime.orchestrator import extract_claude_result

        assert extract_claude_result("") == ""

    def test_handles_none(self):
        """Handles None gracefully."""
        from millstone.runtime.orchestrator import extract_claude_result

        assert extract_claude_result(None) is None

    def test_handles_malformed_json(self):
        """Returns original on malformed JSON that starts with type:result."""
        from millstone.runtime.orchestrator import extract_claude_result

        malformed = '{"type":"result", broken json'
        assert extract_claude_result(malformed) == malformed

    def test_extracts_structured_output_when_result_empty(self):
        """Extracts structured_output when result is empty (used with --json-schema)."""
        import json

        from millstone.runtime.orchestrator import extract_claude_result

        # This is what Claude Code returns when using --json-schema
        wrapper = json.dumps(
            {
                "type": "result",
                "result": "",
                "structured_output": {"status": "APPROVED", "summary": "Looks good"},
                "session_id": "abc123",
            }
        )
        result = extract_claude_result(wrapper)
        # Should return the structured_output as JSON string
        parsed = json.loads(result)
        assert parsed["status"] == "APPROVED"
        assert parsed["summary"] == "Looks good"

    def test_prefers_structured_output_over_text_result(self):
        """Prefers structured_output over text result when both present.

        Regression test: When Claude Code returns both a text summary in 'result'
        and the actual structured data in 'structured_output', we must prefer
        structured_output. The text result is just a human-friendly summary.

        Without this fix, sanity checks fail because:
        1. Claude CLI returns {"result": "Done. Sanity check passed...", "structured_output": {"status": "OK"}}
        2. We extract the text "Done. Sanity check passed..."
        3. is_empty_response looks for '"status"' and '"OK"' in that text
        4. Not found -> retry -> fallback -> HALT
        """
        import json

        from millstone.runtime.orchestrator import extract_claude_result

        # Current Claude Code can emit the type after the structured content.
        wrapper = json.dumps(
            {
                "result": "Done. The sanity check passed — the implementation is coherent and ready for code review.",
                "structured_output": {"status": "OK"},
                "session_id": "abc123",
                "type": "result",
            }
        )
        result = extract_claude_result(wrapper)
        # Should return structured_output as JSON, NOT the text result
        parsed = json.loads(result)
        assert parsed["status"] == "OK"

    def test_returns_original_when_both_result_and_structured_empty(self):
        """Returns original when both result and structured_output are empty/missing."""
        import json

        from millstone.runtime.orchestrator import extract_claude_result

        wrapper = json.dumps({"type": "result", "result": "", "session_id": "abc123"})
        result = extract_claude_result(wrapper)
        # Should return original since nothing to extract
        assert result == wrapper
