"""Opt-in installed-release checks with real Codex planner, reviewer, and builder sessions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from millstone.artifact_providers.file import FileTasklistProvider
from millstone.artifact_providers.tk import TkTasklistProvider
from millstone.artifacts.models import TaskStatus
from millstone.artifacts.tasklist import TasklistManager

pytestmark = pytest.mark.real_cli(provider="codex")


def _run(repo: Path, command: list[str], *, log: str | None = None) -> str:
    result = subprocess.run(
        command,
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=600,
    )
    if log:
        (repo / ".millstone" / log).write_text(result.stdout + result.stderr, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _git(repo: Path, *args: str) -> str:
    return _run(repo, ["git", *args])


def _millstone(repo: Path, *args: str, log: str) -> str:
    executable = os.environ.get("MILLSTONE_RELEASE_EXE", "millstone")
    return _run(repo, [executable, *args], log=log)


def _setup(repo: Path, *, provider: str, design: str) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Millstone release smoke test")
    _git(repo, "config", "user.email", "millstone-release@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitignore").write_text("/.millstone/\n/.tickets/\n__pycache__/\n", encoding="utf-8")
    instructions = "Run `python -m unittest -q` for verification.\n"
    (repo / "AGENTS.md").write_text(instructions, encoding="utf-8")
    work = repo / ".millstone"
    (work / "designs").mkdir(parents=True)
    (work / "config.toml").write_text(
        f'tasklist_provider = "{provider}"\napprove_plans = true\n'
        '[tasklist_provider_options]\ntickets_dir = ".tickets"\n',
        encoding="utf-8",
    )
    (work / "designs" / "smoke.md").write_text(
        "# Release smoke test\n\n- **design_id**: smoke\n- **title**: Release smoke test\n"
        "- **status**: reviewed\n\n---\n\n" + design,
        encoding="utf-8",
    )


def _approve_plan(repo: Path, *, limit: int) -> list[str]:
    before = _git(repo, "rev-parse", "HEAD")
    _millstone(repo, "--version", log="version.log")
    output = _millstone(
        repo,
        "--plan",
        ".millstone/designs/smoke.md",
        "--through",
        "execute",
        "--cli",
        "codex",
        "--max-tasks",
        str(limit),
        log="plan.log",
    )
    assert "APPROVAL GATE" in output, output
    state = json.loads((repo / ".millstone" / "state.json").read_text(encoding="utf-8"))
    checkpoint = state["outer_loop"]["pipeline_checkpoint"]
    assert checkpoint["completed_stage"] == "plan"
    assert _git(repo, "rev-parse", "HEAD") == before
    return checkpoint["items"][0]["metadata"]["approved_task_ids"]


def _verify_commit(repo: Path, initial: str, files: set[str]) -> str:
    head = _git(repo, "rev-parse", "HEAD")
    assert _git(repo, "rev-parse", "HEAD^") == initial
    assert set(_git(repo, "diff", "--name-only", initial, head).splitlines()) == files
    assert _git(repo, "status", "--porcelain") == ""
    _run(repo, [sys.executable, "-m", "unittest", "-q"], log="tests.log")
    return head


def _record(repo: Path, approved: list[str], completed: list[str], commit: str) -> None:
    report = {
        "version": (repo / ".millstone" / "version.log").read_text(encoding="utf-8").strip(),
        "approved_ids": approved,
        "completed_ids": completed,
        "commit": commit,
        "tests": (repo / ".millstone" / "tests.log").read_text(encoding="utf-8").strip(),
    }
    (repo / ".millstone" / "release-smoke.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps(report))


def test_real_release_resumes_timeout_plan_after_backlog_reorder(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        provider="file",
        design="""## Scope

One lookup contract in `config_loader.py` and `test_config_loader.py`.
Use one task for the implementation and its regressions.

## Success criteria and verification

Check `timeout_seconds` by key presence before falling back to `timeout`, then `30`.
Extend the existing tests and run `python -m unittest -q` with all seven cases: canonical-only 12 and 0,
both keys with legacy 5 and canonical 12 or 0, legacy-only 5 and 0, and neither key.
Preserve the function signature. Leave unrelated backlog tasks pending.
""",
    )
    (tmp_path / "config_loader.py").write_text(
        'def read_timeout(settings):\n    return settings.get("timeout", 30)\n', encoding="utf-8"
    )
    (tmp_path / "test_config_loader.py").write_text(
        "import unittest\n\nfrom config_loader import read_timeout\n\n\n"
        "class TimeoutTests(unittest.TestCase):\n"
        '    def test_legacy(self):\n        self.assertEqual(read_timeout({"timeout": 5}), 5)\n\n'
        "    def test_default(self):\n        self.assertEqual(read_timeout({}), 30)\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Seed timeout smoke test")
    initial = _git(tmp_path, "rev-parse", "HEAD")
    tasklist = tmp_path / ".millstone" / "tasklist.md"
    unrelated = "- [ ] Create unrelated.txt with a housekeeping note\n  - ID: unrelated\n"
    tasklist.write_text("# Backlog\n\n" + unrelated, encoding="utf-8")

    approved = _approve_plan(tmp_path, limit=3)
    assert len(approved) == 1
    assert tasklist.read_text(encoding="utf-8") == "# Backlog\n\n" + unrelated
    late = "- [ ] Create late-unrelated.txt\n  - ID: late-unrelated\n"
    reordered = "# Backlog\n\n" + late + "\n" + unrelated
    tasklist.write_text(reordered, encoding="utf-8")
    assert (
        TasklistManager(tmp_path, str(tasklist)).extract_all_task_ids()[0]["task_id"]
        == "late-unrelated"
    )

    _millstone(tmp_path, "--continue", "--cli", "codex", "--max-tasks", "3", log="execute.log")
    tasks = {task.task_id: task.status for task in FileTasklistProvider(tasklist).list_tasks()}
    assert tasks == {
        approved[0]: TaskStatus.done,
        "unrelated": TaskStatus.todo,
        "late-unrelated": TaskStatus.todo,
    }
    assert not (tmp_path / ".millstone" / "state.json").exists()
    head = _verify_commit(tmp_path, initial, {"config_loader.py", "test_config_loader.py"})
    _run(
        tmp_path,
        [
            sys.executable,
            "-c",
            """
from config_loader import read_timeout
cases = [({'timeout_seconds': 12}, 12), ({'timeout_seconds': 0}, 0),
         ({'timeout_seconds': 12, 'timeout': 5}, 12), ({'timeout_seconds': 0, 'timeout': 5}, 0),
         ({'timeout': 5}, 5), ({'timeout': 0}, 0), ({}, 30)]
for settings, expected in cases:
    assert read_timeout(settings) == expected, settings
""",
        ],
    )
    _record(tmp_path, approved, approved, head)


def test_real_release_resumes_only_ready_first_lesson_ticket(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        provider="tk",
        design="""## Scope

Only a bounded first-lesson check. Create exactly two native tk tickets in this order:

1. Define the Punnett-square lesson fixture in `lesson.py` and verify it in `test_lesson.py`.
   Expose `lesson_cells()` returning `('Aa', 'Aa', 'aa', 'aa')` for the Aa × aa cross.
2. Add terminal rendering for those cells. Block this ticket on the fixture ticket
   with a native tk dependency, and verify the rendered cells with a separate test.

Use `python -m unittest -q` for both tickets. The tutor, idea graph, and voice are deferred.
""",
    )
    (tmp_path / "lesson.py").write_text('"""Fixed lesson fixture."""\n', encoding="utf-8")
    (tmp_path / "test_lesson.py").write_text(
        '"""Tests for the fixed lesson."""\n', encoding="utf-8"
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Seed first-lesson smoke test")
    initial = _git(tmp_path, "rev-parse", "HEAD")
    tickets = tmp_path / ".tickets"
    tickets.mkdir()
    (tickets / "deferred-tutor.md").write_text(
        "---\nid: deferred-tutor\nstatus: open\ndeps: []\nlinks: []\n"
        "created: 2026-01-01T00:00:00Z\ntype: task\npriority: 0\n---\n"
        "# Add the deferred tutor\nCreate tutor.py. This ticket is outside the first lesson.\n",
        encoding="utf-8",
    )
    provider = TkTasklistProvider(tickets)
    approved = _approve_plan(tmp_path, limit=1)
    assert len(approved) == 2
    assert [task.task_id for task in provider.list_tasks()] == ["deferred-tutor"]
    from millstone.loops.plan_draft import PlanDraft

    state = json.loads((tmp_path / ".millstone/state.json").read_text(encoding="utf-8"))
    entry = state["outer_loop"]["pipeline_checkpoint"]["pending_mcp_syncs"][0]
    candidate = PlanDraft(Path(entry["staging_file"]), provider).queue
    ready = [task.task_id for task in candidate.list_ready_tasks()]
    assert len(ready) == 1
    blocked_id = next(task_id for task_id in approved if task_id != ready[0])
    blocked = candidate.get_task(blocked_id)
    assert blocked and blocked.status is TaskStatus.blocked and blocked.dependency_ids == ready

    _millstone(tmp_path, "--continue", "--cli", "codex", "--max-tasks", "1", log="execute.log")
    tasks = {task.task_id: task.status for task in provider.list_tasks()}
    assert tasks == {
        ready[0]: TaskStatus.done,
        blocked_id: TaskStatus.todo,
        "deferred-tutor": TaskStatus.todo,
    }
    state = json.loads((tmp_path / ".millstone" / "state.json").read_text(encoding="utf-8"))
    assert state["approved_task_ids"] == approved
    head = _verify_commit(tmp_path, initial, {"lesson.py", "test_lesson.py"})
    _run(
        tmp_path,
        [
            sys.executable,
            "-c",
            "from lesson import lesson_cells; assert lesson_cells() == ('Aa', 'Aa', 'aa', 'aa')",
        ],
    )
    _record(tmp_path, approved, ready, head)


def test_real_powerhouse_recovery(tmp_path: Path, monkeypatch):
    """Seed a bad status and a manual ticket at the producer boundary, then let real agents recover."""
    from hashlib import sha256
    from types import SimpleNamespace

    from millstone.loops.pipeline.cli import build_pipeline_from_args
    from millstone.loops.pipeline.executor import PipelineExecutor
    from millstone.loops.plan_draft import PlanDraft
    from millstone.policy.schemas import parse_review_json
    from millstone.runtime.orchestrator import Orchestrator

    _setup(
        tmp_path,
        provider="tk",
        design="""Implement exactly one task named pilot-board.
Define lesson_cells() in lesson.py returning ('Aa','Aa','aa','aa') and verify the exact
tuple in test_lesson.py with python -m unittest -q. In the same task, add and test the
automated guard validate_cells(cells) which raises ValueError on lengths other than four.
Tutor and voice are deferred. Operator rehearsal ideas are optional and out of scope.
Rollout: the operator must verify the current deployment before pilot-board can start.
After publication the operator checks the lesson on a phone. No deployment tooling changes.
""",
    )
    monkeypatch.chdir(tmp_path)
    for name in ("lesson.py", "test_lesson.py"):
        (tmp_path / name).write_text("# Pilot fixture\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "Seed lesson")
    work = tmp_path / ".millstone"
    notes = work / "context/gates"
    notes.mkdir(parents=True)
    for name in ("baseline", "phone"):
        (notes / f"{name}.md").write_text(f"Operator record for {name}\n", encoding="utf-8")

    def hashes():
        return {p.name: sha256(p.read_bytes()).hexdigest() for p in notes.glob("*.md")}

    baseline = hashes()
    live = TkTasklistProvider(tmp_path / ".tickets")
    live.path.mkdir()

    def unrelated(key):
        (live.path / f"{key}.md").write_text(
            f"---\nid: {key}\nstatus: open\npriority: 0\ndeps: []\n---\n# {key}\n", encoding="utf-8"
        )

    unrelated("unrelated")
    producer = os.environ.get("MILLSTONE_SMOKE_PLANNER", "codex")
    options = {
        "cli": producer,
        "cli_reviewer": "codex",
        "approve_plans": True,
        "review_designs": False,
    }
    first = Orchestrator(max_cycles=1, **options)
    pipeline, items = build_pipeline_from_args(
        SimpleNamespace(plan=".millstone/designs/smoke.md", through=None),
        {"approve_plans": True},
        first,
    )
    actual = first._run_plan_agent
    calls = 0

    def seed(prompt, *, role, **kwargs):
        nonlocal calls
        output = actual(prompt, role=role, **kwargs)
        if role != "author":
            return output
        calls += 1
        data = parse_review_json(output)
        assert data and data["tasks"]
        if calls == 1:
            data["tasks"][0]["status"] = "blocked"
        elif calls == 2:
            assert "invalid new status" in prompt
            # Remove the automated safeguard to test that it remains reviewable.
            data["tasks"][0].update(
                title="Define lesson_cells",
                description="Add the fixed lesson tuple in lesson.py",
                tests="Test the exact tuple in test_lesson.py with python -m unittest -q",
                criteria="Return ('Aa','Aa','aa','aa')",
                context="lesson.py",
            )
            data["tasks"].append(
                dict(
                    data["tasks"][0],
                    id="operator-phone",
                    title="Manual operator phone check",
                    description="Operator checks phone after publishing",
                    tests="Use a phone",
                    criteria="Operator confirms",
                )
            )
        return json.dumps(data)

    monkeypatch.setattr(first, "_run_plan_agent", seed)
    assert PipelineExecutor(pipeline, first).run(initial_items=items) == 1

    def checkpoint():
        return json.loads((work / "state.json").read_text(encoding="utf-8"))["outer_loop"][
            "pipeline_checkpoint"
        ]

    failed = checkpoint()
    assert failed["completed_stage"] == "plan_partial"
    root = work / "plans" / failed["items"][0]["metadata"]["draft_id"]
    assert (
        calls == 2
        and "operator-phone"
        in json.loads((root / "review.json").read_text())["out_of_scope_task_ids"]
    )
    rejected_ids = sorted(t.task_id for t in PlanDraft(root, live).queue.list_tasks())
    assert rejected_ids == ["operator-phone", "pilot-board"]
    feedback = json.loads((root / "review.json").read_text())["feedback"]
    assert any("validate_cells" in message or "guard" in message.lower() for message in feedback)
    initial_ids = [t.task_id for t in live.list_tasks()]
    assert initial_ids == ["unrelated"]
    assert hashes() == baseline
    unrelated("aaa-late")
    assert Orchestrator(continue_run=True, **options).run() == 0
    approved = checkpoint()
    assert approved["completed_stage"] == "plan"
    assert Path(approved["pending_mcp_syncs"][0]["staging_file"]) == root
    draft = PlanDraft(root, live)
    approved_ids = [t.task_id for t in draft.queue.list_tasks()]
    assert approved_ids == ["pilot-board"]
    assert "validate_cells" in draft.queue.get_task("pilot-board").raw
    before_publish = sorted(t.task_id for t in live.list_tasks())
    assert before_publish == ["aaa-late", "unrelated"]
    assert draft.checklist()["prerequisites"][0]["blocks"] == ["pilot-board"]
    assert draft.checklist()["post_release"]
    assert Orchestrator(continue_run=True, **options).run() == 0
    assert {t.task_id for t in live.list_tasks()} == {"aaa-late", "unrelated", "pilot-board"}
    assert hashes() == baseline and not (work / "state.json").exists()
    report = {
        "planner": producer,
        "reviewer": "codex",
        "notes": baseline,
        "rejected": {"candidates": rejected_ids, "live": initial_ids, "feedback": feedback},
        "approved": {"candidates": approved_ids, "live": before_publish},
        "published": (root / "published").read_text() == draft.fingerprint(),
        "live": [t.task_id for t in live.list_tasks()],
        "operators": draft.checklist(),
    }
    (work / "recovery-smoke.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))
