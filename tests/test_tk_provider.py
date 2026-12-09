import os
import shutil
import subprocess

import pytest

from millstone.artifact_providers.registry import get_tasklist_provider
from millstone.artifact_providers.tk import TkTasklistProvider
from millstone.artifacts.models import (
    Design,
    DesignStatus,
    Opportunity,
    OpportunityStatus,
    TasklistItem,
    TaskStatus,
)
from millstone.runtime.orchestrator import Orchestrator, PreflightError


def test_native_tickets_are_selected_by_priority_and_dependency(tmp_path, monkeypatch):
    monkeypatch.delenv("TICKETS_DIR", raising=False)
    provider = get_tasklist_provider(
        "tk", {"repo_dir": str(tmp_path), "filter": {"labels": ["millstone"]}}
    )
    assert isinstance(provider, TkTasklistProvider)
    assert provider.list_tasks() == []
    provider.append_tasks(
        [
            TasklistItem("tk-first", "First ready item", TaskStatus.todo),
            TasklistItem("tk-blocked", "Higher priority but blocked", TaskStatus.todo),
            TasklistItem("tk-last", "Later ready item", TaskStatus.in_progress),
        ]
    )
    prerequisite = provider.path / "tk-outside-scope.md"
    prerequisite.write_text("---\nid: tk-outside-scope\nstatus: open\n---\n# Prerequisite\n")
    blocked = provider.path / "tk-blocked.md"
    blocked.write_text(
        blocked.read_text()
        .replace("deps: []", "deps: [tk-outside-scope]")
        .replace("priority: 2", "priority: 0")
    )

    assert [(task.task_id, task.status) for task in provider.list_tasks()] == [
        ("tk-blocked", TaskStatus.blocked),
        ("tk-first", TaskStatus.todo),
        ("tk-last", TaskStatus.in_progress),
    ]
    assert [task.task_id for task in provider.list_ready_tasks()] == ["tk-first", "tk-last"]

    provider.update_task_status("tk-outside-scope", TaskStatus.done)
    assert [task.task_id for task in provider.list_ready_tasks()] == [
        "tk-blocked",
        "tk-first",
        "tk-last",
    ]


def test_update_preserves_native_ticket_fields_and_notes(tmp_path):
    provider = TkTasklistProvider(tmp_path)
    ticket = tmp_path / "tk-one.md"
    ticket.write_text(
        "---\nid: tk-one\nstatus: in_progress\ndeps: [tk-prerequisite]\n"
        "tags: [work]\nassignee: Alex\ncustom: keep\n---\n# Original title\n\n"
        "Original description.\n\n- Tests: old check\n\n"
        "## Design\n\nKeep this.\n\n## Acceptance Criteria\n\n- Old check\n\n"
        "## Notes\n\nKeep these notes.\n",
        encoding="utf-8",
    )
    original = provider.get_task("tk-one")
    assert original is not None
    assert original.status == TaskStatus.blocked
    assert original.acceptance_criteria == ["Old check"]

    provider.update_task(
        TasklistItem(
            "tk-one",
            "Repaired title",
            original.status,
            design_ref="approved-design",
            opportunity_ref="origin",
            risk="high",
            tests="pytest tests/test_example.py",
            criteria="Pass the new check",
            acceptance_criteria=["New check"],
            context="spec.md",
        )
    )
    content = ticket.read_text(encoding="utf-8")
    for value in (
        "status: in_progress",
        "deps: [tk-prerequisite]",
        "tags: [work]",
        "assignee: Alex",
        "custom: keep",
        "Original description.",
        "## Design\n\nKeep this.",
        "## Notes\n\nKeep these notes.",
    ):
        assert value in content
    assert "Old check" not in content
    assert "Tests: old check" not in content
    updated = provider.get_task("tk-one")
    assert updated is not None
    assert (updated.title, updated.risk, updated.context) == ("Repaired title", "high", "spec.md")
    assert updated.acceptance_criteria == ["New check"]

    provider.update_task_status("tk-one", TaskStatus.done)
    assert ticket.read_text(encoding="utf-8") == content.replace(
        "status: in_progress", "status: closed"
    )


def test_ticket_writes_and_planner_rollback_are_scoped(tmp_path):
    provider = TkTasklistProvider(tmp_path)
    existing = TasklistItem("tk-original", "Original", TaskStatus.todo)
    provider.append_tasks([existing])
    snapshot = provider.get_snapshot()
    proposed = TasklistItem("tk-proposed", "Proposed", TaskStatus.todo)

    with pytest.raises(FileExistsError):
        provider.append_tasks([proposed, existing])
    assert provider.get_task(proposed.task_id) is None
    with pytest.raises(KeyError):
        provider.update_task_status("../outside", TaskStatus.done)

    provider.append_tasks([proposed, TasklistItem("tk-unrelated", "Unrelated", TaskStatus.todo)])
    provider.update_task_status(existing.task_id, TaskStatus.done)
    provider.restore_snapshot(snapshot, created_task_ids={proposed.task_id})
    assert [(task.task_id, task.status) for task in provider.list_tasks()] == [
        ("tk-original", TaskStatus.done),
        ("tk-unrelated", TaskStatus.todo),
    ]


def test_configured_tk_provider_previews_and_validates_planned_tickets(
    temp_repo, monkeypatch, capsys
):
    monkeypatch.delenv("TICKETS_DIR", raising=False)
    (temp_repo / ".millstone" / "config.toml").write_text(
        'tasklist_provider = "tk"\n[tasklist_provider_options]\ntickets_dir = "tickets"\n'
    )
    orch = Orchestrator(repo_dir=temp_repo, dry_run=True)
    try:
        provider = orch._outer_loop_manager.tasklist_provider
        assert isinstance(provider, TkTasklistProvider)
        assert provider.path == (temp_repo / "tickets").resolve()
        provider.append_tasks(
            [TasklistItem("tk-plan", "Planned", TaskStatus.todo, raw="- Est. LoC: 99999")]
        )
        assert orch.run() == 0
        assert "Provider: tk" in capsys.readouterr().out
        validation = orch._outer_loop_manager._validate_generated_tasks(
            "", provider.get_snapshot(), new_task_ids=["tk-plan"]
        )
        assert not validation["valid"]
        assert "Estimated LoC (99999) exceeds maximum" in validation["violations_summary"]
        with pytest.raises(PreflightError, match="does not support --compact"):
            orch.run_compaction()
    finally:
        orch.cleanup()


def test_installed_tk_cli_interoperates_with_millstone(tmp_path):
    tk = shutil.which("tk")
    if not tk:
        pytest.skip("tk is not installed")

    tickets_dir = tmp_path / ".tickets"
    provider = TkTasklistProvider(tickets_dir)

    def run_tk(*args: str) -> str:
        return subprocess.run(
            [tk, "super", *args],
            cwd=tmp_path,
            env={**os.environ, "TICKETS_DIR": tickets_dir.as_posix()},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.strip()

    tk_id = run_tk("create", "A native ticket")
    task = provider.get_task(tk_id)
    assert task is not None and task.title == "A native ticket"
    provider.append_tasks([TasklistItem("tk-millstone", "Created by Millstone", TaskStatus.todo)])
    run_tk("dep", "tk-millstone", tk_id)
    assert [task.task_id for task in provider.list_ready_tasks()] == [tk_id]

    provider.update_task_status(tk_id, TaskStatus.done)
    assert "[closed]" not in run_tk("ready")
    assert "tk-millstone" in run_tk("ready")
    assert tk_id not in run_tk("ready")
    assert "# Created by Millstone" in run_tk("show", "tk-millstone")
    run_tk("close", "tk-millstone")
    assert provider.list_ready_tasks() == []


@pytest.mark.parametrize("approved", [True, False])
def test_tk_planning_uses_ticket_metadata_and_scoped_rollback(temp_repo, monkeypatch, approved):
    monkeypatch.delenv("TICKETS_DIR", raising=False)
    (temp_repo / ".millstone" / "config.toml").write_text('tasklist_provider = "tk"\n')
    orch = Orchestrator(repo_dir=temp_repo, max_cycles=1)
    try:
        manager = orch._outer_loop_manager
        provider = manager.tasklist_provider
        assert isinstance(provider, TkTasklistProvider)
        manager.opportunity_provider.write_opportunity(
            Opportunity(
                "ticket-planning", "Ticket planning", OpportunityStatus.identified, "Use tk"
            )
        )
        manager.design_provider.write_design(
            Design(
                "tk-plan",
                "Plan",
                DesignStatus.draft,
                "Design body",
                opportunity_ref="ticket-planning",
            )
        )

        def plan(prompt: str) -> str:
            assert "tk create" in prompt
            provider.append_tasks(
                [
                    TasklistItem(
                        "new-ticket",
                        "Implement one task",
                        TaskStatus.todo,
                        tests="pytest",
                        risk="low",
                        context="design.md",
                        acceptance_criteria=["Expected outcome"],
                        raw="- Est. LoC: 10",
                    )
                ]
            )
            return "Created one ticket."

        def review_plan(**kwargs):
            assert kwargs["proposed_task_ids"] == ["new-ticket"]
            provider.append_tasks(
                [TasklistItem("unrelated", "An independent task", TaskStatus.todo)]
            )
            return {"approved": approved}

        monkeypatch.setattr(manager, "review_plan", review_plan)
        result = manager._run_plan_impl(
            design_path="tk-plan",
            load_prompt_callback=orch.load_prompt,
            run_agent_callback=plan,
        )

        assert result["success"] is approved
        assert (provider.get_task("new-ticket") is not None) is approved
        assert provider.get_task("unrelated") is not None
        if approved:
            assert result["validation"]["valid"]
    finally:
        orch.cleanup()
