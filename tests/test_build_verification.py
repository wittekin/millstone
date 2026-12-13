"""Host-side verification with real child processes and isolated fake agent calls."""

import json
import sys
from unittest.mock import patch

import pytest

from millstone.runtime.orchestrator import Orchestrator
from millstone.runtime.verification import Verification


def configure(repo, script):
    command = [sys.executable, ".millstone/check.py"]
    (repo / ".millstone/check.py").write_text(script)
    (repo / ".millstone/config.toml").write_text(
        f"verification_command = {json.dumps(command)}\nverification_timeout = 10\n"
    )


@pytest.mark.parametrize("resume", [False, True])
def test_failed_check_blocks_approval_and_reaches_next_builder(temp_repo, resume):
    configure(
        temp_repo,
        """
from pathlib import Path
import sys
with Path('.millstone/checks').open('a') as log:
    log.write('check\\n')
if Path('README.md').read_text() == 'bad':
    print('discarded prefix' + 'x' * 10000, flush=True)
    print('expected 409, received 400', file=sys.stderr)
    sys.exit(7)
print('typecheck passed, API 24/24')
""",
    )
    builds, reviews = [], []

    def agent(prompt, role, **kwargs):
        if role == "author":
            builds.append(prompt)
            (temp_repo / "README.md").write_text("bad" if len(builds) == 1 else "fixed")
            return "Implemented"
        if role == "reviewer":
            reviews.append(prompt)
            return json.dumps(
                {
                    "status": "APPROVED",
                    "review": "OK",
                    "summary": "OK",
                    "findings": [],
                    "impossible_condition": None,
                    "tasklist_fix_recommendation": None,
                }
            )
        assert role == "builder"
        return "Correct the session size"

    for attempt in range(2 if resume else 1):
        orch = Orchestrator(task="Check session size", max_cycles=1 if resume else 2)
        try:
            if attempt:
                orch._resumed_task_state = orch.load_state()
            with (
                patch.object(orch, "run_agent", side_effect=agent),
                patch.object(orch, "sanity_check_impl", return_value=None),
            ):
                assert orch.run_single_task() == (not resume or attempt == 1)
        finally:
            orch.cleanup()

    assert len(builds) == len(reviews) == 2
    assert "Millstone will run" in builds[0]
    for prompt in (reviews[0], builds[1]):
        assert "expected 409, received 400" in prompt
        assert "exit code 7" in prompt
        assert "discarded prefix" not in prompt
    assert "exit code 0" in reviews[1] and "API 24/24" in reviews[1]
    assert "received 400" not in reviews[1]
    assert (temp_repo / ".millstone/checks").read_text().splitlines() == ["check", "check"]
    assert orch.git("show", "HEAD:README.md").strip() == "fixed"


def test_check_cannot_mutate_reviewed_candidate(temp_repo):
    configure(temp_repo, "from pathlib import Path\nPath('README.md').write_text('changed')")
    orch = Orchestrator(task="Update README")

    def build(prompt, role, **kwargs):
        assert role == "author"
        (temp_repo / "README.md").write_text("candidate")
        return "Implemented"

    try:
        before = orch.git("rev-parse", "HEAD")
        with (
            patch.object(orch, "run_agent", side_effect=build),
            patch.object(orch, "sanity_check_impl", return_value=None),
        ):
            assert not orch.run_single_task()
        assert orch.git("rev-parse", "HEAD") == before
    finally:
        orch.cleanup()


def test_timeout_and_launch_error(tmp_path):
    result = Verification((sys.executable, "-c", "import time; time.sleep(20)"), 1).run(tmp_path)
    assert not result.passed and "timed out" in result.evidence()
    result = Verification((str(tmp_path / "missing"),), 10).run(tmp_path)
    assert not result.passed and "could not start" in result.evidence()


@pytest.mark.parametrize("command", ["bash check", [], [""], ["bash", 1]])
def test_invalid_verification_config(command):
    with pytest.raises(ValueError, match="verification_command"):
        Verification.from_config({"verification_command": command})


@pytest.mark.parametrize("provider", ["tk", "file"])
@pytest.mark.parametrize("annotation", ["", "<!-- context: extra.md -->"])
def test_inline_context_and_explicit_file_are_independent(temp_repo, provider, annotation):
    prose = "Files: artifacts/a.ts, b.ts. Reference: design Approach #4"
    work = temp_repo / ".millstone"
    (work / "config.toml").write_text(f'tasklist_provider = "{provider}"\n')
    (temp_repo / "extra.md").write_text("Explicit file contents")
    details = f"  - Context: {prose}\n  {annotation}\n"
    if provider == "tk":
        tickets = temp_repo / ".tickets"
        tickets.mkdir()
        (tickets / "lesson.md").write_text(
            "---\nid: lesson\nstatus: open\ndeps: []\npriority: 1\n---\n# Lesson\n\n" + details
        )
    else:
        (work / "tasklist.md").write_text("- [ ] Lesson\n" + details)
    orch = Orchestrator(max_cycles=1)
    prompts = []

    def agent(prompt, role, **kwargs):
        prompts.append(prompt)
        if role == "author":
            (temp_repo / "README.md").write_text("candidate")
            return "Implemented"
        assert role == "reviewer"
        return json.dumps(
            {
                "status": "REQUEST_CHANGES",
                "review": "fix",
                "summary": "fix",
                "findings": ["fix"],
                "impossible_condition": None,
                "tasklist_fix_recommendation": None,
            }
        )

    try:
        with (
            patch.object(orch, "run_agent", side_effect=agent),
            patch.object(orch, "sanity_check_impl", return_value=None),
            patch.object(orch, "log", wraps=orch.log) as log,
        ):
            assert not orch.run_single_task()
            assert len(prompts) == 2
            assert all(prose in prompt for prompt in prompts)
            assert ("Explicit file contents" in prompts[0]) == bool(annotation)
            assert not any(call.args[0] == "context_file_not_found" for call in log.call_args_list)
            assert orch.extract_current_task_context_file() == ("extra.md" if annotation else None)
    finally:
        orch.cleanup()
