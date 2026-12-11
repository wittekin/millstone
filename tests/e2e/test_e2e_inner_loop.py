"""E2E inner-loop tests using the stub_cli harness."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from millstone.runtime.orchestrator import Orchestrator
from tests.e2e.conftest import StubCli

_original_subprocess_run = subprocess.run

_APPROVED_JSON = (
    '{"status": "APPROVED", "review": "Looks good", "summary": "Looks good!",'
    ' "findings": [], "findings_by_severity":'
    ' {"critical": [], "high": [], "medium": [], "low": [], "nit": []},'
    ' "impossible_condition": null, "tasklist_fix_recommendation": null}'
)
_SANITY_OK_JSON = '{"status": "OK", "reason": ""}'

# Lines that are part of the task body (user-supplied content) must be excluded
# from the unresolved-token scan to avoid false positives.
_TASK_LINE_RE = re.compile(r"^- \[")
_TEMPLATE_TOKEN_RE = re.compile(r"\{\{[A-Z][A-Z0-9_]*\}\}")


def _unresolved_tokens(prompt: str) -> list[str]:
    """Return any {{UPPER_SNAKE}} tokens found outside task-list lines."""
    found = []
    for line in prompt.splitlines():
        if _TASK_LINE_RE.match(line):
            continue
        found.extend(_TEMPLATE_TOKEN_RE.findall(line))
    return found


def _make_file_change(filename: str = "feature.py", content: str = "def f(): pass\n"):
    """Return a side_effect callable that creates a file and stages it."""

    def _effect(repo: Path) -> None:
        (repo / filename).write_text(content)
        subprocess.run(["git", "add", "."], cwd=repo, capture_output=True, check=False)

    return _effect


def _do_commit(repo: Path) -> None:
    """Perform an actual git commit (used as builder/commit side_effect)."""
    subprocess.run(
        ["git", "commit", "-m", "stub-cli e2e test commit"],
        cwd=repo,
        capture_output=True,
        check=False,
    )


class TestWorkingDirectorySubstitution:
    """WORKING_DIRECTORY is resolved and no bare template tokens remain."""

    def test_working_directory_substituted_and_no_tokens(
        self, stub_cli: StubCli, temp_repo: Path
    ) -> None:
        """
        Run a single-task happy path via stub_cli.

        Assertions on stub_cli.calls[0].prompt (the author/builder call):
          (a) str(temp_repo) appears — {{WORKING_DIRECTORY}} was substituted.
          (b) No {{UPPER_SNAKE_CASE}} tokens remain outside task-list lines.
        """
        stub_cli.add(
            role="author",
            output="Implemented feature.",
            side_effect=_make_file_change(),
        )
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=_APPROVED_JSON)
        stub_cli.add(
            role="builder",
            output="Committed.",
            side_effect=_do_commit,
        )

        orch = Orchestrator(max_tasks=1)
        try:
            with stub_cli.patch(orch):
                exit_code = orch.run()
        finally:
            orch.cleanup()

        assert exit_code == 0, f"Expected exit 0, got {exit_code}"

        # There must be at least one 'author' call recorded.
        author_calls = [c for c in stub_cli.calls if c.role == "author"]
        assert author_calls, "No author-role call was recorded"

        builder_prompt = author_calls[0].prompt

        # (a) WORKING_DIRECTORY substituted
        assert str(temp_repo) in builder_prompt, (
            f"Expected {str(temp_repo)!r} in builder prompt but it was absent.\n"
            f"Prompt snippet: {builder_prompt[:500]!r}"
        )

        # (b) No unresolved template tokens
        leftovers = _unresolved_tokens(builder_prompt)
        assert not leftovers, (
            f"Unresolved template tokens found in builder prompt: {leftovers}\n"
            f"Prompt snippet: {builder_prompt[:500]!r}"
        )


_REQUEST_CHANGES_JSON = (
    '{"status": "REQUEST_CHANGES", "review": "The implementation needs fixes.",'
    ' "summary": "Blocking issues",'
    ' "findings": ["feature.py:1: missing type annotations"], "findings_by_severity":'
    ' {"critical": [], "high": ["feature.py:1: missing type annotations"],'
    ' "medium": ["Add a regression test for the failing input."], "low": [], "nit": []},'
    ' "impossible_condition": null, "tasklist_fix_recommendation": null}'
)


class TestReviewerFeedbackForwarding:
    """Reviewer feedback is forwarded verbatim to the second builder call."""

    def test_reviewer_feedback_in_second_builder_prompt(
        self, stub_cli: StubCli, temp_repo: Path
    ) -> None:
        """
        Run a two-cycle flow: reviewer returns REQUEST_CHANGES (with finding
        'missing type annotations') on cycle 1, APPROVED on cycle 2.

        Assert that the second author-role call's prompt contains the exact
        feedback text from the reviewer.
        """
        # Cycle 1: builder implements, sanity passes, reviewer requests changes
        stub_cli.add(
            role="author",
            output="Implemented feature.",
            side_effect=_make_file_change(),
        )
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=_REQUEST_CHANGES_JSON)

        # Cycle 2: builder applies fixes, sanity passes, reviewer approves
        stub_cli.add(
            role="author",
            output="Added type annotations.",
            side_effect=_make_file_change("feature.py", "def f() -> None: pass\n"),
        )
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=_APPROVED_JSON)

        # Commit
        stub_cli.add(
            role="builder",
            output="Committed.",
            side_effect=_do_commit,
        )

        orch = Orchestrator(max_tasks=1)
        try:
            with stub_cli.patch(orch):
                exit_code = orch.run()
        finally:
            orch.cleanup()

        assert exit_code == 0, f"Expected exit 0, got {exit_code}"

        # Filter to author-role calls; the second one is the fix-cycle prompt
        author_calls = [c for c in stub_cli.calls if c.role == "author"]
        assert len(author_calls) >= 2, (
            f"Expected at least 2 author-role calls, got {len(author_calls)}"
        )

        second_author_prompt = author_calls[1].prompt
        assert "The implementation needs fixes." in second_author_prompt
        assert second_author_prompt.count("feature.py:1: missing type annotations") == 1, (
            "Expected the reviewer finding to appear exactly once in the second builder prompt.\n"
            f"Prompt snippet: {second_author_prompt[:500]!r}"
        )
        assert "Add a regression test for the failing input." in second_author_prompt

    def test_continue_after_review_cycle_limit(self, stub_cli: StubCli, temp_repo: Path) -> None:
        tasklist = temp_repo / ".millstone" / "tasklist.md"
        first_task = (
            "- [ ] Task 1: Do something\n"
            "  - ID: pinned-task\n"
            "  **Acceptance criteria:**\n"
            "    - Preserve behavior for the original input.\n"
        )
        later_task = (
            "- [ ] Task 2: Do another thing\n"
            "  - ID: later-task\n"
            "  **Acceptance criteria:**\n"
            "    - Only the later task changes its output.\n"
        )
        tasklist.write_text(first_task + "\n" + later_task, encoding="utf-8")
        stub_cli.add(role="author", side_effect=_make_file_change(), output="Implemented.")
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=_REQUEST_CHANGES_JSON)

        first = Orchestrator(max_tasks=1, max_cycles=1)
        with stub_cli.patch(first):
            assert first.run() == 1

        state_path = temp_repo / ".millstone" / "state.json"
        checkpoint = state_path.read_bytes()
        tasklist_text = tasklist.read_text(encoding="utf-8")
        assert "- [ ] Task 1: Do something" in tasklist_text

        # A different pending task must never inherit the rejected working diff.
        calls_before_resume = len(stub_cli.calls)
        tasklist.write_text(tasklist_text.replace("Do something", "New task"), encoding="utf-8")
        mismatched = Orchestrator(max_tasks=1, max_cycles=1, continue_run=True)
        with stub_cli.patch(mismatched):
            assert mismatched.run() == 1
        assert len(stub_cli.calls) == calls_before_resume
        assert state_path.read_bytes() == checkpoint
        tasklist.write_text(later_task + "\n" + first_task, encoding="utf-8")

        finish_code = _make_file_change(content="def f() -> None: pass\n")

        def revise(repo: Path):
            finish_code(repo)
            content = tasklist.read_text(encoding="utf-8")
            tasklist.write_text(content.replace("- [ ] Task 1:", "- [x] Task 1:"), encoding="utf-8")

        stub_cli.add(
            role="author",
            output="Revised.",
            side_effect=revise,
        )
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=_APPROVED_JSON)
        stub_cli.add(role="builder", output="Committed.", side_effect=_do_commit)

        resumed = Orchestrator(max_tasks=1, max_cycles=1, continue_run=True)
        with (
            stub_cli.patch(resumed),
            patch.object(
                resumed._inner_loop_manager,
                "mechanical_checks",
                wraps=resumed._inner_loop_manager.mechanical_checks,
            ) as checks,
        ):
            assert resumed.run() == 0

        call = stub_cli.calls[calls_before_resume]
        assert call.role == "author"
        assert "- [ ] Task 1: Do something" in call.prompt
        assert "ID: pinned-task" in call.prompt
        assert "Preserve behavior for the original input." in call.prompt
        assert "Only the later task changes its output." not in call.prompt
        assert call.prompt.count("feature.py:1: missing type annotations") == 1
        review = next(
            call for call in stub_cli.calls[calls_before_resume:] if call.role == "reviewer"
        )
        assert review.prompt.startswith(call.prompt.split("\n\n---\n\n", 1)[0])
        checks.assert_called_once()
        assert checks.call_args.kwargs["skip_mechanical_checks"] is False
        assert not state_path.exists()
        assert tasklist.read_text(encoding="utf-8") == later_task + "\n" + first_task.replace(
            "- [ ]", "- [x]", 1
        )
        assert (temp_repo / "feature.py").read_text(encoding="utf-8") == "def f() -> None: pass\n"
        assert not resumed.git("status", "--porcelain").strip()

    @pytest.mark.parametrize("started_repair", [False, True])
    def test_continue_task_repair(
        self, stub_cli: StubCli, temp_repo: Path, started_repair: bool
    ) -> None:
        impossible = json.dumps(
            {
                "status": "TASK_IMPOSSIBLE",
                "review": "The task requires incompatible changes.",
                "summary": "Contradictory requirements",
                "impossible_condition": "Legacy behavior must both remain and be removed.",
                "tasklist_fix_recommendation": "Preserve legacy behavior pending a follow-up.",
            }
        )
        proposal = json.dumps(
            {
                "title": "Preserve legacy behavior pending a follow-up.",
                "acceptance_criteria": ["Legacy behavior remains available."],
            }
        )
        stub_cli.add(role="author", side_effect=_make_file_change(), output="Attempted.")
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=impossible)
        if started_repair:
            stub_cli.add(role="author", output="Repaired scope.")
            stub_cli.add(role="author", output=proposal)
            stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
            stub_cli.add(role="reviewer", output=_REQUEST_CHANGES_JSON)

        first = Orchestrator(
            max_tasks=1, max_cycles=2, allow_tasklist_fix=started_repair, quiet=True
        )
        with stub_cli.patch(first):
            assert first.run() == 1

        calls_before_resume = len(stub_cli.calls)
        state_path = temp_repo / ".millstone" / "state.json"
        checkpoint = state_path.read_bytes()
        withhold = Orchestrator(max_tasks=1, continue_run=True, quiet=True)
        with stub_cli.patch(withhold):
            assert withhold.run() == 1
        assert len(stub_cli.calls) == calls_before_resume
        assert state_path.read_bytes() == checkpoint

        tasklist = temp_repo / ".millstone" / "tasklist.md"

        stub_cli.add(
            role="author",
            output="Repaired scope and implementation.",
            side_effect=_make_file_change(content="def f() -> None: pass\n"),
        )
        stub_cli.add(role="author", output=proposal)
        stub_cli.add(role="sanity", output=_SANITY_OK_JSON)
        stub_cli.add(role="reviewer", output=_APPROVED_JSON)
        stub_cli.add(role="builder", output="Committed.", side_effect=_do_commit)

        resumed = Orchestrator(
            max_tasks=1, max_cycles=1, continue_run=True, allow_tasklist_fix=True, quiet=True
        )
        with stub_cli.patch(resumed):
            assert resumed.run() == 0

        revision, repair, _, review, _ = stub_cli.calls[calls_before_resume:]
        assert "## Tasklist Repair Mode" in revision.prompt
        assert "Legacy behavior must both remain and be removed." in repair.prompt
        assert "## Tasklist Repair Review" in review.prompt
        if started_repair:
            assert "feature.py:1: missing type annotations" in revision.prompt
        assert "- [x] **Preserve legacy behavior pending a follow-up.**" in tasklist.read_text(
            encoding="utf-8"
        )
        assert not state_path.exists()


class TestPerRoleCliDispatch:
    """Correct binary is invoked per role when cli_builder != cli_reviewer."""

    @pytest.mark.parametrize(
        "empty_first,at_sanity", [(False, False), (True, False), (False, True)]
    )
    def test_claude_quota_failure_stops_before_review(
        self, temp_repo, monkeypatch, capsys, empty_first, at_sanity
    ):
        claude = temp_repo / "claude-fixture"
        codex = temp_repo / "codex-fixture"
        monkeypatch.setenv("MILLSTONE_CLAUDE_EXECUTABLE", str(claude))
        monkeypatch.setenv("MILLSTONE_CODEX_EXECUTABLE", str(codex))
        reset_notice = "You've hit your 5-hour limit · resets 3:20pm (America/Los_Angeles)"
        error = json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": reset_notice,
                "session_id": "unusable-session",
            }
        )
        calls = []

        def mock_run(cmd, **kwargs):
            if Path(cmd[0]) == claude:
                calls.append(cmd)
                if at_sanity and len(calls) == 1:
                    _make_file_change()(temp_repo)
                    output = "Implemented the selected feature and staged it for mechanical checks."
                else:
                    output = "" if empty_first and len(calls) == 1 else error
                return MagicMock(returncode=0, stdout=output, stderr="")
            if Path(cmd[0]) == codex:
                pytest.fail("A provider failure must stop the run before review")
            return _original_subprocess_run(cmd, **kwargs)

        tasklist = temp_repo / ".millstone" / "tasklist.md"
        original_tasks = tasklist.read_bytes()
        orch = Orchestrator(
            cli_builder="claude", cli_reviewer="codex", max_tasks=1, retry_on_empty_response=True
        )
        with patch.object(orch, "preflight_checks"), patch("subprocess.run", side_effect=mock_run):
            assert orch.run() == 1

        assert len(calls) == (2 if empty_first or at_sanity else 1)
        assert reset_notice in capsys.readouterr().out
        assert orch._last_agent_session_id is None
        assert tasklist.read_bytes() == original_tasks

    def test_per_role_cli_dispatch(self, temp_repo: Path, monkeypatch) -> None:
        """Codex builds in its sandbox, Claude reviews, and Millstone commits."""
        for binary in ("claude", "codex"):
            monkeypatch.setenv(f"MILLSTONE_{binary.upper()}_EXECUTABLE", str(temp_repo / binary))

        def mock_run(cmd, **kwargs):
            binary = Path(cmd[0]).name
            if binary in ("claude", "codex") and cmd[1:] == ["--version"]:
                return MagicMock(stdout=f"{binary} test fixture", stderr="", returncode=0)

            if binary == "claude":
                schema = json.loads(cmd[cmd.index("--json-schema") + 1])
                output = _APPROVED_JSON if "review" in schema["properties"] else _SANITY_OK_JSON
                return MagicMock(stdout=output, stderr="", returncode=0)
            if binary == "codex":
                assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
                assert "--json" in cmd
                assert kwargs["input"].startswith("## Pinned Task\n\nID: ")
                (Path(kwargs["cwd"]) / "feature.py").write_text("def f(): pass\n", encoding="utf-8")
                return MagicMock(
                    stdout='{"type":"item.completed","item":{"type":"agent_message",'
                    '"text":"Implemented feature."}}\n',
                    stderr="",
                    returncode=0,
                )
            return _original_subprocess_run(cmd, **kwargs)

        orch = Orchestrator(
            cli_builder="codex",
            cli_reviewer="claude",
            max_tasks=1,
            repo_dir=temp_repo,
        )
        try:
            original_head = orch.git("rev-parse", "HEAD", check=True)
            with patch("subprocess.run", side_effect=mock_run):
                exit_code = orch.run()
            assert exit_code == 0
            assert orch.git("rev-parse", "HEAD^", check=True) == original_head
            assert orch.git("show", "HEAD:feature.py", check=True) == "def f(): pass\n"
            assert "Generated with millstone orchestrator" in orch.git(
                "log", "-1", "--format=%B", check=True
            )
            assert not orch.git("status", "--porcelain", check=True).strip()
        finally:
            orch.cleanup()


class TestDryRunNoUnresolvedTokens:
    """--dry-run output must not contain any unresolved {{...}} template tokens."""

    def test_dry_run_no_unresolved_tokens(self, temp_repo: Path, capsys) -> None:
        """
        Run Orchestrator(dry_run=True).run_dry_run() and capture stdout.

        Assert that no {{UPPER_SNAKE_CASE}} tokens remain in the output.
        Dry-run output contains no injected user task text, so a full scan
        is safe (no exclusions needed).
        """
        orch = Orchestrator(dry_run=True)
        try:
            exit_code = orch.run_dry_run()
        finally:
            orch.cleanup()

        assert exit_code == 0, f"Expected exit 0 from dry-run, got {exit_code}"

        captured = capsys.readouterr()
        tokens = re.findall(r"\{\{[A-Z][A-Z0-9_]*\}\}", captured.out)
        assert not tokens, (
            f"Unresolved template tokens found in dry-run output: {tokens}\n"
            f"Output snippet: {captured.out[:500]!r}"
        )
