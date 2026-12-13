"""Regressions from the Powerhouse teaching workflow."""

import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from millstone.agent_providers import AntigravityProvider, CLIResult, CodexProvider
from millstone.artifact_providers.file import FileDesignProvider
from millstone.artifact_providers.tk import TkTasklistProvider
from millstone.artifacts.models import DesignStatus, TaskStatus
from millstone.loops.operator_checks import OperatorChecks
from millstone.loops.pipeline.cli import build_pipeline_from_args
from millstone.loops.pipeline.executor import PipelineExecutor
from millstone.loops.plan_draft import PlanDraft
from millstone.runtime.orchestrator import ConfigurationError, Orchestrator, main


def row(key, **overrides):
    return dict(
        {
            "id": key,
            "title": key,
            "description": "Implement fixture",
            "loc": 60,
            "tests": "pytest",
            "risk": "low",
            "criteria": "Result matches",
            "context": "lesson.py",
        },
        **overrides,
    )


def proposal(*tasks):
    return json.dumps(
        {
            "tasks": tasks,
            "prerequisites": [{"action": "Verify baseline", "blocks": ["board"]}],
            "post_release": ["Check device"],
        }
    )


def setup_plan(repo):
    work = repo / ".millstone"
    (work / "config.toml").write_text(
        'tasklist_provider="tk"\n[tasklist_provider_options]\ntickets_dir="queue"\n'
    )
    (work / "designs").mkdir()
    (work / "designs/pilot.md").write_text(
        "# Design: Pilot\nStatus: approved (Mark, 2026-12-12)\nDeliver a lesson."
    )
    return work


def test_rejected_revision_invalid_status_resume_and_operator_confirmation(temp_repo, monkeypatch):
    work = setup_plan(temp_repo)
    note = work / "context/gates/keep.md"
    note.parent.mkdir(parents=True)
    note.write_bytes(b"original")
    source = temp_repo / "README.md"
    provider = TkTasklistProvider(temp_repo / "queue")
    provider.path.mkdir()
    existing = provider.path / "other.md"
    existing.write_bytes(b"---\nid: other\nstatus: open\npriority: 0\n---\n# Unrelated\n")
    original = {p: p.read_bytes() for p in (source, note, existing)}
    outputs = iter(
        [
            proposal(row("board"), row("phone")),
            '{"verdict":"NEEDS_REVISION","feedback":["Remove manual work"],"out_of_scope_task_ids":["phone"]}',
            proposal(row("board", status="blocked")),
            proposal(row("board"), row("render", deps=["board"]), row("independent")),
            '{"verdict":"APPROVED","score":10}',
        ]
    )
    observed = []

    def dispatch(self, prompt, *, cwd, role, read_only):
        assert cwd != temp_repo and read_only
        assert (cwd / "README.md").read_bytes() == original[source]
        (cwd / "README.md").unlink()
        for path in (note, existing):
            (cwd / path.relative_to(temp_repo)).unlink(missing_ok=True)
        assert [t.task_id for t in provider.list_ready_tasks()] == ["other"]
        observed.append((role, prompt))
        return next(outputs)

    monkeypatch.setattr(Orchestrator, "run_agent", dispatch)
    first = Orchestrator(max_cycles=1)
    pipeline, items = build_pipeline_from_args(
        SimpleNamespace(plan=".millstone/designs/pilot.md", through=None),
        {"approve_plans": True},
        first,
    )
    assert PipelineExecutor(pipeline, first).run(initial_items=items) == 1
    state = first.load_state()["outer_loop"]["pipeline_checkpoint"]
    root = work / "plans" / state["items"][0]["metadata"]["draft_id"]
    assert state["completed_stage"] == "plan_partial"
    assert (root / "review.json").exists()
    second = Orchestrator(continue_run=True)
    assert second.run() == 0
    assert "Remove manual work" in observed[2][1]
    assert "board: invalid new status" in observed[3][1]
    assert "open, in_progress and closed" in observed[3][1]
    assert [role for role, _ in observed] == ["author", "reviewer", "author", "author", "reviewer"]
    checkpoint = second.load_state()["outer_loop"]["pipeline_checkpoint"]
    assert checkpoint["completed_stage"] == "plan"
    assert Path(checkpoint["pending_mcp_syncs"][0]["staging_file"]) == root
    assert [t.task_id for t in provider.list_tasks()] == ["other"]
    assert Orchestrator(continue_run=True).run() == 0
    assert not (work / "state.json").exists()
    assert {t.task_id for t in provider.list_tasks()} == {"other", "board", "render", "independent"}
    assert provider.get_task("render").status == TaskStatus.blocked
    assert {p: p.read_bytes() for p in original} == original
    checks = OperatorChecks(work)
    (token,) = checks.pending(provider.path)
    orch = Orchestrator()
    orch._approved_task_ids = ("board", "render", "independent")
    assert orch._next_ready_task().task_id == "independent"
    assert orch._operator_blocked_ids() == {"board", "render"}
    monkeypatch.setattr(sys, "argv", ["millstone", "--confirm-prerequisite", token])
    main()
    fresh = Orchestrator()
    fresh._approved_task_ids = orch._approved_task_ids
    assert fresh._next_ready_task().task_id == "board"
    assert not checks.pending(provider.path)


def test_malformed_status_exhaustion_and_strict_live_read(temp_repo, monkeypatch):
    work = setup_plan(temp_repo)
    orch = Orchestrator(task_constraints={"max_split_attempts": 1})
    with patch.object(
        orch, "run_agent", return_value=proposal(row("board", status="blocked"))
    ) as call:
        result = orch.run_plan(".millstone/designs/pilot.md")
    assert not result["success"] and call.call_count == 2
    assert "board: invalid new status" in result["error"]
    assert (work / "plans" / result["draft_id"] / "invalid-response.txt").exists()
    live = orch._outer_loop_manager.tasklist_provider
    assert not live.list_tasks()
    live.path.mkdir()
    (live.path / "bad.md").write_text("---\nid: bad\nstatus: blocked\n---\n# Bad\n")
    with pytest.raises(ValueError, match="Invalid tk ticket status"):
        live.list_tasks()


@pytest.mark.parametrize("canonical", [True, False])
@pytest.mark.parametrize(
    "value,accepted",
    [
        ("approved", True),
        ("approved (Mark, 2026-12-12)", True),
        ("approved pending review", False),
        ("unsure", False),
    ],
)
def test_status_annotations(tmp_path, canonical, value, accepted, capsys):
    path = tmp_path / "note.md"
    text = (
        f"- **status**: {value}\n---\nBody"
        if canonical
        else f"# Design: Note\nStatus: {value}\nBody"
    )
    path.write_text(text)
    provider = FileDesignProvider(tmp_path)
    design = provider.get_design("note")
    if accepted:
        assert design.status == DesignStatus.approved
        provider.update_design_status("note", DesignStatus.approved)
        assert path.read_text() == text
    else:
        assert design.status == DesignStatus.draft
        assert "Unrecognized design status" in capsys.readouterr().out


def test_tk_header_and_status_filter(temp_repo, capsys, monkeypatch):
    work = setup_plan(temp_repo)
    with (work / "config.toml").open("a") as stream:
        stream.write('[tasklist_filter]\nlabels=["pilot"]\n')
    (work / "tasklist.md").unlink()
    orch = Orchestrator()
    live = orch._outer_loop_manager.tasklist_provider
    draft = PlanDraft.create(work, live)
    draft.accept_response(json.dumps({"tasks": [row("one"), row("two", deps=["one"])]}))
    draft.publish(draft.fingerprint(), ["one", "two"])
    (live.path / "extra.md").write_text("---\nid: extra\nstatus: open\n---\n# Extra\n")
    assert "tk " in orch._get_task_source() and "queue" in orch._get_task_source()
    monkeypatch.setattr(sys, "argv", ["millstone", "--status"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert "Ready: 1 | Blocked: 1 | Closed: 0" in text
    assert "tasklist.md" not in text


@pytest.mark.parametrize("policy", [None, "*.tmp\n", "/.millstone/\n"])
def test_git_exclude(temp_repo, policy):
    path = temp_repo / ".gitignore"
    if policy is None:
        path.unlink()
    else:
        path.write_text(policy)
    before = subprocess.check_output(["git", "diff"])
    for _ in range(2):
        Orchestrator()
    assert subprocess.check_output(["git", "diff"]) == before
    assert path.exists() == (policy is not None)
    assert subprocess.run(["git", "check-ignore", "-q", ".millstone/"]).returncode == 0
    assert (temp_repo / ".git/info/exclude").read_text().count("/.millstone/") == int(
        policy != "/.millstone/\n"
    )


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
def test_redirected_output(encoding, errors, monkeypatch):
    from millstone.runtime import orchestrator

    def emit():
        Orchestrator._print_failure_summary(
            SimpleNamespace(quiet=False, log_file="test.log"),
            "Lesson \u79d1",
            "test \u2717",
            None,
            error="Max cycles",
        )
        print("success \u2713 \u2500 \u79d1")
        print("failure \u2717", file=sys.stderr)
        raise SystemExit(7)

    streams = [
        io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors=errors, write_through=True)
        for _ in range(2)
    ]
    monkeypatch.setattr(sys, "stdout", streams[0])
    monkeypatch.setattr(sys, "stderr", streams[1])
    monkeypatch.setattr(orchestrator, "_main", emit)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 7
    assert b"\\u2501" not in streams[0].buffer.getvalue()
    assert "Reason: Max cycles" in streams[0].buffer.getvalue().decode(encoding)
    assert "success" in streams[0].buffer.getvalue().decode(encoding)
    assert "failure" in streams[1].buffer.getvalue().decode(encoding)
    if encoding == "utf-8":
        assert "\u2713" in streams[0].buffer.getvalue().decode()


def test_effort_and_analyzer_routing(temp_repo, monkeypatch):
    (temp_repo / ".millstone/config.toml").write_text(
        'model_analyzer="analysis"\neffort_analyzer="low"\neffort_reviewer="medium"\neffort_builder="high"\n'
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "millstone",
            "--cli",
            "antigravity",
            "--cli-reviewer",
            "codex",
            "--effort-reviewer",
            "xhigh",
        ],
    )

    def run(self):
        for role in ("analyzer", "author", "reviewer", "sanity"):
            self.run_agent("check", role=role)
        return 0

    result = CLIResult("ok", 0, "verified response with sufficient detail for the command", "")
    with (
        patch.object(Orchestrator, "run", run),
        patch.object(AntigravityProvider, "run", return_value=result) as agy,
        patch.object(CodexProvider, "run", return_value=result) as codex,
        pytest.raises(SystemExit),
    ):
        main()
    assert agy.call_args_list[0].kwargs["model"] == "analysis"
    assert [call.kwargs.get("effort") for call in agy.call_args_list] == ["low", "high", None]
    assert codex.call_args.kwargs["effort"] == "xhigh"
    assert 'model_reasoning_effort="xhigh"' in CodexProvider().build_command("test", effort="xhigh")
    assert "--effort" in AntigravityProvider().build_command("test", effort="high")
    assert "--effort" not in AntigravityProvider().build_command("test")
    with pytest.raises(ConfigurationError, match="unsupported"):
        Orchestrator(cli="claude").run_agent("test", role="analyzer")
    with pytest.raises(ConfigurationError, match="Invalid effort"):
        Orchestrator(cli="codex", role_efforts={"builder": "max"}).run_agent("test", role="author")


def test_twenty_five_tickets_stay_private_until_human_approval(temp_repo, monkeypatch):
    import os
    import shutil

    setup_plan(temp_repo)
    live = TkTasklistProvider(temp_repo / "queue")
    live.path.mkdir()
    original = live.path / "existing.md"
    original.write_text("---\nid: existing\nstatus: open\npriority: 1\ndeps: []\n---\n# Existing\n")
    tk = shutil.which("tk")

    def inspect_queue():
        if tk:
            result = subprocess.check_output(
                [tk, "super", "ready"],
                text=True,
                env={**os.environ, "TICKETS_DIR": live.path.as_posix()},
            )
            assert "existing" in result and "candidate-" not in result
        assert [
            t.task_id
            for t in Orchestrator(quiet=True)._outer_loop_manager.tasklist_provider.list_tasks()
        ] == ["existing"]

    ids = [f"candidate-{i}" for i in range(25)]
    data = json.dumps({"tasks": [row(key) for key in ids]})
    outputs = iter(
        [
            data,
            '{"verdict":"NEEDS_REVISION","feedback":["Clarify the tests"]}',
            data,
            '{"verdict":"APPROVED"}',
        ]
    )

    def agent(self, prompt, **kwargs):
        inspect_queue()
        return next(outputs)

    monkeypatch.setattr(Orchestrator, "run_agent", agent)
    orch = Orchestrator(max_cycles=1)
    pipeline, items = build_pipeline_from_args(
        SimpleNamespace(plan=".millstone/designs/pilot.md", through=None),
        {"approve_plans": True},
        orch,
    )
    assert PipelineExecutor(pipeline, orch).run(initial_items=items) == 1
    inspect_queue()
    assert Orchestrator(continue_run=True).run() == 0
    inspect_queue()
    assert Orchestrator(continue_run=True).run() == 0
    assert {t.task_id for t in live.list_tasks()} == {"existing", *ids}


def test_split_rejects_invalid_status_before_review(temp_repo):
    setup_plan(temp_repo)
    orch = Orchestrator(approve_plans=False)
    with patch.object(
        orch,
        "run_agent",
        side_effect=[
            proposal(row("board", loc=900)),
            proposal(row("board", status="waiting")),
            proposal(row("board")),
            '{"verdict":"APPROVED"}',
        ],
    ) as run:
        result = orch.run_plan(".millstone/designs/pilot.md")
    assert result["success"]
    assert "900" in run.call_args_list[1].args[0]
    assert "waiting" in run.call_args_list[2].args[0]
    assert [c.kwargs["role"] for c in run.call_args_list] == [
        "author",
        "author",
        "author",
        "reviewer",
    ]


def test_no_planning_dispatch_for_unsupported_reviewer(temp_repo):
    setup_plan(temp_repo)
    orch = Orchestrator(cli_builder="codex", cli_reviewer="opencode")
    with (
        patch.object(orch, "run_agent") as run,
        pytest.raises(ConfigurationError, match="unsupported"),
    ):
        orch.run_plan(".millstone/designs/pilot.md")
    run.assert_not_called()


def test_read_only_launch_overrides_write_modes():
    from millstone.agent_providers import ClaudeProvider

    codex = CodexProvider(yolo=True).build_command("prompt", workspace_write=True, read_only=True)
    assert "--yolo" not in codex and codex[codex.index("--sandbox") + 1] == "read-only"
    claude = ClaudeProvider().build_command("prompt", read_only=True)
    assert (
        "--dangerously-skip-permissions" not in claude
        and claude[claude.index("--tools") + 1] == "Read,Grep,Glob"
    )
    agy = AntigravityProvider().build_command("prompt", read_only=True)
    assert "--sandbox" in agy and agy[agy.index("--mode") + 1] == "plan"


def test_analyzer_override_and_fallback(temp_repo):
    result = CLIResult("ok", 0, "The analyzer found no reproducible issue in this checkout.", "")
    with patch.object(CodexProvider, "run", return_value=result) as run:
        orch = Orchestrator(
            cli="codex", model_builder="author", model_reviewer="check", model_analyzer="scan"
        )
        for role in ("author", "reviewer", "analyzer", "sanity"):
            orch.run_agent("check", role=role)
        Orchestrator(cli="codex").run_agent("scan", role="analyzer")
        assert [call.kwargs["model"] for call in run.call_args_list] == [
            "author",
            "check",
            "scan",
            None,
            None,
        ]


def test_linked_checkout_excludes_locally(temp_repo):
    from millstone.runtime.locks import AdvisoryLock
    from millstone.runtime.worktree import WorktreeManager

    manager = WorktreeManager(
        repo_dir=temp_repo,
        worktree_root=temp_repo / ".millstone/worktrees",
        git_lock=AdvisoryLock(temp_repo / ".millstone/locks/git.lock"),
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    checkout = manager.create_task_worktree("exclude-test", head)
    ignore = checkout / ".gitignore"
    ignore.write_bytes(b"*.pyc\n")
    for _ in range(2):
        Orchestrator(repo_dir=checkout, quiet=True)
    assert ignore.read_bytes() == b"*.pyc\n"
    assert (
        subprocess.run(["git", "check-ignore", "-q", ".millstone/"], cwd=checkout).returncode == 0
    )
    assert (temp_repo / ".git/info/exclude").read_text().count("/.millstone/") == 1


def test_markdown_rejection_and_late_edit_survive_resume(temp_repo, monkeypatch):
    work = temp_repo / ".millstone"
    (work / "designs").mkdir()
    (work / "designs/change.md").write_text("# Design: Change\nStatus: reviewed\n")
    path = work / "tasklist.md"
    path.write_bytes(b"- [ ] A\n- [ ] B\n")
    late = b"- [ ] B\n- [ ] Late\n- [ ] A\n"
    outputs = iter(
        [
            json.dumps({"tasks": [row("fix")]}),
            '{"verdict":"NEEDS_REVISION","feedback":["Cover zero"]}',
            json.dumps({"tasks": [row("fix", criteria="Cover zero")]}),
            '{"verdict":"APPROVED"}',
        ]
    )

    def dispatch(self, prompt, **kwargs):
        if kwargs["role"] == "reviewer" and path.read_bytes() != late:
            path.write_bytes(late)
        return next(outputs)

    monkeypatch.setattr(Orchestrator, "run_agent", dispatch)
    orch = Orchestrator(max_cycles=1)
    pipeline, items = build_pipeline_from_args(
        SimpleNamespace(plan=".millstone/designs/change.md", through=None),
        {"approve_plans": True},
        orch,
    )
    assert PipelineExecutor(pipeline, orch).run(initial_items=items) == 1
    assert path.read_bytes() == late
    assert Orchestrator(continue_run=True).run() == 0
    assert path.read_bytes() == late
    assert Orchestrator(continue_run=True).run() == 0
    assert path.read_bytes().startswith(late)
    assert path.read_bytes().count(b"ID: fix") == 1 and b"Cover zero" in path.read_bytes()


def test_multidesign_partial_resume_defers_all_publication(temp_repo, monkeypatch):
    from millstone.loops.pipeline.stage import HandoffKind, StageItem

    work = setup_plan(temp_repo)
    (work / "designs/next.md").write_text("# Design: Next\nStatus: approved\n")
    orch = Orchestrator(max_cycles=1)
    pipeline, items = build_pipeline_from_args(
        SimpleNamespace(plan=".millstone/designs/pilot.md", through=None),
        {"approve_plans": True},
        orch,
    )
    ref = ".millstone/designs/next.md"
    items.append(StageItem(HandoffKind.DESIGN, ref, ref))
    responses = iter(
        [
            json.dumps({"tasks": [row("one")]}),
            '{"verdict":"APPROVED"}',
            json.dumps({"tasks": [row("two")]}),
            '{"verdict":"NEEDS_REVISION","feedback":["fix"]}',
            json.dumps({"tasks": [row("two")]}),
            '{"verdict":"APPROVED"}',
        ]
    )

    def run(self, *args, **kwargs):
        assert not (temp_repo / "queue").exists()
        return next(responses)

    monkeypatch.setattr(Orchestrator, "run_agent", run)
    assert PipelineExecutor(pipeline, orch).run(initial_items=items) == 1
    assert Orchestrator(continue_run=True).run() == 0
    assert not (temp_repo / "queue").exists()
    assert Orchestrator(continue_run=True).run() == 0
    assert {t.task_id for t in TkTasklistProvider(temp_repo / "queue").list_tasks()} == {
        "one",
        "two",
    }
