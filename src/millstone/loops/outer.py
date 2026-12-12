"""
Outer loop management for the millstone orchestrator.

This module contains the OuterLoopManager class which handles the self-direction
functionality (analyze, design, plan, cycle). The Orchestrator class holds an
instance and delegates via thin wrapper methods.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
from collections.abc import Callable
from copy import copy
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from millstone.artifact_providers.file import (
    FileDesignProvider,
    FileOpportunityProvider,
    FileTasklistProvider,
)
from millstone.artifact_providers.protocols import (
    DesignProvider,
    OpportunityProvider,
    TasklistProvider,
)
from millstone.artifact_providers.registry import (
    get_design_provider,
    get_opportunity_provider,
    get_tasklist_provider,
)
from millstone.artifact_providers.tk import TkTasklistProvider
from millstone.artifacts.models import DesignStatus
from millstone.loops.engine import ArtifactReviewLoop
from millstone.loops.plan_draft import PlanDraft, pending_publication
from millstone.policy.effects import EffectIntent, EffectPolicyGate, EffectRecord, EffectStatus
from millstone.policy.reference_integrity import (
    ReferenceIntegrityChecker,
    ReferenceIntegrityError,
)
from millstone.policy.schemas import (
    DesignReviewResult,
    is_string_list,
    parse_design_review,
    parse_review_json,
)
from millstone.prompts.utils import apply_provider_placeholders
from millstone.utils import progress, read_project_text, replace_project_bytes

# Bootstrap MCP provider registration so that config-driven opt-in
# (tasklist_provider = "mcp" / design_provider = "mcp" in .millstone/config.toml)
# works without requiring callers to manually import the module.
with contextlib.suppress(Exception):
    import millstone.artifact_providers.mcp  # noqa: F401  (side-effect: registers "mcp" backends)
with contextlib.suppress(Exception):
    import millstone.artifact_providers.jira  # noqa: F401  (side-effect: registers "jira" backend)
with contextlib.suppress(Exception):
    import millstone.artifact_providers.beads  # noqa: F401  (side-effect: registers "beads" backend)

if TYPE_CHECKING:
    # Avoid circular import - only used for type hints
    from millstone.artifacts.models import Design, Opportunity, TasklistItem

# For C2+ remote provider writes, construct intents like:
# EffectIntent(
#     effect_class=EffectClass.transactional,
#     description="<verb> <artifact_type> via <backend>",
#     idempotency_key=<artifact_id>,
#     rollback_plan="<how to undo>",
#     metadata={"backend": ..., "artifact_type": ..., "operation": ...},
# )


def _invalidate_tasklist_cache(provider: Any) -> None:
    """Call invalidate_cache() on the provider if it supports it (MCP providers do)."""
    invalidate = getattr(provider, "invalidate_cache", None)
    if callable(invalidate):
        invalidate()


class OuterLoopManager:
    """Manages outer loop operations for autonomous improvement cycles.

    This class handles operations related to:
    - Hard signal collection from automated tools
    - Analysis (finding improvement opportunities)
    - Design (creating implementation specs)
    - Design review
    - Planning (breaking designs into tasks)
    - Full autonomous cycle orchestration
    """

    def __init__(
        self,
        work_dir: Path,
        repo_dir: Path,
        tasklist: str,
        task_constraints: dict,
        roadmap: str | None = None,
        approve_opportunities: bool = True,
        approve_designs: bool = True,
        approve_plans: bool = True,
        review_designs: bool = True,
        max_cycles: int = 3,
        parse_task_metadata_callback: Callable[[str], dict] | None = None,
        opportunity_provider: OpportunityProvider | None = None,
        design_provider: DesignProvider | None = None,
        tasklist_provider: TasklistProvider | None = None,
        provider_config: dict | None = None,
        effect_gate: EffectPolicyGate | None = None,
        commit_opportunities: bool = False,
        commit_designs: bool = False,
    ):
        """Initialize the OuterLoopManager.

        Args:
            work_dir: Path to the work directory (.millstone/).
            repo_dir: Path to the repository root.
            tasklist: Path to the tasklist file (relative to repo_dir).
            task_constraints: Task atomizer constraints for run_plan().
            roadmap: Path to the roadmap file (relative to repo_dir).
            approve_opportunities: Pause after analyze for human review.
            approve_designs: Pause after design for human review.
            approve_plans: Pause after plan for human review.
            review_designs: Whether to review designs before implementation.
            max_cycles: Maximum review/fix cycles for outer-loop loops (default 3).
            parse_task_metadata_callback: Callback to parse task metadata from text.
                Should be TasklistManager._parse_task_metadata to avoid duplication.
            opportunity_provider: Optional pre-built provider override.
            design_provider: Optional pre-built provider override.
            tasklist_provider: Optional pre-built provider override.
            provider_config: Optional config source for provider backends/options.
            effect_gate: Optional effect-policy gate for C2+ provider writes.
        """
        self.work_dir = work_dir
        self.repo_dir = repo_dir
        self.tasklist = tasklist
        self.roadmap = roadmap
        self.task_constraints = task_constraints
        self.approve_opportunities = approve_opportunities
        self.approve_designs = approve_designs
        self.approve_plans = approve_plans
        self.review_designs = review_designs
        self.max_cycles = max_cycles
        self._parse_task_metadata_callback = parse_task_metadata_callback
        self._effect_gate = effect_gate
        config = provider_config or {}

        raw_opportunity_options = config.get("opportunity_provider_options", {})
        opportunity_options = (
            dict(raw_opportunity_options) if isinstance(raw_opportunity_options, dict) else {}
        )
        _opp_default = repo_dir / (
            "opportunities.md" if commit_opportunities else ".millstone/opportunities.md"
        )
        opportunity_options.setdefault("path", str(_opp_default))

        raw_design_options = config.get("design_provider_options", {})
        design_options = dict(raw_design_options) if isinstance(raw_design_options, dict) else {}
        _design_default = repo_dir / ("designs" if commit_designs else ".millstone/designs")
        design_options.setdefault("path", str(_design_default))

        raw_tasklist_options = config.get("tasklist_provider_options", {})
        tasklist_options = (
            dict(raw_tasklist_options) if isinstance(raw_tasklist_options, dict) else {}
        )
        tasklist_options.setdefault("path", str(repo_dir / tasklist))
        if config.get("tasklist_provider") == "tk":
            tasklist_options.setdefault("repo_dir", str(repo_dir))
        # Merge the provider-agnostic filter schema into tasklist options so that
        # each backend's from_config() can read it.  Explicit tasklist_provider_options
        # take precedence (setdefault only sets when absent).
        # Single-value shortcuts (label/assignee/status) expand to list forms when the
        # corresponding list key is absent or empty (empty list means "no constraint",
        # not "explicit empty filter"; use a non-empty list to suppress the shortcut).
        raw_filter = config.get("tasklist_filter", {})
        if isinstance(raw_filter, dict):
            labels = list(raw_filter.get("labels", []))
            label_shortcut = raw_filter.get("label", "")
            if not labels and isinstance(label_shortcut, str) and label_shortcut:
                labels = [label_shortcut]

            assignees = list(raw_filter.get("assignees", []))
            assignee_shortcut = raw_filter.get("assignee", "")
            if not assignees and isinstance(assignee_shortcut, str) and assignee_shortcut:
                assignees = [assignee_shortcut]

            statuses = list(raw_filter.get("statuses", []))
            status_shortcut = raw_filter.get("status", "")
            if not statuses and isinstance(status_shortcut, str) and status_shortcut:
                statuses = [status_shortcut]

            # Backend-specific keys forwarded as-is; each provider uses the keys it supports.
            milestone = raw_filter.get("milestone")  # GitHub
            cycles = list(raw_filter.get("cycles", []))  # Linear
            projects = list(raw_filter.get("projects", []))  # Linear
            project = raw_filter.get("project")  # Jira

            filter_dict: dict[str, Any] = {
                "labels": labels,
                "assignees": assignees,
                "statuses": statuses,
            }
            if milestone is not None:
                filter_dict["milestone"] = milestone
            if cycles:
                filter_dict["cycles"] = cycles
            if projects:
                filter_dict["projects"] = projects
            if project is not None:
                filter_dict["project"] = project

            tasklist_options.setdefault("filter", filter_dict)

        self.opportunity_provider: OpportunityProvider = (
            opportunity_provider
            if opportunity_provider is not None
            else get_opportunity_provider(
                backend=config.get("opportunity_provider", "file"),
                options=opportunity_options,
            )
        )
        self.design_provider: DesignProvider = (
            design_provider
            if design_provider is not None
            else get_design_provider(
                backend=config.get("design_provider", "file"),
                options=design_options,
            )
        )
        self.tasklist_provider: TasklistProvider = (
            tasklist_provider
            if tasklist_provider is not None
            else get_tasklist_provider(
                backend=config.get("tasklist_provider", "file"),
                options=tasklist_options,
            )
        )
        for provider in (
            self.opportunity_provider,
            self.design_provider,
            self.tasklist_provider,
        ):
            set_effect_applier = getattr(provider, "set_effect_applier", None)
            if callable(set_effect_applier):
                set_effect_applier(self._apply_provider_effect)
        # Cycle logging state
        self.cycle_log_file: Path | None = None
        self._cycle_start_time: datetime | None = None

    def _apply_provider_effect(self, intent: EffectIntent) -> EffectRecord:
        """Apply a provider-side effect with policy enforcement when configured."""
        if self._effect_gate is None:
            return EffectRecord(
                intent=intent,
                status=EffectStatus.skipped,
                timestamp=datetime.now(timezone.utc).isoformat(),
            )
        return self._effect_gate.apply(intent)

    def _inject_agent_callbacks(self, cb: Callable[..., str]) -> None:
        """Inject the agent callback into any MCP-backed providers that support it.

        Called at the top of each outer-loop method (run_analyze, run_design,
        run_plan) so that MCP providers receive the active agent callable before
        any write operation is attempted.  File and HTTP providers are unaffected
        since they do not expose ``set_agent_callback``.
        """
        for provider in (
            self.opportunity_provider,
            self.design_provider,
            self.tasklist_provider,
        ):
            set_cb = getattr(provider, "set_agent_callback", None)
            if callable(set_cb):
                set_cb(cb)

    # =========================================================================
    # Staging helpers (deferred MCP writes)
    # =========================================================================

    def _should_stage_opportunities(self) -> bool:
        """Check whether opportunity writes should be staged locally.

        Returns True when the opportunity provider is MCP-backed and the
        ``approve_opportunities`` gate is active.  File providers are never
        staged — they already write locally.
        """
        from millstone.artifact_providers.mcp import MCPOpportunityProvider

        return self.approve_opportunities and isinstance(
            self.opportunity_provider, MCPOpportunityProvider
        )

    def _get_opportunity_staging_path(self) -> Path:
        """Return the local file path used for staging opportunities."""
        return self.work_dir / "opportunities.md"

    def _should_stage_designs(self) -> bool:
        """Check whether design writes should be staged locally.

        Returns True when the design provider is MCP-backed and the
        ``approve_designs`` gate is active.  File providers are never
        staged — they already write locally.
        """
        from millstone.artifact_providers.mcp import MCPDesignProvider

        return self.approve_designs and isinstance(self.design_provider, MCPDesignProvider)

    def _get_design_staging_path(self) -> Path:
        """Return the local directory path used for staging designs."""
        return self.work_dir / "designs"

    def _should_stage_tasks(self) -> bool:
        """Local providers always use private revisions. MCP defers writes at human gates."""
        from millstone.artifact_providers.mcp import MCPTasklistProvider

        return isinstance(self.tasklist_provider, (TkTasklistProvider, FileTasklistProvider)) or (
            self.approve_plans and isinstance(self.tasklist_provider, MCPTasklistProvider)
        )

    def _get_task_staging_path(self) -> Path:
        """Give each plan its own staging file so partial batches can resume independently."""
        return self.work_dir / f"tasklist-staged-{uuid4().hex}.md"

    # =========================================================================
    # Roadmap helpers
    # =========================================================================

    def _get_next_roadmap_goal(self) -> str | None:
        """Parse roadmap.md and return the first unchecked goal.

        Returns:
            String describing the goal, or None if roadmap doesn't exist or is empty.
        """
        if not self.roadmap:
            return None

        roadmap_path = self.repo_dir / self.roadmap
        if not roadmap_path.exists():
            return None

        content = read_project_text(roadmap_path)
        # Find the first line matching: - [ ] **Title**: Description
        # Or just - [ ] Task
        match = re.search(r"^- \[ \] (.*)", content, re.MULTILINE)
        if match:
            return match.group(1).strip()

        return None

    def _mark_roadmap_goal_complete(self, goal_text: str) -> None:
        """Mark a goal as complete in the roadmap file.

        Args:
            goal_text: The exact text of the goal to mark complete.
        """
        if not self.roadmap:
            return

        roadmap_path = self.repo_dir / self.roadmap
        if not roadmap_path.exists():
            return

        content = read_project_text(roadmap_path)
        # Escaping goal_text for regex
        escaped_goal = re.escape(goal_text)
        pattern = rf"^- \[ \] {escaped_goal}"
        replacement = f"- [x] {goal_text}"

        new_content = re.sub(pattern, replacement, content, flags=re.MULTILINE)
        roadmap_path.write_text(new_content, encoding="utf-8")
        progress(f"Marked roadmap goal as complete: {goal_text[:50]}...")

    # =========================================================================
    # Cycle logging helpers
    # =========================================================================

    def _setup_cycle_logging(self) -> None:
        """Set up cycle-specific logging for autonomous operation.

        Creates the cycles directory and initializes a new cycle log file.
        Called at the start of run_cycle() to track all decisions made during
        the autonomous cycle.
        """
        cycles_dir = self.work_dir / "cycles"
        cycles_dir.mkdir(exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.cycle_log_file = cycles_dir / f"{timestamp}.log"
        self._cycle_start_time = datetime.now()

        # Write header
        with self.cycle_log_file.open("w", encoding="utf-8") as f:
            f.write(f"=== Cycle Started: {self._cycle_start_time.isoformat()} ===\n\n")

    def _cycle_log(self, phase: str, message: str) -> None:
        """Log a cycle-level decision with timestamp.

        Args:
            phase: The phase of the cycle (e.g., "ANALYZE", "SELECT", "DESIGN")
            message: Description of what happened
        """
        if self.cycle_log_file is None:
            return

        timestamp = datetime.now().strftime("%H:%M:%S")
        with self.cycle_log_file.open("a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {phase}: {message}\n")

    def _cycle_log_complete(self, status: str) -> None:
        """Write the cycle completion footer.

        Args:
            status: Final status (e.g., "SUCCESS", "FAILED", "HALTED")
        """
        if self.cycle_log_file is None:
            return

        with self.cycle_log_file.open("a", encoding="utf-8") as f:
            f.write(f"\n=== Cycle Completed: {status} ===\n")

    # =========================================================================
    # Hard signal collection
    # =========================================================================

    def collect_hard_signals(self) -> dict:
        """Collect deterministic signals from automated tools before LLM analysis.

        Records the provenance and availability of automated leads. The analyzer
        checks their relevance to the current checkout.

        Returns:
            Dict with signal categories:
            {
                "timestamp": "ISO8601",
                "test_failures": [...],     # from last eval
                "coverage_gaps": [...],     # files with <80% coverage
                "todo_comments": [...],     # grep for TODO/FIXME/HACK
                "lint_errors": [...],       # from ruff
                "typing_errors": [...],     # from mypy
                "slow_tests": [...],        # tests taking >1s
                "complexity_hotspots": [...],  # high cyclomatic complexity
            }
        """
        signals: dict = {
            "timestamp": datetime.now().isoformat(),
            "test_failures": [],
            "coverage_gaps": [],
            "todo_comments": [],
            "lint_errors": [],
            "typing_errors": [],
            "slow_tests": [],
            "complexity_hotspots": [],
        }
        checks = dict.fromkeys(
            ("Saved tests", "Coverage report", "Git comment scan", "Ruff", "Mypy", "Radon"),
            "unavailable",
        )
        signals["checks"] = checks
        try:
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
                cwd=self.repo_dir,
            )
            signals["checkout_head"] = head.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            signals["checkout_head"] = None

        progress("Collecting hard signals...")

        # 1. Test failures from last eval
        evals_dir = self.work_dir / "evals"
        if evals_dir.exists():
            json_files = sorted(f for f in evals_dir.glob("*.json") if f.name != "summary.json")
            if json_files:
                checks["Saved tests"] = "no readable test results"
            # Iterate newest-first, skip corrupt files, use first valid eval
            for eval_file in reversed(json_files):
                try:
                    last_eval = json.loads(read_project_text(eval_file))
                except (OSError, ValueError):
                    progress(f"Warning: skipping corrupt eval file {eval_file.name}")
                    continue
                if not isinstance(last_eval, dict) or not is_string_list(
                    last_eval.get("failed_tests")
                ):
                    continue
                signals["test_failures"] = last_eval["failed_tests"]
                signals["eval_source"] = {
                    "file": eval_file.name,
                    "git_head": last_eval.get("git_head"),
                    "timestamp": last_eval.get("timestamp"),
                }
                checks["Saved tests"] = "cached eval; tests were not rerun by this scan"
                break

        # Coverage artifacts can be from a different run than the saved eval.
        coverage_path = self.repo_dir / "coverage.json"
        if coverage_path.is_file():
            checks["Coverage report"] = "unreadable"
            try:
                files_data = json.loads(read_project_text(coverage_path))["files"]
                gaps = []
                for filepath, file_info in files_data.items():
                    summary = file_info["summary"]
                    covered = summary.get("covered_lines", 0)
                    statements = summary.get("num_statements", 0)
                    if statements > 0 and covered / statements < 0.8:
                        gaps.append(
                            {
                                "file": filepath,
                                "coverage": round(covered / statements * 100, 1),
                                "missing_lines": summary.get("missing_lines", 0),
                            }
                        )
                signals["coverage_gaps"] = gaps
                checks["Coverage report"] = "cached coverage.json; source revision unknown"
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass

        # 3. TODO/FIXME/HACK comments
        checks["Git comment scan"] = "failed"
        try:
            result = subprocess.run(
                [
                    "git",
                    "grep",
                    "--untracked",
                    "--exclude-standard",
                    "-n",
                    "-I",
                    "-E",
                    r"(TODO|FIXME|HACK|XXX):",
                    "--",
                    ".",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=self.repo_dir,
            )
            for line in result.stdout.strip().split("\n")[:50]:  # Limit to 50
                if line:
                    # Parse format: file.py:123:# TODO: description
                    parts = line.split(":", 2)
                    if len(parts) >= 3:
                        signals["todo_comments"].append(
                            {
                                "file": parts[0].removeprefix("./"),
                                "line": int(parts[1]) if parts[1].isdigit() else 0,
                                "text": parts[2].strip()[:100],  # Truncate long comments
                            }
                        )
            if result.returncode in (0, 1):
                checks["Git comment scan"] = "scanned current checkout"
        except (OSError, subprocess.TimeoutExpired):
            pass

        # 4. Lint errors from ruff
        if shutil.which("ruff"):
            checks["Ruff"] = "failed or unreadable"
            try:
                result = subprocess.run(
                    ["ruff", "check", ".", "--output-format=json"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=self.repo_dir,
                )
                try:
                    issues = json.loads(result.stdout)
                    if result.returncode in (0, 1) and isinstance(issues, list):
                        checks["Ruff"] = "scanned current checkout"
                    for issue in issues[:30]:  # Limit to 30
                        signals["lint_errors"].append(
                            {
                                "file": issue.get("filename", ""),
                                "line": issue.get("location", {}).get("row", 0),
                                "code": issue.get("code", ""),
                                "message": issue.get("message", "")[:100],
                            }
                        )
                except json.JSONDecodeError:
                    pass
            except (OSError, subprocess.TimeoutExpired, TypeError, AttributeError):
                pass

        # 5. Typing errors from mypy
        if shutil.which("mypy"):
            checks["Mypy"] = "failed or unreadable"
            try:
                result = subprocess.run(
                    ["mypy", ".", "--no-error-summary"],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    cwd=self.repo_dir,
                )
                # Parse mypy output: file.py:line: error: message
                for line in (result.stdout + result.stderr).strip().split("\n")[:30]:
                    match = re.match(r"([^:]+):(\d+): error: (.+)", line)
                    if match:
                        signals["typing_errors"].append(
                            {
                                "file": match.group(1),
                                "line": int(match.group(2)),
                                "message": match.group(3)[:100],
                            }
                        )
                if result.returncode == 0 or (result.returncode == 1 and signals["typing_errors"]):
                    checks["Mypy"] = "scanned current checkout"
            except (OSError, subprocess.TimeoutExpired):
                pass

        # 6. Complexity hotspots from radon
        if shutil.which("radon"):
            checks["Radon"] = "failed or unreadable"
            try:
                result = subprocess.run(
                    ["radon", "cc", "-s", "-j", "."],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=self.repo_dir,
                )
                try:
                    data = json.loads(result.stdout)
                    if result.returncode == 0 and isinstance(data, dict):
                        checks["Radon"] = "scanned current checkout"
                    for filepath, file_results in data.items():
                        for item in file_results:
                            complexity = item.get("complexity", 0)
                            if complexity >= 11:  # Grade C or worse
                                signals["complexity_hotspots"].append(
                                    {
                                        "file": filepath,
                                        "function": item.get("name", ""),
                                        "line": item.get("lineno", 0),
                                        "complexity": complexity,
                                        "rank": item.get("rank", ""),
                                    }
                                )
                except json.JSONDecodeError:
                    pass
            except (OSError, subprocess.TimeoutExpired, TypeError, AttributeError):
                pass

        # Count total signals
        total_signals = sum(
            len(signals.get(key, []))
            for key in [
                "test_failures",
                "coverage_gaps",
                "todo_comments",
                "lint_errors",
                "typing_errors",
                "complexity_hotspots",
            ]
        )
        signals["total_signals"] = total_signals

        # Store signals
        signals_dir = self.work_dir / "signals"
        signals_dir.mkdir(exist_ok=True)
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        signals_file = signals_dir / f"{timestamp_str}.json"
        signals_file.write_text(json.dumps(signals, indent=2))

        progress(f"Collected {total_signals} hard signals -> {signals_file.name}")

        return signals

    def _format_signals_for_prompt(self, signals: dict) -> str:
        """Format collected signals as markdown for inclusion in analyze prompt.

        Args:
            signals: Dict of collected hard signals from collect_hard_signals().

        Returns:
            Markdown-formatted string summarizing the signals.
        """
        sections = []
        head = signals.get("checkout_head")
        sections.append(f"Checkout HEAD: `{head}`." if head else "Checkout HEAD is unknown.")
        if checks := signals.get("checks"):
            sections.append(
                "Check availability\n"
                + "\n".join(f"- {name}: {state}" for name, state in checks.items())
            )
        if source := signals.get("eval_source"):
            eval_head = source.get("git_head")
            if eval_head and head and eval_head != head:
                revision_status = "stale; source commit differs from checkout HEAD"
            elif eval_head and head:
                revision_status = "same commit; results are still from a previous run"
            else:
                revision_status = "source revision comparison unavailable"
            sections.append(
                f"Saved eval `{source['file']}`, recorded {source.get('timestamp') or 'at an unknown time'}, "
                f"HEAD `{eval_head or 'unknown'}` ({revision_status})."
            )

        # Test failures
        if signals.get("test_failures"):
            lines = ["### Test Failures"]
            for test in signals["test_failures"][:10]:
                lines.append(f"- `{test}`")
            if len(signals["test_failures"]) > 10:
                lines.append(f"- ... and {len(signals['test_failures']) - 10} more")
            sections.append("\n".join(lines))

        # Coverage gaps
        if signals.get("coverage_gaps"):
            lines = ["### Coverage Gaps (<80%)"]
            for gap in signals["coverage_gaps"][:10]:
                lines.append(
                    f"- `{gap['file']}`: {gap['coverage']}% ({gap['missing_lines']} lines missing)"
                )
            if len(signals["coverage_gaps"]) > 10:
                lines.append(f"- ... and {len(signals['coverage_gaps']) - 10} more")
            sections.append("\n".join(lines))

        # TODO comments
        if signals.get("todo_comments"):
            lines = ["### TODO/FIXME/HACK Comments"]
            for todo in signals["todo_comments"][:10]:
                lines.append(f"- `{todo['file']}:{todo['line']}`: {todo['text']}")
            if len(signals["todo_comments"]) > 10:
                lines.append(f"- ... and {len(signals['todo_comments']) - 10} more")
            sections.append("\n".join(lines))

        # Lint errors
        if signals.get("lint_errors"):
            lines = ["### Lint Errors (ruff)"]
            for err in signals["lint_errors"][:10]:
                lines.append(f"- `{err['file']}:{err['line']}` [{err['code']}]: {err['message']}")
            if len(signals["lint_errors"]) > 10:
                lines.append(f"- ... and {len(signals['lint_errors']) - 10} more")
            sections.append("\n".join(lines))

        # Typing errors
        if signals.get("typing_errors"):
            lines = ["### Typing Errors (mypy)"]
            for err in signals["typing_errors"][:10]:
                lines.append(f"- `{err['file']}:{err['line']}`: {err['message']}")
            if len(signals["typing_errors"]) > 10:
                lines.append(f"- ... and {len(signals['typing_errors']) - 10} more")
            sections.append("\n".join(lines))

        # Complexity hotspots
        if signals.get("complexity_hotspots"):
            lines = ["### Complexity Hotspots (radon)"]
            for hotspot in signals["complexity_hotspots"][:10]:
                lines.append(
                    f"- `{hotspot['file']}:{hotspot['line']}` "
                    f"`{hotspot['function']}` - complexity {hotspot['complexity']} (rank {hotspot['rank']})"
                )
            if len(signals["complexity_hotspots"]) > 10:
                lines.append(f"- ... and {len(signals['complexity_hotspots']) - 10} more")
            sections.append("\n".join(lines))

        total = signals.get("total_signals", 0)
        if not total:
            sections.append("No hard signals detected from the available sources.")
        return "\n\n".join(sections)

    # =========================================================================
    # Analysis helpers
    # =========================================================================

    def _get_opportunities_content(self) -> str:
        """Return current opportunities as a string for prompt injection."""
        # When staging is active, read from the staging file instead of MCP.
        staging_path = getattr(self.opportunity_provider, "_staging_path", None)
        if staging_path is not None and Path(staging_path).exists():
            return read_project_text(Path(staging_path))
        if hasattr(self.opportunity_provider, "path"):
            path = self.opportunity_provider.path
            if path.exists():
                return read_project_text(path)
        # Fallback: format from list
        opps = self.opportunity_provider.list_opportunities()
        if not opps:
            return "(no opportunities)"
        lines = []
        for opp in opps:
            status = opp.status.value
            lines.append(f"- **{opp.title}** (ID: {opp.opportunity_id}, status: {status})")
            if opp.priority:
                lines.append(f"  - Priority: {opp.priority}")
            if opp.roi_score is not None:
                lines.append(f"  - ROI Score: {opp.roi_score}")
            if opp.description:
                lines.append(f"  {opp.description}")
        return "\n".join(lines)

    def _parse_analyze_review_verdict(self, output: str) -> dict:
        """Parse JSON verdict from reviewer output.

        Returns a dict with at minimum ``verdict`` and ``feedback`` keys.
        If the output cannot be parsed, returns a NEEDS_REVISION verdict.
        """
        result = parse_review_json(output)
        if (
            result is not None
            and result.get("verdict") in ("APPROVED", "NEEDS_REVISION")
            and isinstance(result.get("feedback", ""), str)
            and is_string_list(result.get("strengths", []))
            and is_string_list(result.get("issues", []))
            and type(result.get("score", 0)) in (int, float)
        ):
            return result
        return {
            "verdict": "NEEDS_REVISION",
            "score": 0,
            "strengths": [],
            "issues": [f"Could not parse reviewer output: {output[:200]}"],
            "feedback": output,
        }

    # =========================================================================
    # Analysis
    # =========================================================================

    def run_analyze(
        self,
        issues_file: str | None = None,
        load_prompt_callback: Callable[[str], str] | None = None,
        run_agent_callback: Callable[..., str] | None = None,
        reviewer_callback: Callable[..., str] | None = None,
        load_rollback_context_callback: Callable[[], dict | None] | None = None,
        log_callback: Callable[..., None] | None = None,
    ) -> dict:
        """Run analysis agent to scan for improvement opportunities.

        Invokes the analysis agent with the analyze prompt. The agent scans
        the codebase and writes findings to `opportunities.md` in the repo root.

        Before invoking the LLM, collects deterministic "hard signals" from
        automated tools (lint, typing, complexity, etc.) and injects them into
        the prompt. The source revision helps the agent verify and prioritize
        concrete, actionable improvements.

        If a `goals.md` file exists in the repo root, its contents are injected
        into the prompt to help prioritize opportunities that align with project goals.

        If an issues file is provided via the `issues_file` parameter, its contents
        are injected into the prompt so the agent can consider known issues alongside
        its codebase scan.

        Args:
            issues_file: Optional path to a file containing known issues to consider.
            load_prompt_callback: Callback to load prompt templates.
            run_agent_callback: Callback to invoke the LLM agent.
            reviewer_callback: Optional callback to review the result and request revisions.
            load_rollback_context_callback: Callback to load rollback context.
            log_callback: Optional callback for logging events.

        Returns:
            Dict with analysis results including:
            - opportunities_file: Path to created opportunities.md (if created)
            - success: Boolean indicating if analysis completed successfully
            - goals_used: Boolean indicating if goals.md was found and used
            - issues_used: Boolean indicating if issues file was provided and used
            - hard_signals: Dict of collected hard signals
        """
        progress("Running analysis agent...")

        # Collect hard signals before LLM analysis
        hard_signals = self.collect_hard_signals()

        if load_prompt_callback is None:
            raise ValueError("load_prompt_callback is required")
        if run_agent_callback is None:
            raise ValueError("run_agent_callback is required")
        self._inject_agent_callbacks(run_agent_callback)

        signals_section = (
            f"## Hard Signals (automated scan)\n\n{self._format_signals_for_prompt(hard_signals)}"
        )

        goals_path = self.repo_dir / "goals.md"
        goals_used = goals_path.is_file()
        goals_section = ""
        if goals_used:
            goals_section = f"## Project Goals\n\n{read_project_text(goals_path)}"
            progress("Found goals.md - incorporating project goals into analysis")

        issues_section = ""
        if issues_file:
            issues_path = self.repo_dir / issues_file
            if issues_path.is_file():
                issues_section = (
                    "## Known Issues\n\nThese reports are leads. Verify them and merge "
                    'duplicates. Label a reproduced report "Confirms reported issue".\n\n'
                    f"{read_project_text(issues_path)}"
                )
                progress(f"Found issues file - incorporating {issues_path.name} into analysis")
            else:
                progress(f"Warning: Issues file not found: {issues_path}")
        issues_used = bool(issues_section)

        rollback_context = (
            load_rollback_context_callback() if load_rollback_context_callback else None
        )
        rollback_section = ""
        if rollback_context:
            rollback_section = (
                "## Previous Rollback Context\n\n"
                f"- Task: {rollback_context.get('task', 'Unknown')}\n"
                f"- Reason: {rollback_context.get('reason', 'Unknown')}\n"
                f"- Details: {json.dumps(rollback_context.get('details', {}), indent=2)}"
            )
            progress("Found rollback context - incorporating into analysis")

        evidence = {
            "HARD_SIGNALS": signals_section,
            "PROJECT_GOALS": goals_section,
            "KNOWN_ISSUES": issues_section,
            "ROLLBACK_CONTEXT": rollback_section,
        }

        # Deferred MCP writes: when the opportunity provider is MCP-backed and the
        # approval gate is active, redirect the agent to write to a local staging
        # file instead of MCP.  Uses the staging() context manager for exception
        # safety — staging mode is always reset on exit.
        staging_active = self._should_stage_opportunities()
        staging_path = self._get_opportunity_staging_path() if staging_active else None
        _staging_stack = contextlib.ExitStack()
        if staging_active:
            from millstone.artifact_providers.mcp import MCPOpportunityProvider

            assert staging_path is not None
            assert isinstance(self.opportunity_provider, MCPOpportunityProvider)
            progress(
                f"[staging] MCP write deferred — approval gate active; writing to {staging_path}"
            )
            _staging_stack.enter_context(self.opportunity_provider.staging(staging_path))

        try:
            opp_placeholders = self.opportunity_provider.get_prompt_placeholders()

            def render(name: str, **inputs: str) -> str:
                prompt = apply_provider_placeholders(load_prompt_callback(name), opp_placeholders)
                substitutions = {**evidence, **inputs}
                return re.sub(
                    r"\{\{([A-Z_]+)\}\}",
                    lambda match: substitutions.get(match[1], match[0]),
                    prompt,
                )

            no_findings = False

            def produce_opportunities(feedback=None):
                nonlocal no_findings
                if feedback is None:
                    output = run_agent_callback(render("analyze_prompt.md"))
                else:
                    output = run_agent_callback(
                        render(
                            "analyze_fix_prompt.md",
                            OPPORTUNITIES_CONTENT=self._get_opportunities_content(),
                            FEEDBACK=feedback,
                        )
                    )
                no_findings = output.strip() == "NO_OPPORTUNITIES"
                return output

            review_failure = None
            if reviewer_callback is not None:

                def review_opportunities(_output):
                    outcome = (
                        "The analyzer explicitly reported no supported findings for this run. "
                        "The provider may still contain earlier records."
                        if no_findings
                        else ""
                    )
                    output = reviewer_callback(
                        render(
                            "analyze_review_prompt.md",
                            OPPORTUNITIES_CONTENT=self._get_opportunities_content(),
                            ANALYZE_OUTCOME=outcome,
                        )
                    )
                    return self._parse_analyze_review_verdict(output)

                loop = ArtifactReviewLoop(
                    name="Analyzer",
                    producer=produce_opportunities,
                    reviewer=review_opportunities,
                    is_approved=lambda verdict: verdict.get("verdict") == "APPROVED",
                    max_cycles=self.max_cycles,
                )
                loop_result = loop.run()
                if not loop_result.success:
                    review_failure = loop_result
                output = loop_result.artifact or ""
            else:
                output = produce_opportunities()

            provider = (
                FileOpportunityProvider(staging_path) if staging_path else self.opportunity_provider
            )
            opportunities = [] if no_findings else provider.list_opportunities()
            opportunities_file = (
                str(provider.path) if isinstance(provider, FileOpportunityProvider) else None
            )
            result: dict[str, Any] = {
                "success": False,
                "opportunities_file": opportunities_file,
                "goals_used": goals_used,
                "issues_used": issues_used,
                "hard_signals": hard_signals,
            }
            if review_failure is not None:
                error = review_failure.error or "Review loop failed without approval"
                if log_callback:
                    log_callback("analyze_failed", reason=error, cycles=str(review_failure.cycles))
                result.update(error=error, cycles=review_failure.cycles)
                return result

            if reviewer_callback is None and not opportunities and not no_findings:
                if log_callback:
                    log_callback(
                        "analyze_failed",
                        reason="no opportunities created and no explicit empty outcome",
                        output=output[:2000],
                        hard_signals_count=str(hard_signals.get("total_signals", 0)),
                    )
                print(
                    "Analysis failed. The agent supplied neither opportunities nor an empty outcome."
                )
                result["opportunities_file"] = None
                return result

            count = len(opportunities)
            result.update(success=True, opportunity_count=count, no_opportunities=count == 0)
            if staging_active and count:
                result.update(staged=True, staging_file=str(staging_path))
            if log_callback:
                log_callback(
                    "analyze_completed",
                    opportunities_file=opportunities_file,
                    opportunity_count=str(count),
                    goals_used=str(goals_used),
                    issues_used=str(issues_used),
                    hard_signals_count=str(hard_signals.get("total_signals", 0)),
                )
            print()
            print("=== Analysis Complete ===")
            print(f"Hard signals collected: {hard_signals.get('total_signals', 0)}")
            print(f"Opportunities file: {opportunities_file or 'provider-managed'}")
            print(f"Opportunities found: {count}")
            if goals_used:
                print("Project goals: incorporated from goals.md")
            if issues_used:
                print("Known issues: incorporated from issues file")
            return result
        finally:
            _staging_stack.close()

    # =========================================================================
    # Design
    # =========================================================================

    def run_design(
        self,
        opportunity: str,
        opportunity_id: str | None = None,
        load_prompt_callback: Callable[[str], str] | None = None,
        run_agent_callback: Callable[..., str] | None = None,
        reviewer_callback: Callable[..., str] | None = None,
        log_callback: Callable[..., None] | None = None,
        *,
        revision: dict[str, str] | None = None,
        selected_opportunity: Opportunity | None = None,
    ) -> dict:
        """Run design agent to create an implementation spec for an opportunity.

        Invokes the design agent with the design prompt. The agent analyzes the
        opportunity and writes a design document to `.millstone/designs/<slug>.md`
        by default (or `designs/<slug>.md` when `commit_designs = true`).

        Args:
            opportunity: Description of the opportunity to design a solution for.
            opportunity_id: Optional canonical opportunity ID for opportunity_ref.
            selected_opportunity: Snapshot of the selected opportunity, when available.
            load_prompt_callback: Callback to load prompt templates.
            run_agent_callback: Callback to invoke the LLM agent.
            reviewer_callback: Optional callback to invoke a reviewer agent. Accepted
                for API uniformity; automated design review is handled by the separate
                review_design() method.
            log_callback: Optional callback for logging events.

        Returns:
            Dict with design results including:
            - design_file: Path to created design file (if created)
            - design_id: ID of created design (if created)
            - success: Boolean indicating if design was created successfully
        """
        progress(f"Running design agent for: {opportunity}")

        if load_prompt_callback is None:
            raise ValueError("load_prompt_callback is required")
        if run_agent_callback is None:
            raise ValueError("run_agent_callback is required")
        self._inject_agent_callbacks(run_agent_callback)

        context = [f"Objective: {opportunity}"]
        if opportunity_id:
            context.append(f"Opportunity ID: {opportunity_id}")
            if selected_opportunity is None:
                selected_opportunity = self.opportunity_provider.get_opportunity(opportunity_id)
            if selected_opportunity and selected_opportunity.opportunity_id == opportunity_id:
                if selected_opportunity.description:
                    context.append(f"Description: {selected_opportunity.description}")
                if selected_opportunity.source_ref:
                    context.append(f"Source reference: {selected_opportunity.source_ref}")
                if selected_opportunity.raw:
                    context.append(f"Recorded opportunity:\n{selected_opportunity.raw.strip()}")
        else:
            context.append("Direct objective. Leave opportunity_ref blank.")
        objective_context = "\n\n".join(context)

        # Deferred MCP writes: when the design provider is MCP-backed and the
        # approval gate is active, redirect the agent to write to a local staging
        # directory instead of MCP.  Uses the staging() context manager for
        # exception safety — staging mode is always reset on exit.
        staging_active = self._should_stage_designs()
        staging_path = self._get_design_staging_path() if staging_active else None
        _staging_stack = contextlib.ExitStack()
        if staging_active:
            from millstone.artifact_providers.mcp import MCPDesignProvider

            assert staging_path is not None
            assert isinstance(self.design_provider, MCPDesignProvider)
            progress(
                f"[staging] MCP write deferred — approval gate active; writing to {staging_path}"
            )
            staging_path.mkdir(parents=True, exist_ok=True)
            _staging_stack.enter_context(self.design_provider.staging(staging_path))

        try:
            result = self._run_design_impl(
                opportunity=opportunity,
                opportunity_id=opportunity_id,
                load_prompt_callback=load_prompt_callback,
                run_agent_callback=run_agent_callback,
                reviewer_callback=reviewer_callback,
                log_callback=log_callback,
                revision=revision,
                staging_active=staging_active,
                staging_path=staging_path,
                objective_context=objective_context,
            )
            if result["success"]:
                result["objective_context"] = objective_context
            return result
        finally:
            _staging_stack.close()

    def _run_design_impl(
        self,
        opportunity: str,
        opportunity_id: str | None,
        load_prompt_callback: Callable[[str], str],
        run_agent_callback: Callable[..., str],
        reviewer_callback: Callable[..., str] | None,
        log_callback: Callable[..., None] | None,
        objective_context: str,
        revision: dict[str, str] | None = None,
        staging_active: bool = False,
        staging_path: Path | None = None,
    ) -> dict:
        """Core design implementation, factored out for staging wrapper."""
        # In staging mode, the MCP provider returns file-based write instructions.
        design_placeholders = self.design_provider.get_prompt_placeholders()
        objective_placeholders = {
            "OPPORTUNITY": opportunity,  # Legacy custom templates.
            "OPPORTUNITY_ID": opportunity_id or "",
            "OBJECTIVE_CONTEXT": objective_context,
        }

        def load_design_prompt(name: str, **fields: str) -> str:
            template = apply_provider_placeholders(load_prompt_callback(name), design_placeholders)
            values = {**objective_placeholders, **fields}
            return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values.get(m[1], m[0]), template)

        design_prompt = load_design_prompt("design_prompt.md")

        if isinstance(self.design_provider, FileDesignProvider):
            self.design_provider.path.mkdir(parents=True, exist_ok=True)
        elif staging_active and staging_path is not None:
            staging_path.mkdir(parents=True, exist_ok=True)

        # When staging, detect designs from the staging directory instead of MCP.
        _detect_provider = self.design_provider
        if staging_active and staging_path is not None:
            _detect_provider = FileDesignProvider(staging_path)

        # Snapshot existing designs (IDs and bodies) before invoking agent so we can
        # detect both newly-created designs and in-place revisions to existing ones.
        existing_designs_before = _detect_provider.list_designs()
        existing_design_ids = {d.design_id for d in existing_designs_before}
        existing_design_bodies = {d.design_id: d.body for d in existing_designs_before}
        checker = ReferenceIntegrityChecker(opportunity_provider=self.opportunity_provider)

        def verify_reference(design: Design, *, draft_id: str | None = None) -> None:
            if draft_id is not None and design.design_id != draft_id:
                raise ReferenceIntegrityError(
                    [f"Restore design_id to {draft_id!r} in the existing draft."]
                )
            checker.check_design(
                design,
                require_opportunity=bool(opportunity_id),
                expected_opportunity_id=opportunity_id or "",
            )

        if reviewer_callback is not None:
            # Wrap design generation in ArtifactReviewLoop with explicit reviewer role.
            draft_id = revision.get("design_id") if revision else None
            saved_draft = _detect_provider.get_design(draft_id) if draft_id else None
            if draft_id and saved_draft is None:
                return {
                    "success": False,
                    "design_file": None,
                    "design_id": draft_id,
                    "error": f"Saved draft {draft_id!r} is missing",
                }
            detected_design_id = draft_id
            reviewed_fingerprint = None
            integrity_error = None

            def design_ref(design_id: str) -> str:
                if isinstance(_detect_provider, FileDesignProvider):
                    return str(_detect_provider.path / f"{design_id}.md")
                return design_id

            def _find_new_or_revised_design() -> Design | None:
                current = _detect_provider.list_designs()
                new = [d for d in current if d.design_id not in existing_design_ids]
                if not new and opportunity_id:
                    rev = _detect_provider.get_design(opportunity_id)
                    if rev is not None and rev.body != existing_design_bodies.get(opportunity_id):
                        new = [rev]
                if not new:
                    for d in current:
                        if (
                            d.design_id in existing_design_ids
                            and d.body != existing_design_bodies.get(d.design_id)
                        ):
                            new = [d]
                            break
                return new[0] if new else None

            def produce_design(feedback=None):
                nonlocal detected_design_id
                if feedback is None:
                    run_agent_callback(design_prompt)
                else:
                    design_content = ""
                    if detected_design_id:
                        d = _detect_provider.get_design(detected_design_id)
                        if d:
                            design_content = d.body
                    fix_prompt = load_design_prompt(
                        "design_fix_prompt.md",
                        DESIGN_REF=design_ref(detected_design_id) if detected_design_id else "",
                        DESIGN_ID=detected_design_id or "",
                        DESIGN_CONTENT=design_content,
                        FEEDBACK=feedback,
                    )
                    run_agent_callback(fix_prompt)
                # Detect design only on first pass; fix passes reuse the cached ID.
                if detected_design_id is None:
                    found = _find_new_or_revised_design()
                    if found is not None:
                        detected_design_id = found.design_id
                return design_ref(detected_design_id) if detected_design_id else None

            def review_design_for_loop(design_path_or_id):
                nonlocal reviewed_fingerprint, integrity_error
                draft = (
                    _detect_provider.get_design(detected_design_id) if detected_design_id else None
                )
                integrity_error = None
                if draft is None:
                    reviewed_fingerprint = None
                    return {
                        "approved": False,
                        "verdict": "NEEDS_REVISION",
                        "feedback": f"Restore the draft at {design_path_or_id}."
                        if detected_design_id
                        else "No design was created or detected",
                    }
                reviewed_fingerprint = sha256(draft.body.encode("utf-8")).hexdigest()
                try:
                    verify_reference(draft, draft_id=detected_design_id)
                except ReferenceIntegrityError as exc:
                    integrity_error = str(exc)
                    return {"approved": False, "verdict": "NEEDS_REVISION", "feedback": str(exc)}
                review_result = self.review_design(
                    design_path=design_path_or_id,
                    load_prompt_callback=load_prompt_callback,
                    run_agent_callback=reviewer_callback,
                    parse_design_review_callback=parse_design_review,
                    objective_context=objective_context,
                    mark_reviewed=False,
                )
                # Ensure a 'feedback' key exists for the loop's feedback extraction.
                if "feedback" not in review_result:
                    issues = review_result.get("issues", [])
                    questions = review_result.get("questions", [])
                    parts = [f"Issue: {i}" for i in issues] + [f"Question: {q}" for q in questions]
                    review_result = dict(review_result)
                    review_result["feedback"] = (
                        "\n".join(parts) if parts else review_result.get("output", "")
                    )
                return review_result

            loop = ArtifactReviewLoop(
                name="Designer",
                producer=produce_design,
                reviewer=review_design_for_loop,
                is_approved=lambda v: isinstance(v, dict) and v.get("approved") is True,
                max_cycles=self.max_cycles,
            )
            initial_artifact = None
            initial_feedback = None
            if revision and draft_id and saved_draft:
                current_fingerprint = sha256(saved_draft.body.encode("utf-8")).hexdigest()
                if current_fingerprint == revision.get("body_sha256") and revision.get("feedback"):
                    initial_feedback = revision["feedback"]
                else:
                    # A manually updated draft needs a fresh review before applying feedback.
                    initial_artifact = design_ref(draft_id)
            loop_result = loop.run(
                initial_artifact=initial_artifact,
                initial_feedback=initial_feedback,
            )

            if loop_result.success and detected_design_id:
                new_design = _detect_provider.get_design(detected_design_id)
                if new_design:
                    try:
                        verify_reference(new_design, draft_id=detected_design_id)
                    except ReferenceIntegrityError as exc:
                        if log_callback:
                            log_callback(
                                "design_failed",
                                opportunity=opportunity[:200],
                                reason="reference_integrity_failed",
                                integrity_error=str(exc),
                            )
                        print()
                        print("=== Design Failed ===")
                        print("Reference integrity check failed:")
                        for violation in exc.violations:
                            print(f"  - {violation}")
                        return {
                            "success": False,
                            "design_file": None,
                            "design_id": new_design.design_id,
                            "integrity_error": str(exc),
                        }

                    self._mark_design_reviewed(_detect_provider, detected_design_id)
                    design_file = (
                        str(_detect_provider.path / f"{new_design.design_id}.md")
                        if isinstance(_detect_provider, FileDesignProvider)
                        else None
                    )
                    result = {
                        "success": True,
                        "design_file": design_file,
                        "design_id": new_design.design_id,
                    }
                    if staging_active:
                        result["staged"] = True
                        result["staging_file"] = str(staging_path)
                    if log_callback:
                        log_callback(
                            "design_completed",
                            opportunity=opportunity[:200],
                            design_file=design_file,
                            design_id=new_design.design_id,
                        )
                    print()
                    print("=== Design Complete ===")
                    if design_file:
                        print(f"Design file: {design_file}")
                    else:
                        print(f"Design created: {new_design.design_id}")
                    return result

            # Loop failed or no design detected after loop.
            error_msg = loop_result.error or "Review loop failed without approval"
            if log_callback:
                log_callback(
                    "design_failed",
                    opportunity=opportunity[:200],
                    reason=error_msg,
                )
            print()
            print("=== Design Failed ===")
            print(error_msg)
            failed: dict[str, Any] = {
                "success": False,
                "design_file": None,
                "design_id": detected_design_id,
                "error": error_msg,
            }
            if integrity_error:
                failed["integrity_error"] = integrity_error
            if detected_design_id and reviewed_fingerprint and loop_result.feedback:
                failed["design_revision"] = {
                    "design_id": detected_design_id,
                    "body_sha256": reviewed_fingerprint,
                    "feedback": loop_result.feedback,
                }
            return failed

        # Single-pass path: reviewer_callback is None
        output = run_agent_callback(design_prompt)

        # Find new or in-place-revised designs by comparing provider snapshots.
        # New: IDs that appeared after the agent ran.
        # In-place (opportunity_id known): the named design is accepted as revised even if
        #   its ID did not change — the agent edited the existing file per prompt instructions.
        # In-place (opportunity_id=None, e.g. --design CLI path): fall back to body-content
        #   comparison across all pre-existing designs; any change counts as a revision.
        current_designs = _detect_provider.list_designs()
        new_designs = [d for d in current_designs if d.design_id not in existing_design_ids]
        if not new_designs and opportunity_id:
            revised = _detect_provider.get_design(opportunity_id)
            if revised is not None and revised.body != existing_design_bodies.get(opportunity_id):
                new_designs = [revised]
        if not new_designs:
            # opportunity_id is None or design not found via it: detect in-place edit by
            # comparing body content of pre-existing designs.
            for d in current_designs:
                if d.design_id in existing_design_ids and d.body != existing_design_bodies.get(
                    d.design_id
                ):
                    new_designs = [d]
                    break

        if new_designs:
            new_design = new_designs[0]
            try:
                verify_reference(new_design)
            except ReferenceIntegrityError as exc:
                if log_callback:
                    log_callback(
                        "design_failed",
                        opportunity=opportunity[:200],
                        reason="reference_integrity_failed",
                        integrity_error=str(exc),
                    )
                print()
                print("=== Design Failed ===")
                print("Reference integrity check failed:")
                for violation in exc.violations:
                    print(f"  - {violation}")
                return {
                    "success": False,
                    "design_file": None,
                    "design_id": new_design.design_id,
                    "integrity_error": str(exc),
                }

            design_file = (
                str(_detect_provider.path / f"{new_design.design_id}.md")
                if isinstance(_detect_provider, FileDesignProvider)
                else None
            )
            result = {
                "success": True,
                "design_file": design_file,
                "design_id": new_design.design_id,
            }
            if staging_active:
                result["staged"] = True
                result["staging_file"] = str(staging_path)

            if log_callback:
                log_callback(
                    "design_completed",
                    opportunity=opportunity[:200],
                    design_file=design_file,
                    design_id=new_design.design_id,
                )

            # Print summary
            print()
            print("=== Design Complete ===")
            if design_file:
                print(f"Design file: {design_file}")
            else:
                print(f"Design created: {new_design.design_id}")
        else:
            result = {
                "success": False,
                "design_file": None,
                "design_id": None,
            }

            if log_callback:
                log_callback(
                    "design_failed",
                    opportunity=opportunity[:200],
                    reason="no design file created or revised",
                    output=output[:2000],
                )

            print()
            print("=== Design Failed ===")
            print("The design agent did not create or revise a design artifact")

        return result

    @staticmethod
    def _mark_design_reviewed(provider: DesignProvider, design_id: str) -> None:
        try:
            provider.update_design_status(design_id, DesignStatus.reviewed)
        except Exception as exc:
            progress(f"Warning: Failed to update design status to reviewed for {design_id}: {exc}")

    def review_design(
        self,
        design_path: str,
        load_prompt_callback: Callable[[str], str] | None = None,
        run_agent_callback: Callable[..., str] | None = None,
        is_empty_response_callback: Callable[[str, str], bool] | None = None,
        parse_design_review_callback: Callable[[str], DesignReviewResult | None] | None = None,
        log_callback: Callable[..., None] | None = None,
        *,
        objective_context: str | None = None,
        mark_reviewed: bool = True,
    ) -> dict:
        """Review a design document for quality and completeness.

        Invokes the review agent with the design review prompt. The agent evaluates
        the design against criteria like measurable success criteria, completeness,
        alternatives considered, and appropriate scoping.

        Args:
            design_path: Path to the design file to review.
            load_prompt_callback: Callback to load prompt templates.
            run_agent_callback: Callback to invoke the LLM agent.
            is_empty_response_callback: Callback to check for empty/malformed response.
            parse_design_review_callback: Callback to parse structured review response.
            log_callback: Optional callback for logging events.

        Returns:
            Dict with review results including:
            - approved: Boolean indicating if design was approved
            - verdict: "APPROVED" or "NEEDS_REVISION"
            - strengths: List of design strengths (if parsed)
            - issues: List of issues to address (if parsed)
            - questions: List of questions for author (if parsed)
            - output: The full review output text
        """
        progress(f"Reviewing design: {design_path}")

        if load_prompt_callback is None:
            raise ValueError("load_prompt_callback is required")
        if run_agent_callback is None:
            raise ValueError("run_agent_callback is required")

        # Inject before any provider reads so MCP-backed design providers
        # have an active callback when get_design() is called below.
        self._inject_agent_callbacks(run_agent_callback)

        # Read the design file
        design_file = Path(design_path)
        if not design_file.is_absolute():
            design_file = self.repo_dir / design_file
        if not design_file.exists():
            result = {
                "approved": False,
                "verdict": "ERROR",
                "output": f"Design file not found: {design_path}",
            }
            design = self.design_provider.get_design(design_file.stem)
            if design is not None:
                design_content = design.body
            else:
                if log_callback:
                    log_callback(
                        "design_review_failed",
                        design_path=design_path,
                        reason="file_not_found",
                    )
                print()
                print("=== Design Review Failed ===")
                print(f"Design file not found: {design_path}")
                return result
        else:
            design_content = read_project_text(design_file)

        # Load and substitute the review prompt
        context = (
            objective_context
            or "Original objective unavailable. Review the recorded scope in the design."
        )
        review_fields = {"OBJECTIVE_CONTEXT": context, "DESIGN_CONTENT": design_content}
        review_prompt = re.sub(
            r"\{\{([A-Z_]+)\}\}",
            lambda m: review_fields.get(m[1], m[0]),
            load_prompt_callback("review_design_prompt.md"),
        )

        output = run_agent_callback(review_prompt)

        # Log full response before attempting verdict extraction
        if log_callback:
            log_callback(
                "design_review_response",
                design_path=design_path,
                response=output,
            )

        parse_review = parse_design_review_callback or parse_design_review
        parsed = parse_review(output)

        # Give the reviewer one chance to supply a valid decision.
        if parsed is None:
            if log_callback:
                log_callback(
                    "design_review_retry",
                    design_path=design_path,
                    reason="empty_or_malformed",
                    original_response=output,
                )

            # Retry with explicit format instruction
            retry_prompt = (
                review_prompt
                + "\n\n---\n\n"
                + "IMPORTANT: Your previous response did not contain the required JSON format. "
                + "Respond with a JSON block. Use APPROVED or NEEDS_REVISION as the verdict.\n\n"
                + '```json\n{\n  "verdict": "NEEDS_REVISION",\n'
                + '  "strengths": ["..."],\n  "issues": ["..."],\n  "questions": ["..."]\n}\n```\n\n'
                + "All fields are required. Respond with ONLY the JSON block, no other text."
            )

            output = run_agent_callback(retry_prompt)

            # Log retry response
            if log_callback:
                log_callback(
                    "design_review_retry_response",
                    design_path=design_path,
                    response=output,
                )

            parsed = parse_review(output)

        schema_valid = parsed is not None and (
            is_empty_response_callback is None
            or not is_empty_response_callback(output, "design_review")
        )

        if parsed is not None:
            # Successfully parsed structured response
            approved = parsed.is_approved
            verdict = parsed.verdict.value
            result = {
                "approved": approved,
                "verdict": verdict,
                "strengths": parsed.strengths,
                "issues": parsed.issues,
                "questions": parsed.questions or [],
                "output": output,
            }
            if log_callback:
                log_callback(
                    "design_review_completed",
                    design_path=design_path,
                    verdict=verdict,
                    schema_valid=schema_valid,
                    parsed=True,
                )
        else:
            approved = False
            verdict = "NEEDS_REVISION"
            result = {
                "approved": approved,
                "verdict": verdict,
                "issues": ["The reviewer did not return a valid design verdict."],
                "output": output,
            }
            if log_callback:
                log_callback(
                    "design_review_extraction_failed",
                    design_path=design_path,
                    reason="invalid_verdict" if output and output.strip() else "empty_response",
                    response=output,
                )
                log_callback(
                    "design_review_completed",
                    design_path=design_path,
                    verdict=verdict,
                    schema_valid=False,
                    parsed=False,
                )

        if result["approved"] and mark_reviewed:
            self._mark_design_reviewed(self.design_provider, design_file.stem)

        # Print summary
        print()
        print("=== Design Review ===")
        print(f"Design: {design_path}")
        print(f"Verdict: {verdict}")
        strengths = result.get("strengths")
        if isinstance(strengths, list) and strengths:
            print("Strengths:")
            for s in strengths:
                print(f"  - {s}")
        issues = result.get("issues")
        if isinstance(issues, list) and issues:
            print("Issues:")
            for i in issues:
                print(f"  - {i}")

        return result

    def review_plan(
        self,
        design_path: str,
        plan_content: str,
        proposed_task_ids: list[str] | None = None,
        tasklist_placeholders: dict[str, str] | None = None,
        load_prompt_callback: Callable[[str], str] | None = None,
        run_agent_callback: Callable[..., str] | None = None,
        log_callback: Callable[..., None] | None = None,
        *,
        design_content: str | None = None,
    ) -> dict:
        """Review a proposed plan for structural integrity and quality.

        Invokes the review agent with the plan_review_prompt.

        Args:
            design_path: Path to the design file (for context).
            plan_content: The content of the plan (tasklist tasks).
            load_prompt_callback: Callback to load prompt templates.
            run_agent_callback: Callback to invoke the LLM agent.
            log_callback: Optional callback for logging events.

        Returns:
            Dict with review results:
            - approved: Boolean
            - verdict: "APPROVED" | "NEEDS_REVISION"
            - feedback: List of strings
            - score: Number
        """
        progress(f"Reviewing plan for: {design_path}")

        if load_prompt_callback is None:
            raise ValueError("load_prompt_callback is required")
        if run_agent_callback is None:
            raise ValueError("run_agent_callback is required")

        self._inject_agent_callbacks(run_agent_callback)

        # Read design content for context
        design_file = Path(design_path)
        if not design_file.is_absolute():
            design_file = self.repo_dir / design_file
        if design_content is None:
            if design_file.exists():
                design_content = read_project_text(design_file)
            else:
                design = self.design_provider.get_design(design_file.stem)
                design_content = design.body if design is not None else "Design file not found."

        # Load and substitute the review prompt
        review_prompt = load_prompt_callback("plan_review_prompt.md")
        review_prompt = review_prompt.replace("{{DESIGN_CONTENT}}", design_content)
        review_prompt = review_prompt.replace("{{PROPOSED_PLAN}}", plan_content)
        review_prompt = review_prompt.replace(
            "{{PROPOSED_TASK_IDS}}",
            ", ".join(proposed_task_ids or []) or "No task IDs were captured for this plan.",
        )
        review_prompt = apply_provider_placeholders(review_prompt, tasklist_placeholders or {})
        # Backward-compat: custom --prompts-dir templates may still use {{TASKLIST_PATH}}
        review_prompt = review_prompt.replace("{{TASKLIST_PATH}}", self.tasklist)

        output = run_agent_callback(review_prompt)

        result_data = parse_review_json(output)
        out_of_scope: list[str] = []
        if (
            result_data is not None
            and result_data.get("verdict") in ("APPROVED", "NEEDS_REVISION")
            and is_string_list(result_data.get("feedback", []))
            and type(result_data.get("score", 0)) in (int, float)
            and is_string_list(result_data.get("out_of_scope_task_ids", []))
            and set(result_data.get("out_of_scope_task_ids", [])).issubset(proposed_task_ids or [])
        ):
            verdict = result_data["verdict"]
            feedback = result_data.get("feedback", [])
            score = result_data.get("score", 0)
            out_of_scope = result_data.get("out_of_scope_task_ids", [])
            if out_of_scope:
                verdict = "NEEDS_REVISION"
                feedback = [*feedback, f"Remove out-of-scope tasks: {', '.join(out_of_scope)}."]
        else:
            verdict = "NEEDS_REVISION"
            feedback = ["Failed to parse review output."]
            score = 0
            if log_callback:
                log_callback("plan_review_parse_failed", output=output)

        approved = verdict == "APPROVED"
        result = {
            "approved": approved,
            "verdict": verdict,
            "feedback": feedback,
            "score": score,
            "output": output,
            "out_of_scope_task_ids": out_of_scope,
        }

        if log_callback:
            log_callback(
                "plan_review_completed",
                verdict=verdict,
                score=str(score),
                feedback_count=str(len(feedback)),
            )

        print()
        print("=== Plan Review ===")
        score_display = f"Score: {score}/10" if 0 <= score <= 10 else "Score unavailable"
        print(f"Verdict: {verdict} ({score_display})")
        if feedback:
            print("Feedback:")
            for item in feedback:
                print(f"  - {item}")

        return result

    # =========================================================================
    # Task validation helpers (for planning)
    # =========================================================================

    def _parse_task_metadata(self, task_text: str) -> dict:
        """Parse metadata from a task description.

        Delegates to the parse_task_metadata_callback (from TasklistManager)
        to avoid code duplication. Falls back to a minimal implementation if
        no callback is provided.

        Args:
            task_text: The full task text including any metadata lines.

        Returns:
            Dict with extracted metadata (see TasklistManager._parse_task_metadata).
        """
        if self._parse_task_metadata_callback is not None:
            return self._parse_task_metadata_callback(task_text)

        # Minimal fallback if no callback provided (for testing or standalone use)
        return {
            "title": "",
            "description": task_text.strip(),
            "est_loc": None,
            "tests": None,
            "risk": None,
            "criteria": None,
            "context_file": None,
            "raw": task_text,
        }

    def _extract_new_tasks(self, old_content: str, new_content: str) -> list[str]:
        """Extract newly added tasks from tasklist content.

        Compares old and new tasklist content to find tasks that were added.

        Args:
            old_content: Tasklist content before agent ran.
            new_content: Tasklist content after agent ran.

        Returns:
            List of task text strings (everything after '- [ ] ').
        """
        # Find all unchecked tasks in both versions
        old_tasks = set(re.findall(r"^- \[ \] (.+(?:\n(?:  .+))*)", old_content, re.MULTILINE))
        new_tasks = re.findall(r"^- \[ \] (.+(?:\n(?:  .+))*)", new_content, re.MULTILINE)

        # Return tasks that are in new but not in old (preserving order)
        new_task_set = set(new_tasks) - old_tasks
        return [t for t in new_tasks if t in new_task_set]

    def _validate_task(self, task_metadata: dict) -> dict:
        """Validate a task against atomizer constraints.

        Checks that the task meets the configured constraints for:
        - Maximum estimated lines of code
        - Test specification requirement
        - Success criteria requirement

        Args:
            task_metadata: Parsed task metadata from _parse_task_metadata().

        Returns:
            Dict with validation results:
            - valid: Boolean indicating if all constraints are met
            - violations: List of constraint violation messages
        """
        violations = []
        constraints = self.task_constraints

        # Check estimated LoC
        max_loc = constraints.get("max_loc", 200)
        if task_metadata["est_loc"] is not None:
            if task_metadata["est_loc"] > max_loc:
                violations.append(
                    f"Estimated LoC ({task_metadata['est_loc']}) exceeds maximum ({max_loc})"
                )
        else:
            # No explicit estimate - try to infer from description
            # Heuristic: if description mentions "system", "full", "complete", etc. it's likely large
            desc_lower = (task_metadata["description"] + " " + task_metadata["title"]).lower()
            large_indicators = ["system", "full implementation", "complete", "entire", "all of"]
            if any(indicator in desc_lower for indicator in large_indicators):
                violations.append(
                    "Task appears large (no Est. LoC provided, description suggests significant scope). "
                    "Add 'Est. LoC: N' metadata or split into smaller tasks."
                )

        # Check test requirement
        if constraints.get("require_tests", True) and not task_metadata["tests"]:
            # Check if tests are mentioned in the description
            desc_lower = (task_metadata["description"] or "").lower()
            if "test" not in desc_lower:
                violations.append(
                    "Task does not specify tests. Add 'Tests: filename' metadata or mention tests in description."
                )

        # Check success criteria requirement
        if constraints.get("require_criteria", True) and not task_metadata["criteria"]:
            # Check if criteria are mentioned in the description
            desc_lower = (task_metadata["description"] or "").lower()
            criteria_keywords = ["success", "done when", "complete when", "criteria", "should"]
            if not any(kw in desc_lower for kw in criteria_keywords):
                violations.append(
                    "Task does not have explicit success criteria. Add 'Criteria: ...' metadata."
                )

        # Check risk level requirement
        if constraints.get("require_risk", True):
            if not task_metadata.get("risk"):
                violations.append(
                    "Task does not have risk level assigned. Add 'Risk: low|medium|high' metadata."
                )
            elif task_metadata["risk"] not in ("low", "medium", "high"):
                violations.append(
                    f"Invalid risk level '{task_metadata['risk']}'. Must be 'low', 'medium', or 'high'."
                )

        # Check context requirement
        if (
            constraints.get("require_context", True)
            and not task_metadata.get("context")
            and not task_metadata.get("context_file")
        ):
            violations.append(
                "Task does not have explicit context metadata. Add 'Context: ...' line or '<!-- context: path -->' annotation."
            )

        return {
            "valid": len(violations) == 0,
            "violations": violations,
        }

    def _validate_generated_tasks(
        self,
        old_content: str,
        new_content: str,
        *,
        new_task_ids: list[str] | None = None,
    ) -> dict:
        """Validate all newly generated tasks against constraints.

        Args:
            old_content: Tasklist content before planning.
            new_content: Tasklist content after planning.
            new_task_ids: Optional list of task IDs created by this planning pass.
                For providers with ID-based snapshots, fetch current details
                via get_task() instead of parsing snapshot text.
                Callers must compute this immediately after the planning agent
                returns to avoid including tasks added by external actors.

        Returns:
            Dict with validation results:
            - valid: Boolean indicating if all tasks pass validation
            - tasks: List of dicts with task metadata and validation results
            - violations_summary: Human-readable summary of all violations
        """
        if new_task_ids is not None and (
            self._is_mcp_provider() or isinstance(self.tasklist_provider, TkTasklistProvider)
        ):
            return self._validate_generated_provider_tasks(new_task_ids)

        new_tasks = self._extract_new_tasks(old_content, new_content)

        results = []
        all_violations = []

        for task_text in new_tasks:
            metadata = self._parse_task_metadata(task_text)
            validation = self._validate_task(metadata)

            results.append(
                {
                    "metadata": metadata,
                    "validation": validation,
                }
            )

            if not validation["valid"]:
                title = metadata["title"] or metadata["description"][:50]
                for v in validation["violations"]:
                    all_violations.append(f"- **{title}**: {v}")

        return {
            "valid": len(all_violations) == 0,
            "tasks": results,
            "violations_summary": "\n".join(all_violations) if all_violations else "",
        }

    def _is_mcp_provider(self) -> bool:
        """Check if the current tasklist provider is an active MCP provider.

        Returns False when the provider is in staging mode, since staged tasks
        live in a local file and should use file-based validation.
        """
        try:
            from millstone.artifact_providers.mcp import MCPTasklistProvider

            if not isinstance(self.tasklist_provider, MCPTasklistProvider):
                return False
            return not self.tasklist_provider._staging_mode
        except ImportError:
            return False

    def _validate_generated_provider_tasks(self, new_task_ids: list[str]) -> dict:
        """Validate newly generated provider tasks by fetching full details via get_task().

        MCP list_tasks() returns compact data (id/title/status only) to avoid large
        responses. This method fetches full task details for each new task so that
        metadata validation (tests, risk, criteria, context) works correctly.

        Args:
            new_task_ids: Pre-computed list of task IDs created by the current
                planning pass. Callers must compute this immediately after the
                planning agent returns to avoid picking up tasks added by
                external actors on shared MCP backlogs.
        """
        results = []
        all_violations = []

        for task_id in new_task_ids:
            task = self.tasklist_provider.get_task(task_id)
            if task is None:
                all_violations.append(
                    f"- **{task_id}**: failed to fetch task details via get_task()"
                )
                continue

            metadata: dict[str, Any] = {
                "title": task.title,
                "description": task.title,
                "est_loc": None,
                "tests": task.tests,
                "risk": task.risk,
                "criteria": task.criteria,
                "context": task.context,
                "context_file": None,
                "raw": task.raw or task.title,
            }
            if isinstance(self.tasklist_provider, TkTasklistProvider):
                parsed = self._parse_task_metadata(f"{task.title}\n{task.raw or ''}")
                metadata.update(
                    description=task.raw or task.title,
                    est_loc=parsed.get("est_loc"),
                    criteria=task.criteria or "\n".join(task.acceptance_criteria),
                )

            validation = self._validate_task(metadata)
            results.append(
                {
                    "metadata": metadata,
                    "validation": validation,
                }
            )

            if not validation["valid"]:
                for v in validation["violations"]:
                    all_violations.append(f"- **{task.title}**: {v}")

        return {
            "valid": len(all_violations) == 0,
            "tasks": results,
            "violations_summary": "\n".join(all_violations) if all_violations else "",
        }

    # =========================================================================
    # Planning
    # =========================================================================

    @staticmethod
    def _format_plan_tasks(tasks: list[TasklistItem]) -> str:
        blocks = []
        for task in tasks:
            lines = [f"- [ ] {task.title} (ID: {task.task_id}, status: {task.status.value})"]
            if task.dependency_ids:
                lines.append(f"  Depends on: {', '.join(task.dependency_ids)}")
            if task.raw:
                lines.append(task.raw)
            else:
                for label, value in (
                    ("Tests", task.tests),
                    ("Criteria", task.criteria),
                    ("Risk", task.risk),
                    ("Context", task.context),
                ):
                    if value:
                        lines.append(f"  {label}: {value}")
                lines.extend(f"  - {criterion}" for criterion in task.acceptance_criteria)
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks) or "No tasks."

    def run_plan(
        self,
        design_path: str,
        load_prompt_callback: Callable[[str], str] | None = None,
        run_agent_callback: Callable[..., str] | None = None,
        log_callback: Callable[..., None] | None = None,
        task_constraints: dict | None = None,
        *,
        reviewer_callback: Callable[..., str] | None = None,
        draft: PlanDraft | None = None,
    ) -> dict:
        """Break a design document into executable tasks for the tasklist.

        Local plans are reviewed as private revisions. The pipeline publishes the
        approved revision after any configured human gate. Remote providers use
        their own staging or snapshot contracts.

        After initial task generation, validates tasks against atomizer constraints
        (max LoC, test requirements, success criteria). If tasks violate constraints,
        prompts the agent to split/fix them up to max_split_attempts times.

        Args:
            design_path: Path to the design file to break into tasks.
            load_prompt_callback: Callback to load prompt templates.
            run_agent_callback: Callback to invoke the LLM agent.
            log_callback: Optional callback for logging events.

        Returns:
            Dict with plan results including:
            - success: Boolean indicating if tasks were added successfully
            - tasks_added: Number of new tasks added to the tasklist
            - validation: Task validation results (if tasks were added)
        """
        if load_prompt_callback is None:
            raise ValueError("load_prompt_callback is required")
        if run_agent_callback is None:
            raise ValueError("run_agent_callback is required")
        if draft is None and isinstance(
            self.tasklist_provider, (FileTasklistProvider, TkTasklistProvider)
        ):
            draft = PlanDraft.create(self.work_dir, self.tasklist_provider)
        if draft is not None:
            manager = copy(self)
            manager.tasklist_provider = draft.queue
            if task_constraints is not None:
                manager.task_constraints = task_constraints
            result = manager._run_plan_impl(
                design_path,
                load_prompt_callback,
                run_agent_callback,
                log_callback,
                reviewer_callback=reviewer_callback,
                draft=draft,
            )
            result["draft_id"] = draft.root.name
            if result.get("success"):
                result.update(staged=True, staging_file=str(draft.root))
                progress(f"Review candidate tasks and operator checklist in {draft.revision}")
            return result
        self._inject_agent_callbacks(run_agent_callback)

        # Deferred MCP writes: when the tasklist provider is MCP-backed and the
        # approval gate is active, redirect the agent to write to a local staging
        # file instead of MCP.  Uses the staging() context manager for exception
        # safety — staging mode is always reset on exit.
        staging_active = self._should_stage_tasks()
        staging_path = self._get_task_staging_path() if staging_active else None
        _staging_stack = contextlib.ExitStack()
        if staging_active:
            from millstone.artifact_providers.mcp import MCPTasklistProvider

            assert staging_path is not None
            assert isinstance(self.tasklist_provider, MCPTasklistProvider)
            progress(
                f"[staging] MCP write deferred — approval gate active; writing to {staging_path}"
            )
            staging_path.parent.mkdir(parents=True, exist_ok=True)
            staging_path.touch(exist_ok=False)
            _staging_stack.enter_context(self.tasklist_provider.staging(staging_path))

        # Use passed constraints or fall back to instance variable
        if task_constraints is not None:
            saved_constraints = self.task_constraints
            self.task_constraints = task_constraints
        else:
            saved_constraints = None

        try:
            result = self._run_plan_impl(
                design_path=design_path,
                load_prompt_callback=load_prompt_callback,
                run_agent_callback=run_agent_callback,
                log_callback=log_callback,
                reviewer_callback=reviewer_callback,
            )
            if staging_active and result.get("success"):
                result["staged"] = True
                result["staging_file"] = str(staging_path)
            return result
        finally:
            _staging_stack.close()
            if saved_constraints is not None:
                self.task_constraints = saved_constraints

    def _run_plan_impl(
        self,
        design_path: str,
        load_prompt_callback: Callable[[str], str] | None = None,
        run_agent_callback: Callable[..., str] | None = None,
        log_callback: Callable[..., None] | None = None,
        reviewer_callback: Callable[..., str] | None = None,
        draft: PlanDraft | None = None,
    ) -> dict:
        """Internal implementation of run_plan."""
        progress(f"Running planning agent for: {design_path}")

        # Read the design file
        design_file = Path(design_path)
        if not design_file.is_absolute():
            design_file = self.repo_dir / design_file
        design_id = design_file.stem
        design = self.design_provider.get_design(design_id)
        if design is None:
            error_msg = f"Design file not found: {design_path}"
            if log_callback:
                log_callback("plan_failed", design_path=design_path, reason="file_not_found")
            print(f"\n=== Planning Failed ===\n{error_msg}")
            return {"success": False, "tasks_added": 0, "error": error_msg}
        if design.status == DesignStatus.draft:
            progress(f"Warning: Planning design {design_id} with draft status (unreviewed)")
        if load_prompt_callback is None:
            raise ValueError("load_prompt_callback is required")
        if run_agent_callback is None:
            raise ValueError("run_agent_callback is required")

        design_content = read_project_text(design_file) if design_file.exists() else design.body

        # Reset rollback baseline so this session's initial state is captured,
        # not a stale baseline from a previous planning run.
        reset_baseline = getattr(self.tasklist_provider, "reset_snapshot_baseline", None)
        if callable(reset_baseline):
            reset_baseline()

        # Read current tasklist via provider snapshot for backend-agnostic rollback.
        try:
            original_tasklist_content = self.tasklist_provider.get_snapshot()
        except FileNotFoundError:
            error_msg = f"Tasklist file not found: {self.tasklist}"
            if log_callback:
                log_callback("plan_failed", design_path=design_path, reason="tasklist_not_found")
            print(f"\n=== Planning Failed ===\n{error_msg}")
            return {"success": False, "tasks_added": 0, "error": error_msg}
        # Callbacks are validated and injected by the run_plan() entry point.

        # State tracking for the loop
        state: dict[str, Any] = {
            "split_attempts": 0,
            "validation": {"valid": False, "violations_summary": ""},
        }

        # Accumulate task IDs created by this planning session's agent calls.
        # We snapshot IDs immediately before and after each agent call, so
        # external tasks added on shared MCP backlogs between calls are excluded.
        planner_task_ids: set[str] = (
            {t.task_id for t in draft.queue.list_tasks()} if draft else set()
        )
        excluded_task_ids: set[str] = set()

        tasklist_placeholders = self.tasklist_provider.get_prompt_placeholders()

        if draft:
            tasklist_placeholders = {
                "TASKLIST_APPEND_INSTRUCTIONS": draft.instructions,
                "TASKLIST_UPDATE_INSTRUCTIONS": draft.instructions,
                "TASKLIST_READ_INSTRUCTIONS": "Use the supplied candidate records. Read only.",
            }

        def restore_tasklist() -> None:
            if draft:
                return  # Rejected proposals are private and remain inspectable.
            if isinstance(self.tasklist_provider, TkTasklistProvider):
                self.tasklist_provider.restore_snapshot(
                    original_tasklist_content, created_task_ids=planner_task_ids
                )
            else:
                self.tasklist_provider.restore_snapshot(original_tasklist_content)

        def _snapshot_and_run(prompt: str) -> None:
            """Validate a local proposal or identify additions on a remote provider."""
            if draft:
                retries = max(0, self.task_constraints.get("max_split_attempts", 2))
                request = prompt
                for attempt in range(retries + 1):
                    response = run_agent_callback(request)
                    try:
                        draft.accept_response(response)
                    except ValueError as error:
                        replace_project_bytes(
                            draft.root / "invalid-response.txt", response.encode()
                        )
                        if attempt >= retries:
                            raise
                        state["split_attempts"] += 1
                        request = f"{prompt}\nRejected proposal:\n{response}\nCorrect this mechanical error: {error}"
                        continue
                    self.tasklist_provider = draft.queue
                    planner_task_ids.clear()
                    planner_task_ids.update(t.task_id for t in draft.queue.list_tasks())
                    return
            _invalidate_tasklist_cache(self.tasklist_provider)
            ids_before_call = {t.task_id for t in self.tasklist_provider.list_tasks()}
            run_agent_callback(prompt)
            _invalidate_tasklist_cache(self.tasklist_provider)
            ids_after_call = {t.task_id for t in self.tasklist_provider.list_tasks()}
            planner_task_ids.update(ids_after_call - ids_before_call)
            # Also remove any IDs the agent deleted during a split/fix
            planner_task_ids.intersection_update(ids_after_call)

        def candidate_tasks() -> list[TasklistItem]:
            tasks = [
                t for t in self.tasklist_provider.list_tasks() if t.task_id in planner_task_ids
            ]
            if self._is_mcp_provider():
                return [self.tasklist_provider.get_task(t.task_id) or t for t in tasks]
            return tasks

        def proposal() -> str:
            records = self._format_plan_tasks(candidate_tasks())
            if draft:
                records += "\nOperator checklist and dependency map:\n" + json.dumps(
                    draft.checklist()
                )
            return records

        def produce_tasks(feedback: str | None = None) -> list[TasklistItem]:
            """Inner producer that handles both initial generation and refinement."""
            if feedback:
                # Get tasks the agent added so far for the fix prompt.
                # A revision replaces only this run’s candidate set.
                current_added = proposal()

                fix_prompt = load_prompt_callback("plan_fix_prompt.md")
                fix_prompt = fix_prompt.replace("{{DESIGN_CONTENT}}", design_content)
                fix_prompt = fix_prompt.replace("{{PLAN_CONTENT}}", current_added)
                fix_prompt = fix_prompt.replace("{{FEEDBACK}}", feedback)
                if draft:
                    fix_prompt += "\nExisting backlog (read-only):\n" + self._format_plan_tasks(
                        draft.live.list_tasks()
                    )
                fix_prompt = apply_provider_placeholders(fix_prompt, tasklist_placeholders)
                # Backward-compat: custom --prompts-dir templates may still use {{TASKLIST_PATH}}
                fix_prompt = fix_prompt.replace("{{TASKLIST_PATH}}", self.tasklist)
                _snapshot_and_run(fix_prompt)
            else:
                # Initial generation
                plan_prompt = load_prompt_callback("plan_prompt.md")
                plan_prompt = plan_prompt.replace("{{DESIGN_CONTENT}}", design_content)
                backlog = original_tasklist_content
                if isinstance(self.tasklist_provider, TkTasklistProvider):
                    backlog = "\n".join(
                        f"- {t.task_id}: {t.title} ({t.status.value})"
                        for t in self.tasklist_provider.list_tasks()
                    )
                if draft:
                    backlog = self._format_plan_tasks(draft.live.list_tasks())
                plan_prompt = plan_prompt.replace("{{TASKLIST_CONTENT}}", backlog)
                max_loc = self.task_constraints.get("max_loc", 200)
                plan_prompt = plan_prompt.replace("{{MAX_LOC}}", str(max_loc))
                plan_prompt = apply_provider_placeholders(plan_prompt, tasklist_placeholders)
                # Backward-compat: custom --prompts-dir templates may still use {{TASKLIST_PATH}}
                plan_prompt = plan_prompt.replace("{{TASKLIST_PATH}}", self.tasklist)
                _snapshot_and_run(plan_prompt)

            # Mechanical validation loop (Atomizer)
            original = "" if draft else original_tasklist_content
            new_content = self.tasklist_provider.get_snapshot()
            new_task_ids = list(planner_task_ids)
            validation = self._validate_generated_tasks(
                original, new_content, new_task_ids=new_task_ids
            )

            max_split_attempts = self.task_constraints.get("max_split_attempts", 2)
            split_attempt = 0
            while not validation["valid"] and split_attempt < max_split_attempts:
                split_attempt += 1
                state["split_attempts"] += 1
                progress(
                    f"Task validation failed (attempt {split_attempt}/{max_split_attempts}), requesting fixes..."
                )

                split_prompt = load_prompt_callback("task_split_prompt.md")
                split_prompt = split_prompt.replace(
                    "{{VIOLATIONS}}", validation["violations_summary"]
                )
                split_prompt = split_prompt.replace("{{TASKLIST_CONTENT}}", proposal())
                split_prompt = split_prompt.replace(
                    "{{MAX_LOC}}", str(self.task_constraints.get("max_loc", 200))
                )
                split_prompt = apply_provider_placeholders(split_prompt, tasklist_placeholders)
                # Backward-compat: custom --prompts-dir templates may still use {{TASKLIST_PATH}}
                split_prompt = split_prompt.replace("{{TASKLIST_PATH}}", self.tasklist)

                _snapshot_and_run(split_prompt)
                # planner_task_ids already updated by _snapshot_and_run
                new_task_ids = list(planner_task_ids)
                validation = self._validate_generated_tasks(
                    original,
                    self.tasklist_provider.get_snapshot(),
                    new_task_ids=new_task_ids,
                )

            state["validation"] = validation
            return candidate_tasks()

        def review_tasks(tasks: list[TasklistItem]) -> dict:
            still_excluded = sorted(planner_task_ids & excluded_task_ids)
            if still_excluded:
                return {
                    "approved": False,
                    "feedback": [f"Remove out-of-scope tasks: {', '.join(still_excluded)}."],
                }
            try:
                before = draft.fingerprint() if draft else None
                review = self.review_plan(
                    design_path=design_path,
                    design_content=design_content,
                    plan_content=proposal(),
                    proposed_task_ids=[t.task_id for t in tasks],
                    tasklist_placeholders=tasklist_placeholders,
                    load_prompt_callback=load_prompt_callback,
                    run_agent_callback=reviewer_callback or run_agent_callback,
                    log_callback=log_callback,
                )
                if draft and before != draft.fingerprint():
                    raise ValueError("Plan changed during review")
                excluded_task_ids.update(review.get("out_of_scope_task_ids", []))
                if draft:
                    state["draft_digest"] = before
                    replace_project_bytes(draft.root / "review.json", json.dumps(review).encode())
                return review
            finally:
                self._inject_agent_callbacks(run_agent_callback)

        # Run the generic loop
        loop = ArtifactReviewLoop(
            name="Planner",
            producer=produce_tasks,
            reviewer=review_tasks,
            is_approved=lambda v: v.get("approved", False),
            validator=lambda _: (
                state["validation"]["valid"],
                state["validation"]["violations_summary"],
            ),
            max_cycles=self.max_cycles,
        )

        initial_feedback = None
        if draft and planner_task_ids:
            review_path = draft.root / "review.json"
            previous = json.loads(review_path.read_text()) if review_path.exists() else {}
            excluded_task_ids.update(previous.get("out_of_scope_task_ids", []))
            initial_feedback = "Resume this candidate. " + "\n".join(previous.get("feedback", []))
        loop_result = loop.run(initial_feedback=initial_feedback)

        # Revert on loop failure to ensure rejected tasks don't persist
        if not loop_result.success:
            restore_tasklist()

        final_tasks = loop_result.artifact or []
        tasks_added = len(final_tasks)

        if loop_result.success and tasks_added > 0:
            checker = ReferenceIntegrityChecker(
                opportunity_provider=self.opportunity_provider,
                design_provider=self.design_provider,
            )
            try:
                checker.check_tasks(self.tasklist_provider.list_tasks())
            except ReferenceIntegrityError as exc:
                restore_tasklist()
                if log_callback:
                    log_callback(
                        "plan_failed",
                        design_path=design_path,
                        reason="reference_integrity_failed",
                        integrity_error=str(exc),
                    )
                print()
                print("=== Planning Failed ===")
                print("Reference integrity check failed:")
                for violation in exc.violations:
                    print(f"  - {violation}")
                return {
                    "success": False,
                    "tasks_added": 0,
                    "error": "Reference integrity check failed",
                    "integrity_error": str(exc),
                }

            result = {
                "success": True,
                "tasks_added": tasks_added,
                "approved_task_ids": [task.task_id for task in final_tasks],
                **({"draft_digest": state["draft_digest"]} if draft else {}),
                "validation": state["validation"],
            }
            try:
                self.design_provider.update_design_status(design_id, DesignStatus.approved)
            except Exception as e:
                progress(
                    f"Warning: Failed to update design status to approved for {design_id}: {e}"
                )

            if log_callback:
                log_callback(
                    "plan_completed",
                    design_path=design_path,
                    tasks_added=str(tasks_added),
                    validation_passed=str(state["validation"]["valid"]),
                    split_attempts=str(state["split_attempts"]),
                    plan_attempts=str(loop_result.cycles),
                )

            print()
            print("=== Planning Complete ===")
            print(f"Design: {design_path}")
            print(f"Tasks proposed: {tasks_added}" if draft else f"Tasks added: {tasks_added}")

            if state["split_attempts"] > 0 or loop_result.cycles > 1:
                print(
                    f"Tasks finalized after {loop_result.cycles} review cycle(s) and {state['split_attempts']} split attempt(s)"
                )
        else:
            result = {
                "success": False,
                "tasks_added": 0,
                "error": loop_result.error or "No tasks added",
            }
            if log_callback:
                log_callback("plan_failed", design_path=design_path, reason=result["error"])
            print(f"\n=== Planning Failed ===\n{result['error']}")

        return result

    # =========================================================================
    # Opportunity selection
    # =========================================================================

    def _select_opportunity(
        self, opportunities: list[Opportunity] | None = None
    ) -> Opportunity | None:
        """Return the top identified opportunity by priority and ROI.

        When *opportunities* is provided (e.g. read from a staging file), uses
        that list directly.  Otherwise queries the configured provider.

        Returns:
            Opportunity or None if no identified opportunities found.
        """
        from millstone.artifacts.models import OpportunityStatus

        if opportunities is None:
            opportunities = self.opportunity_provider.list_opportunities()
        identified = [o for o in opportunities if o.status == OpportunityStatus.identified]

        if not identified:
            return None

        return max(identified, key=lambda opportunity: opportunity.selection_key)

    # =========================================================================
    # Full cycle
    # =========================================================================

    def run_cycle(
        self,
        has_remaining_tasks_callback: Callable[[], bool] | None = None,
        run_callback: Callable[[], int] | None = None,
        run_analyze_callback: Callable[[str | None], dict] | None = None,
        run_design_callback: Callable[..., dict] | None = None,
        review_design_callback: Callable[[str], dict] | None = None,
        run_plan_callback: Callable[[str], dict] | None = None,
        run_eval_callback: Callable[[], dict] | None = None,
        eval_on_commit: bool = False,
        log_callback: Callable[..., None] | None = None,
        save_checkpoint_callback: Callable[..., None] | None = None,
    ) -> int:
        """Run the full autonomous cycle: analyze -> design -> plan -> build -> eval.

        This is the entry point for "just improve this project" mode. Chains together
        all the outer loops with the existing inner loop (build-review-commit).

        If there are pending tasks in the tasklist, skips analysis/design/plan and
        goes directly to executing tasks. If no pending tasks, runs analysis to find
        opportunities, designs a solution for the top opportunity, breaks it into
        tasks, then executes those tasks.

        Approval gates (approve_opportunities, approve_designs, approve_plans) pause
        the cycle at each phase for human review. Set these to False (or use --no-approve)
        for fully autonomous operation.

        Args:
            has_remaining_tasks_callback: Callback to check if tasklist has tasks.
            run_callback: Callback to run the inner loop (task execution).
            run_analyze_callback: Callback to run analysis.
            run_design_callback: Callback to run design.
            review_design_callback: Callback to review design.
            run_plan_callback: Callback to run planning.
            run_eval_callback: Callback to run evaluation.
            eval_on_commit: Whether eval_on_commit is enabled.
            log_callback: Optional callback for logging events.

        Returns:
            Exit code: 0 on success, 1 on failure or halt.
        """
        # Initialize cycle logging
        self._setup_cycle_logging()

        # Step 1: Check for pending tasks first
        if has_remaining_tasks_callback and has_remaining_tasks_callback():
            if run_callback is None:
                raise ValueError("run_callback is required")
            self._cycle_log("SKIP", "Pending tasks found in tasklist, skipping to execution")
            progress("Pending tasks found in tasklist. Executing tasks...")
            result = run_callback()
            self._cycle_log_complete("SUCCESS" if result == 0 else "FAILED")
            return result

        # Step 2: No pending tasks - Determine objective
        # Priority: 1. Roadmap goal, 2. Highest ROI opportunity
        roadmap_goal = self._get_next_roadmap_goal()
        selected = None

        if roadmap_goal:
            progress(f"Found goal in roadmap: {roadmap_goal[:50]}...")
            self._cycle_log("SELECT", f"Roadmap Goal: {roadmap_goal}")
        else:
            # No pending tasks and no roadmap - run analysis to find opportunities
            if run_analyze_callback is None:
                raise ValueError("run_analyze_callback is required")
            progress("No pending tasks or roadmap goals. Running analysis...")
            analyze_result = run_analyze_callback(None)

            if not analyze_result.get("success", False):
                self._cycle_log("ANALYZE", "Failed - no opportunities created")
                self._cycle_log_complete("FAILED")
                progress("Analysis failed. Cannot continue cycle.")
                return 1

            opportunity_count = analyze_result.get("opportunity_count", 0)
            self._cycle_log("ANALYZE", f"Found {opportunity_count} opportunities")

            if analyze_result.get("no_opportunities"):
                self._cycle_log_complete("SUCCESS")
                progress("No opportunities found. Cycle complete.")
                return 0

            # When opportunities were staged to a local file (deferred MCP write),
            # read them from the staging file for selection.
            _staged_opps = None
            if analyze_result.get("staged"):
                _staging_file = analyze_result["staging_file"]
                _file_prov = FileOpportunityProvider(Path(_staging_file))
                _staged_opps = _file_prov.list_opportunities()

            selected = self._select_opportunity(opportunities=_staged_opps)
            if not selected:
                self._cycle_log("SELECT", "No opportunities found")
                self._cycle_log_complete("SUCCESS")
                progress("No opportunities found. Cycle complete.")
                return 0
            self._cycle_log(
                "SELECT",
                json.dumps(
                    {
                        "opportunity_id": selected.opportunity_id,
                        "title": selected.title,
                        "roi_score": selected.roi_score,
                        "requires_design": selected.requires_design,
                    }
                ),
            )
            from millstone.artifacts.models import OpportunityStatus

            # Skip MCP status update when staged — opportunities haven't been
            # written to MCP yet; update the staging file instead.
            if analyze_result.get("staged"):
                _file_prov = FileOpportunityProvider(Path(analyze_result["staging_file"]))
                _file_prov.update_opportunity_status(
                    selected.opportunity_id, OpportunityStatus.adopted
                )
            else:
                self.opportunity_provider.update_opportunity_status(
                    selected.opportunity_id, OpportunityStatus.adopted
                )
            self._cycle_log(
                "ADOPT",
                json.dumps(
                    {
                        "opportunity_id": selected.opportunity_id,
                        "title": selected.title,
                        "status": OpportunityStatus.adopted.value,
                    }
                ),
            )

        # Approval gate: pause after analyze for human to pick opportunity
        # (Skip if using roadmap, as roadmap is human-curated)
        if not roadmap_goal and self.approve_opportunities:
            self._cycle_log("GATE", "Paused at opportunities approval gate")
            self._cycle_log_complete("HALTED")
            progress("")
            progress("=" * 60)
            progress("APPROVAL GATE: Opportunities identified")
            progress("=" * 60)
            progress("")
            if selected is not None:
                progress(f"Selected opportunity: {selected.opportunity_id} ({selected.title})")
            if analyze_result.get("staged"):
                progress(
                    f"Review the staged opportunities in: {analyze_result['staging_file']}"
                    " and re-run with:"
                )
            else:
                from millstone.artifact_providers.mcp import MCPOpportunityProvider

                if isinstance(self.opportunity_provider, MCPOpportunityProvider):
                    progress(
                        f"Review the opportunities in: {self.opportunity_provider._mcp_server}"
                        " and re-run with:"
                    )
                else:
                    progress("Review opportunities.md and re-run with:")
            progress("  millstone --design '<opportunity description>'")
            progress("")
            progress("Or run with --no-approve for fully autonomous operation.")
            if save_checkpoint_callback is not None:
                opportunity_text = selected.title if selected is not None else ""
                # Include pending MCP sync info when opportunities were staged.
                pending_syncs: list[dict[str, Any]] = []
                if analyze_result.get("staged"):
                    pending_syncs.append(
                        {
                            "type": "opportunities",
                            "staging_file": analyze_result["staging_file"],
                            "last_synced_index": 0,
                            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    )
                save_checkpoint_callback(
                    "analyze_complete",
                    opportunity=opportunity_text,
                    pending_mcp_syncs=pending_syncs if pending_syncs else None,
                )
            return 0

        # Step 4: Design
        if run_design_callback is None:
            raise ValueError("run_design_callback is required")
        if roadmap_goal:
            objective = roadmap_goal
        else:
            assert selected is not None
            objective = selected.title
        progress(f"Designing solution for: {objective}")
        if selected is not None:
            design_result = run_design_callback(
                objective,
                opportunity_id=selected.opportunity_id,
            )
        else:
            design_result = run_design_callback(objective)

        if not design_result.get("success", False):
            self._cycle_log("DESIGN", "Failed - no design artifact created")
            self._cycle_log_complete("FAILED")
            progress("Design failed. Halting for human review.")
            return 1

        design_path = design_result.get("design_file")
        design_id = design_result.get("design_id")
        design_ref = design_path or design_id
        if not design_ref:
            self._cycle_log("DESIGN", "Failed - no design reference returned")
            self._cycle_log_complete("FAILED")
            progress("Design failed. Halting for human review.")
            return 1
        self._cycle_log("DESIGN", f"Created {design_ref}")

        # Step 5: Review design (if configured)
        if self.review_designs:
            if review_design_callback is None:
                raise ValueError("review_design_callback is required")
            review_result = review_design_callback(design_ref)
            verdict = review_result.get("verdict", "UNKNOWN")
            self._cycle_log("REVIEW", verdict)
            if not review_result.get("approved", False):
                self._cycle_log_complete("FAILED")
                progress("Design needs revision. Halting for human review.")
                return 1

        # Approval gate: pause after design for human review
        if self.approve_designs:
            self._cycle_log("GATE", "Paused at design approval gate")
            self._cycle_log_complete("HALTED")
            progress("")
            progress("=" * 60)
            progress("APPROVAL GATE: Design created")
            progress("=" * 60)
            progress("")
            progress(f"Review the design: {design_ref}")
            progress("Then re-run with:")
            progress(f"  millstone --plan {design_ref}")
            progress("")
            progress("Or run with --no-approve for fully autonomous operation.")
            if save_checkpoint_callback is not None:
                # Include pending MCP sync info when design was staged.
                design_pending_syncs: list[dict[str, Any]] = []
                if design_result.get("staged"):
                    design_pending_syncs.append(
                        {
                            "type": "designs",
                            "staging_file": design_result["staging_file"],
                            "last_synced_index": 0,
                            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    )
                save_checkpoint_callback(
                    "design_complete",
                    design_path=design_ref,
                    opportunity=objective,
                    pending_mcp_syncs=design_pending_syncs if design_pending_syncs else None,
                )
            return 0

        # Step 6: Plan
        if run_plan_callback is None:
            raise ValueError("run_plan_callback is required")
        progress("Breaking design into tasks...")
        plan_result = run_plan_callback(design_ref)

        if not plan_result.get("success", False):
            self._cycle_log("PLAN", "Failed - no tasks added")
            self._cycle_log_complete("FAILED")
            progress("Planning failed. Halting for human review.")
            return 1

        tasks_added = plan_result.get("tasks_added", 0)
        self._cycle_log("PLAN", f"Added {tasks_added} tasks to tasklist")

        # Approval gate: pause after plan for human review
        if self.approve_plans:
            self._cycle_log("GATE", "Paused at plan approval gate")
            self._cycle_log_complete("HALTED")
            progress("")
            progress("=" * 60)
            progress("APPROVAL GATE: Review proposed tasks before publication")
            progress("=" * 60)
            progress("")
            if plan_result.get("staged"):
                progress(f"Review the staged tasks in: {plan_result['staging_file']}")
            else:
                from millstone.artifact_providers.mcp import MCPTasklistProvider

                if isinstance(self.tasklist_provider, MCPTasklistProvider):
                    label_str = (
                        ", ".join(self.tasklist_provider._labels)
                        if self.tasklist_provider._labels
                        else "none"
                    )
                    progress(
                        f"Review the new tasks in: {self.tasklist_provider._mcp_server}"
                        f" (labels: {label_str})"
                    )
                else:
                    progress(f"Review the new tasks in: {self.tasklist}")
            progress("Then re-run to execute:")
            progress("  millstone")
            progress("")
            progress("Or run with --no-approve for fully autonomous operation.")
            if save_checkpoint_callback is not None:
                # Include pending MCP sync info when tasks were staged.
                plan_pending_syncs: list[dict[str, Any]] = []
                if plan_result.get("staged"):
                    plan_pending_syncs.append(pending_publication(plan_result))
                save_checkpoint_callback(
                    "plan_complete",
                    design_path=design_ref,
                    tasks_created=tasks_added,
                    pending_mcp_syncs=plan_pending_syncs if plan_pending_syncs else None,
                )
            return 0

        # Step 7: Run inner loop (existing task execution)
        if run_callback is None:
            raise ValueError("run_callback is required")
        progress("Executing tasks...")
        self._cycle_log("EXECUTE", "Starting task execution")
        result = run_callback()

        if result == 0:
            self._cycle_log("EXECUTE", "All tasks completed successfully")
            if roadmap_goal:
                self._mark_roadmap_goal_complete(roadmap_goal)
        else:
            self._cycle_log("EXECUTE", "Task execution failed or halted")

        # Step 8: Final eval (if eval_on_commit is enabled)
        # Note: eval is already run during the inner loop if eval_on_commit is True
        # This is just for logging the final state
        if result == 0 and eval_on_commit and run_eval_callback:
            # Run a final eval and log the result
            eval_result = run_eval_callback()
            tests = eval_result.get("tests", {})
            passed = tests.get("passed", 0)
            total = tests.get("total", 0)
            coverage = eval_result.get("coverage", {})
            if coverage:
                cov_pct = round(coverage.get("line_rate", 0) * 100, 1)
                self._cycle_log("EVAL", f"{passed}/{total} tests passed, coverage {cov_pct}%")
            else:
                self._cycle_log("EVAL", f"{passed}/{total} tests passed")
            progress("Cycle completed successfully with evals.")

        self._cycle_log_complete("SUCCESS" if result == 0 else "FAILED")
        return result
