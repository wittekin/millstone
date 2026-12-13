#!/usr/bin/env python3
"""
Builder-Reviewer Orchestrator

Wraps stochastic LLM calls in a deterministic builder-reviewer workflow.

Usage:
    python orchestrate.py [--max-cycles N] [--loc-threshold N]
"""

import argparse
import contextlib
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from typing import Any, cast

from millstone import __version__
from millstone.agent_providers import (
    AgentExecutionError,
    CLIProvider,
    CLIResult,
    get_provider,
    list_providers,
)
from millstone.artifact_providers.file import FileTasklistProvider
from millstone.artifact_providers.tk import TkTasklistProvider
from millstone.artifacts.eval_manager import EvalManager
from millstone.artifacts.evidence_store import (
    EvidenceStore,
    make_design_review_evidence,
    make_eval_evidence,
    make_review_evidence,
)
from millstone.artifacts.models import Opportunity, TasklistItem, TaskStatus
from millstone.artifacts.tasklist import TasklistManager
from millstone.config import (
    CONFIG_FILE_NAME,
    DEFAULT_CONFIG,
    DEFAULT_POLICY,
    DEFAULT_PROJECT_CONFIG,
    POLICY_FILE_NAME,
    PROJECT_FILE_NAME,
    STATE_FILE_NAME,
    # Constants
    WORK_DIR_NAME,
    PolicyConfigError,
    detect_project_type,
    get_default_commands,
    load_config,
    load_policy,
    load_project_config,
    tomllib,
)
from millstone.loops.engine import ArtifactReviewLoop, LoopResult
from millstone.loops.inner import InnerLoopManager
from millstone.loops.operator_checks import OperatorChecks
from millstone.loops.outer import OuterLoopManager
from millstone.loops.plan_draft import PlanDraft, pending_publication
from millstone.loops.registry_adapter import LoopRegistryAdapter
from millstone.policy.capability import CapabilityPolicyGate, CapabilityTier
from millstone.policy.effects import EffectClass, EffectIntent, EffectPolicyGate, NoOpEffectProvider
from millstone.policy.schemas import (
    ReviewDecision,
    ReviewStatus,
    parse_design_review,
    parse_review_decision,
    parse_review_json,
    parse_task_repair_proposal,
)
from millstone.runtime.context import ContextManager
from millstone.runtime.decision_gate import (
    DECISION_GATE_EXIT_CODE,
    DecisionGate,
    DecisionGateHalt,
)
from millstone.runtime.profile import ProfileRegistry
from millstone.runtime.release import prepare_changelog
from millstone.runtime.verification import Verification, VerificationResult
from millstone.utils import (
    cli_error_guidance,
    extract_claude_result,
    filter_reasoning_traces,
    format_elapsed,
    is_empty_response,
    is_whitespace_or_comment_only_change,
    progress,
    read_project_text,
    replace_project_bytes,
    summarize_diff,
    summarize_output,
)


@dataclass
class BuilderArtifact:
    """Artifact produced by the builder agent."""

    output: str
    git_status: str
    git_diff: str
    builder_committed: bool = False
    task_repair: TasklistItem | None = None
    sanity_flags: str | None = None
    review_base: str | None = None
    commit_parent: str = ""
    verification: VerificationResult | None = None


@dataclass
class BuilderVerdict:
    """Verdict produced by the reviewer agent."""

    approved: bool
    decision: ReviewDecision | None
    raw_output: str
    feedback: str


class PreflightError(Exception):
    """Raised when pre-flight checks fail."""

    pass


_EFFORT_ROLES = ("builder", "reviewer", "sanity", "analyzer", "release_eng", "sre")
_EFFORT_LEVELS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh"),
    "antigravity": ("none", "low", "medium", "high", "xhigh", "max"),
}


class ConfigurationError(RuntimeError):
    """Raised when runtime wiring does not match configured loop contracts."""


DEFAULT_LOC_THRESHOLD: int = cast(int, DEFAULT_CONFIG["loc_threshold"])
_ORCHESTRATOR_INTERNAL_ROLES = {"default", "sanity", "analyzer", "release_eng", "sre"}
__all__ = [
    "CONFIG_FILE_NAME",
    "ConfigurationError",
    "DEFAULT_CONFIG",
    "DEFAULT_POLICY",
    "DEFAULT_PROJECT_CONFIG",
    "Orchestrator",
    "POLICY_FILE_NAME",
    "PROJECT_FILE_NAME",
    "PreflightError",
    "STATE_FILE_NAME",
    "WORK_DIR_NAME",
    "detect_project_type",
    "filter_reasoning_traces",
    "get_default_commands",
    "is_empty_response",
    "load_config",
    "load_policy",
    "load_project_config",
    "summarize_output",
]


def _configure_python_logging_for_verbosity(log_verbosity: str) -> None:
    """Configure stdlib logging so DEBUG events are visible in verbose mode."""
    if log_verbosity != "verbose":
        return

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    if root_logger.handlers:
        for handler in root_logger.handlers:
            if handler.level > logging.DEBUG:
                handler.setLevel(logging.DEBUG)
        return

    handler = logging.StreamHandler()
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    root_logger.addHandler(handler)


def _ensure_tasklist_file(tasklist_path: Path) -> None:
    """Create a minimal tasklist file if it does not exist."""
    if tasklist_path.exists():
        return
    tasklist_path.parent.mkdir(parents=True, exist_ok=True)
    tasklist_path.write_text("# Tasklist\n", encoding="utf-8")


def _extract_backlog_items(backlog_text: str) -> list[tuple[str, str]]:
    """Extract backlog items from markdown/plain text into (status, task_text)."""
    items: list[tuple[str, str]] = []
    in_code_block = False

    # Prefer explicit task-like syntax when present.
    has_structured_tasks = bool(
        re.search(
            r"^\s*(?:[-*]\s+\[[ xX]\]\s+|[-*]\s+|\d+[.)]\s+|\[[ xX]\]\s+|TODO[:\-]\s+)",
            backlog_text,
            re.MULTILINE,
        )
    )

    for raw_line in backlog_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if stripped.startswith("#") or stripped.startswith("<!--"):
            continue

        # Checked/unchecked markdown checkbox list items.
        checkbox_match = re.match(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$", raw_line)
        if checkbox_match:
            status = "x" if checkbox_match.group(1).strip().lower() == "x" else " "
            items.append((status, checkbox_match.group(2).strip()))
            continue

        # Bare checkbox without markdown bullet.
        bare_checkbox_match = re.match(r"^\s*\[([ xX])\]\s+(.+?)\s*$", raw_line)
        if bare_checkbox_match:
            status = "x" if bare_checkbox_match.group(1).strip().lower() == "x" else " "
            items.append((status, bare_checkbox_match.group(2).strip()))
            continue

        # Bullet lists.
        bullet_match = re.match(r"^\s*[-*]\s+(.+?)\s*$", raw_line)
        if bullet_match:
            items.append((" ", bullet_match.group(1).strip()))
            continue

        # Numbered lists.
        numbered_match = re.match(r"^\s*\d+[.)]\s+(.+?)\s*$", raw_line)
        if numbered_match:
            items.append((" ", numbered_match.group(1).strip()))
            continue

        # TODO-prefixed lines.
        todo_match = re.match(r"^\s*TODO[:\-]\s+(.+?)\s*$", raw_line, re.IGNORECASE)
        if todo_match:
            items.append((" ", todo_match.group(1).strip()))
            continue

        # Plain-text migration fallback for line-oriented backlogs.
        if not has_structured_tasks:
            items.append((" ", stripped))

    return items


def _migrate_local_backlog(source_path: Path, output_path: Path) -> dict[str, Any]:
    """Convert a local backlog file into canonical markdown tasklist format."""
    if not source_path.exists():
        raise FileNotFoundError(f"Backlog file not found: {source_path}")

    backlog_text = read_project_text(source_path)
    items = _extract_backlog_items(backlog_text)
    if not items:
        raise ValueError(
            "No actionable backlog items found. Use bullet/numbered lines or one task per line."
        )

    output_lines = ["# Tasklist", ""]
    for status, task_text in items:
        output_lines.append(f"- [{status}] {task_text}")
    output_lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(output_lines), encoding="utf-8")

    completed_count = sum(1 for status, _ in items if status == "x")
    pending_count = len(items) - completed_count
    return {
        "source_path": str(source_path),
        "output_path": str(output_path),
        "task_count": len(items),
        "pending_count": pending_count,
        "completed_count": completed_count,
    }


class _NoopLock:
    """Minimal lock protocol implementation for best-effort worker state writes."""

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        return False


class Orchestrator:
    # Mapping of method names to manager attribute names for __getattr__ forwarding.
    # Methods listed here are pure delegations with identical signatures.
    _MANAGER_DELEGATIONS: dict[str, str] = {
        # TasklistManager methods
        # Note: has_remaining_tasks is NOT delegated here; it is overridden below
        # to support MCP-backed tasklist providers that have no local file.
        "extract_current_task_acceptance_criteria": "_tasklist_manager",
        "count_completed_tasks": "_tasklist_manager",
        "_extract_unchecked_tasks": "_tasklist_manager",
        "_get_referenced_code_size": "_tasklist_manager",
        "_detect_dependencies": "_tasklist_manager",
        "_parse_task_metadata": "_tasklist_manager",
        "_print_tasklist_analysis": "_tasklist_manager",
        # ContextManager methods
        "_get_context_dir": "_context_manager",
        "_get_group_context_path": "_context_manager",
        # EvalManager methods
        "_parse_coverage_json": "_eval_manager",
        "_run_custom_eval_scripts": "_eval_manager",
        "_get_latest_eval": "_eval_manager",
        "_get_eval_before_task": "_eval_manager",
        "print_eval_summary": "_eval_manager",
        "print_metrics_report": "_eval_manager",
        "_parse_pytest_output": "_eval_manager",
        "_extract_failed_tests": "_eval_manager",
        "_generate_task_hash": "_eval_manager",
        "_extract_file_refs": "_eval_manager",
        "_extract_complexity_keywords": "_eval_manager",
        "get_task_summary": "_eval_manager",
        "_print_eval_summary": "_eval_manager",
        "run_category_evals": "_eval_manager",
        "_compute_eval_delta": "_eval_manager",
        # OuterLoopManager methods
        "collect_hard_signals": "_outer_loop_manager",
        "_select_opportunity": "_outer_loop_manager",
        "_format_signals_for_prompt": "_outer_loop_manager",
        "_extract_new_tasks": "_outer_loop_manager",
        # InnerLoopManager methods
        "check_stop": "_inner_loop_manager",
        "is_approved": "_inner_loop_manager",
    }

    def __getattr__(self, name: str):
        """Forward method calls to the appropriate manager for pure delegations.

        This reduces boilerplate for methods that are simple pass-throughs to
        manager classes. Only methods listed in _MANAGER_DELEGATIONS are forwarded.
        """
        if name in self._MANAGER_DELEGATIONS:
            manager_attr = self._MANAGER_DELEGATIONS[name]
            manager = object.__getattribute__(self, manager_attr)
            return getattr(manager, name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def __init__(
        self,
        max_cycles: int = 3,
        required_approvals: int = 1,
        allow_tasklist_fix: bool = False,
        loc_threshold: int = DEFAULT_LOC_THRESHOLD,
        repo_dir: Path | None = None,
        task: str | None = None,
        tasklist: str = ".millstone/tasklist.md",
        roadmap: str | None = None,
        max_tasks: int = 5,
        dry_run: bool = False,
        research: bool = False,
        prompts_dir: str | Path | None = None,
        compact_threshold: int = 20,
        continue_run: bool = False,
        session_mode: str = "new",
        eval_on_commit: bool = False,
        auto_rollback: bool = False,
        on_eval_regression: str | None = None,
        retry_on_empty_response: bool | None = None,
        eval_scripts: list[str] | None = None,
        eval_on_task: str = "none",
        skip_eval: bool = False,
        review_designs: bool = True,
        approve_opportunities: bool = True,
        approve_designs: bool = True,
        approve_plans: bool = True,
        no_approve: bool = False,
        approve_high_risk: bool = False,
        approve_effects: bool = False,
        category_weights: dict[str, float] | None = None,
        category_thresholds: dict[str, int] | None = None,
        task_constraints: dict | None = None,
        risk_settings: dict | None = None,
        quiet: bool = False,
        min_response_length: int = 50,
        log_verbosity: str = "normal",
        log_diff_mode: str = "summary",
        verbose_header: bool = False,
        profile: str = "dev_implementation",
        # CLI provider configuration
        cli: str = "claude",
        cli_builder: str | None = None,
        cli_reviewer: str | None = None,
        cli_sanity: str | None = None,
        cli_analyzer: str | None = None,
        cli_release_eng: str | None = None,
        cli_sre: str | None = None,
        codex_yolo: bool = False,
        # Worktree/parallel execution (control plane)
        parallel_enabled: bool = False,
        parallel_concurrency: int = 1,
        parallel_merge_strategy: str = "merge",
        parallel_integration_branch: str = "millstone/integration",
        parallel_worktree_root: str = ".millstone/worktrees",
        parallel_cleanup: str = "on_success",
        parallel_lock_git: str = ".millstone/locks/git.lock",
        parallel_lock_state: str = ".millstone/locks/state.lock",
        parallel_lock_tasklist: str = ".millstone/locks/tasklist.lock",
        parallel_heartbeat_interval: int = 30,
        parallel_heartbeat_ttl: int = 300,
        # Worktree CLI options / overrides
        base_branch: str | None = None,
        base_ref: str | None = None,
        integration_branch: str | None = None,
        merge_strategy: str | None = None,
        worktree_root: str | None = None,
        shared_state_dir: str | None = None,
        merge_max_retries: int = 2,
        worktree_cleanup: str | None = None,
        no_tasklist_edits: bool = False,
        high_risk_concurrency: int = 1,
        max_cycles_locked: bool = False,
        *,
        model_builder: str | None = None,
        model_reviewer: str | None = None,
        model_analyzer: str | None = None,
        role_efforts: dict[str, str] | None = None,
        worker_verification: dict[str, Any] | None = None,
    ):
        self.max_cycles = max_cycles
        self.required_approvals = max(1, required_approvals)
        self.allow_tasklist_fix = allow_tasklist_fix
        self.base_max_cycles = max_cycles  # Store original for risk-based adjustments
        # Preserve explicit/non-default cycle budgets instead of silently replacing
        # them with risk-profile defaults during task execution.
        self._max_cycles_locked = max_cycles_locked or max_cycles != DEFAULT_CONFIG["max_cycles"]
        self.loc_threshold = loc_threshold
        self.cycle = 0
        # Session IDs for builder and reviewer agents (tracked separately for session continuity)
        self.builder_session_id: str | None = None
        self.reviewer_session_id: str | None = None
        self._last_agent_session_id: str | None = None
        # Legacy alias for backwards compatibility (points to builder_session_id)
        self.task = task
        self.tasklist = tasklist
        self.roadmap = roadmap
        self.max_tasks = max_tasks
        self.dry_run = dry_run
        self.research = research  # Research mode: skip no-changes check and commit
        self.completed_task_count: int = 0  # Count of - [x] entries in tasklist
        self.compact_threshold = compact_threshold
        self.continue_run = continue_run  # Whether to resume from saved state
        # Session persistence mode:
        # - "new" / "new_each_task": Fresh session for each task (default)
        # - "continue" / "continue_across_runs": Resume session from state file
        # - "continue_within_run": Preserve session for all tasks in single invocation
        # - Or a specific session ID string to resume
        valid_modes = (
            "new",
            "new_each_task",
            "continue",
            "continue_across_runs",
            "continue_within_run",
        )
        if session_mode not in valid_modes and not session_mode:
            raise ValueError(
                f"Invalid session_mode '{session_mode}'. Must be one of {valid_modes} or a session ID."
            )
        # Normalize legacy values to new config values
        if session_mode == "new":
            session_mode = "new_each_task"
        elif session_mode == "continue":
            session_mode = "continue_across_runs"
        self.session_mode = session_mode
        self.eval_on_commit = eval_on_commit  # Whether to run evals automatically after each commit
        if on_eval_regression is None:
            resolved_eval_regression = "rollback" if auto_rollback else "prompt"
        else:
            resolved_eval_regression = on_eval_regression
        if resolved_eval_regression not in {"prompt", "rollback", "ignore"}:
            raise ValueError(
                "Invalid on_eval_regression "
                f"{resolved_eval_regression!r}. Must be 'prompt', 'rollback', or 'ignore'."
            )
        self.on_eval_regression = resolved_eval_regression
        self.auto_rollback = self.on_eval_regression == "rollback"
        self.eval_scripts = eval_scripts or []  # Custom eval scripts to run
        # eval_on_task: "none", "smoke", "full", or path to custom suite
        self.eval_on_task = eval_on_task
        self.skip_eval = skip_eval  # Override to skip eval gate for specific runs
        self.baseline_eval: dict | None = (
            None  # Baseline eval for eval_on_commit/eval_on_task comparison
        )
        self.last_rollback_context: dict | None = None  # Context from last rollback for next cycle
        self.review_designs = review_designs  # Whether to review designs before implementation
        # Category scoring configuration
        default_category_weights = cast(dict[str, float], DEFAULT_CONFIG["category_weights"])
        default_category_thresholds = cast(dict[str, int], DEFAULT_CONFIG["category_thresholds"])
        default_task_constraints = cast(dict[str, Any], DEFAULT_CONFIG["task_constraints"])
        default_risk_settings = cast(dict[str, dict[str, Any]], DEFAULT_CONFIG["risk_settings"])
        self.category_weights = category_weights or default_category_weights.copy()
        self.category_thresholds = category_thresholds or default_category_thresholds.copy()
        # Task atomizer constraints for run_plan()
        self.task_constraints = (
            copy.deepcopy(task_constraints)
            if task_constraints is not None
            else copy.deepcopy(default_task_constraints)
        )
        # Risk level settings for verification requirements
        self.risk_settings = (
            copy.deepcopy(risk_settings)
            if risk_settings is not None
            else copy.deepcopy(default_risk_settings)
        )
        # Current task's risk level (set when task is parsed)
        self.current_task_risk: str | None = None
        # Current task's group name (from ## Group: <name> sections)
        self.current_task_group: str | None = None
        # Approval gates for cycle mode (pause for human review at each phase)
        self.approve_opportunities = approve_opportunities  # Pause after analyze
        self.approve_designs = approve_designs  # Pause after design
        self.approve_plans = approve_plans  # Pause after plan
        # Selected task line and title (persisted across cycles)
        self._selected_task_line: str | None = None
        self._selected_task_title: str | None = None
        self._selected_task_context_file: str | None = None
        self.no_approve = no_approve
        self.approve_high_risk = approve_high_risk
        self.approve_effects = approve_effects
        # Progress tracking
        self.current_task_num: int = 0  # Current task number (1-indexed)
        self.total_tasks: int = max_tasks  # Total tasks to process
        self.current_task_title: str = ""  # Title of current task for progress output
        # LoC baseline for per-task tracking (reset after each commit)
        self.loc_baseline_ref: str | None = None  # Commit hash to diff against
        # Diagnostics for commit failures
        self.last_commit_failure: dict | None = None
        # Skip mechanical checks for first task when continuing
        self._skip_mechanical_checks: bool = False
        self._tasklist_baseline: str | None = None
        # Per-task cost tracking
        self._task_start_time: datetime | None = None
        self._task_tokens_in: int = 0
        self._task_tokens_out: int = 0
        # Per-task review metrics tracking
        self._task_review_cycles: int = 0  # Count of REQUEST_CHANGES before APPROVED
        self._task_review_duration_ms: int = 0  # Total time spent in review calls
        self._task_findings_count: int = 0  # Total findings across all reviews
        self._task_findings_by_severity: dict[str, int] = {
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
            "nit": 0,
        }  # Aggregated severity counts
        self._current_task_text: str = ""  # Current task text for review metrics
        self._selected_task_item: TasklistItem | None = None
        self._resumed_task_state: dict[str, Any] | None = None
        self._approved_task_ids: tuple[str, ...] | None = None
        self._tasklist_fix_scope_active: bool = False
        self._task_impossible_decision: ReviewDecision | None = None
        self._task_previous_diff: str | None = (
            None  # Diff before REQUEST_CHANGES for false positive detection
        )
        # Quiet mode suppresses startup banner (for utility commands like --eval)
        self.quiet = quiet
        # Minimum response length to trigger retry logic
        self.min_response_length = min_response_length
        # Log verbosity: "minimal" (events only), "normal" (events + summaries), "verbose" (full output)
        if log_verbosity not in ("minimal", "normal", "verbose"):
            raise ValueError(
                f"Invalid log_verbosity '{log_verbosity}'. Must be 'minimal', 'normal', or 'verbose'."
            )
        self.log_verbosity = log_verbosity
        # Diff logging mode: "full" (complete diffs), "summary" (stats + truncated), "none" (suppress diffs)
        if log_diff_mode not in ("full", "summary", "none"):
            raise ValueError(
                f"Invalid log_diff_mode '{log_diff_mode}'. Must be 'full', 'summary', or 'none'."
            )
        self.log_diff_mode = log_diff_mode
        self.verbose_header = verbose_header
        self.profile = ProfileRegistry().get(profile)
        self._capability_gate = CapabilityPolicyGate(self.profile.capability_tier)
        self._loop_adapter: LoopRegistryAdapter | None
        if self.profile.loop_id is not None:
            self._loop_adapter = LoopRegistryAdapter()
            loop_tier = self._loop_adapter.get_capability_tier(self.profile.loop_id)
            if loop_tier is not None:
                self._capability_gate.assert_permitted(CapabilityTier(loop_tier))
        else:
            self._loop_adapter = None
        self._effect_gate = EffectPolicyGate(
            capability_gate=self._capability_gate,
            permitted_effect_classes=self.profile.permitted_effect_classes,
            provider=NoOpEffectProvider(),
            approval_hook=self._effect_approval_hook,
        )
        self._current_task_id: str | None = None

        # CLI provider configuration
        # Can be set globally or per-role (builder, reviewer, sanity, analyzer, etc.)
        self._cli_default = cli
        self._cli_builder = cli_builder or cli
        self._cli_reviewer = cli_reviewer or cli
        self._model_builder = model_builder
        self._model_reviewer = model_reviewer
        self._cli_sanity = cli_sanity or cli
        self._cli_analyzer = cli_analyzer or cli
        self._cli_release_eng = cli_release_eng or cli
        self._cli_sre = cli_sre or cli
        self._codex_yolo = codex_yolo
        # Cache for instantiated providers (lazy-loaded)
        self._providers: dict[str, CLIProvider] = {}

        # Paths - prompts dir can be custom (from config) or default (built-in)
        self.script_dir = Path(__file__).parent
        self._custom_prompts_dir: Path | None = None
        if prompts_dir:
            # Custom prompts directory (relative to repo, or absolute)
            self._custom_prompts_dir = Path(prompts_dir)
            if not self._custom_prompts_dir.is_absolute():
                # Resolve relative to repo directory
                repo_path = Path(repo_dir) if repo_dir else Path.cwd()
                self._custom_prompts_dir = repo_path / self._custom_prompts_dir

        # Work directory is in the target repo
        self.repo_dir = Path(repo_dir) if repo_dir else Path.cwd()
        self.work_dir = self.repo_dir / WORK_DIR_NAME
        self._evidence_store = EvidenceStore(self.work_dir)

        # Parallel/worktree mode settings (used by ParallelOrchestrator)
        self.parallel_enabled = parallel_enabled
        self.parallel_concurrency = parallel_concurrency
        self.parallel_merge_strategy = merge_strategy or parallel_merge_strategy
        self.parallel_integration_branch = integration_branch or parallel_integration_branch
        self.parallel_worktree_root = worktree_root or parallel_worktree_root
        self.parallel_cleanup = worktree_cleanup or parallel_cleanup
        self.parallel_lock_git = parallel_lock_git
        self.parallel_lock_state = parallel_lock_state
        self.parallel_lock_tasklist = parallel_lock_tasklist
        self.parallel_heartbeat_interval = parallel_heartbeat_interval
        self.parallel_heartbeat_ttl = parallel_heartbeat_ttl
        self.base_branch = base_branch
        self.base_ref = base_ref
        self.shared_state_dir = shared_state_dir
        self.merge_max_retries = merge_max_retries
        self.no_tasklist_edits = no_tasklist_edits
        self.high_risk_concurrency = high_risk_concurrency

        # Worker-mode guard: if a shared state dir is configured, this process is
        # a worktree worker and must never enter the control plane.
        if self.shared_state_dir:
            self.parallel_enabled = False

        # Initialize tasklist manager (delegates task parsing and management)
        self._tasklist_manager = TasklistManager(
            repo_dir=self.repo_dir,
            tasklist=self.tasklist,
            compact_threshold=self.compact_threshold,
        )

        # Initialize context manager (delegates cross-task context sharing)
        self._context_manager = ContextManager(work_dir=self.work_dir)

        # Load main configuration
        self.config = load_config(self.repo_dir)
        try:
            self.verification = Verification.from_config(
                self.config if worker_verification is None else worker_verification
            )
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from exc
        self._model_analyzer = model_analyzer or self.config.get("model_analyzer")
        self._role_efforts = {
            role: (role_efforts or {}).get(role, self.config.get(f"effort_{role}"))
            for role in _EFFORT_ROLES
        }

        # Retry on empty response: use argument if provided, else config, else default True
        if retry_on_empty_response is not None:
            self.retry_on_empty_response = retry_on_empty_response
        else:
            self.retry_on_empty_response = self.config.get("retry_on_empty_response", True)

        # Load project configuration (for tests, lint, typing commands)
        self.project_config = load_project_config(self.repo_dir)

        # Load policy configuration (for safety checks and limits)
        self.policy = load_policy(self.repo_dir)

        # Initialize eval manager (delegates evaluation and metrics)
        self._eval_manager = EvalManager(
            work_dir=self.work_dir,
            repo_dir=self.repo_dir,
            project_config=self.project_config,
            policy=self.policy,
            category_weights=self.category_weights,
            category_thresholds=self.category_thresholds,
            eval_scripts=self.eval_scripts,
        )

        # Initialize outer loop manager (delegates analyze/design/plan/cycle)
        self._outer_loop_manager = OuterLoopManager(
            work_dir=self.work_dir,
            repo_dir=self.repo_dir,
            tasklist=self.tasklist,
            roadmap=self.roadmap,
            task_constraints=self.task_constraints,
            approve_opportunities=self.approve_opportunities,
            approve_designs=self.approve_designs,
            approve_plans=self.approve_plans,
            review_designs=self.review_designs,
            max_cycles=self.max_cycles,
            parse_task_metadata_callback=self._tasklist_manager._parse_task_metadata,
            provider_config=self.config,
            effect_gate=self._effect_gate,
            commit_opportunities=self.config.get("commit_opportunities", False),
            commit_designs=self.config.get("commit_designs", False),
        )

        loop_sensitive_patterns: list[str] = []
        if self._loop_adapter is not None and self.profile.loop_id is not None:
            for check in self._loop_adapter.get_checks(self.profile.loop_id):
                if check.id == "loc_threshold" and self.loc_threshold == DEFAULT_LOC_THRESHOLD:
                    threshold = check.get_threshold_value()
                    if isinstance(threshold, int):
                        self.loc_threshold = threshold
                elif check.id == "sensitive_files" and check.patterns is not None:
                    loop_sensitive_patterns = list(check.patterns)

        # Initialize inner loop manager (delegates build-review-commit core)
        self._inner_loop_manager = InnerLoopManager(
            work_dir=self.work_dir,
            repo_dir=self.repo_dir,
            loc_threshold=self.loc_threshold,
            policy=self.policy,
            project_config=self.project_config,
            loop_sensitive_patterns=loop_sensitive_patterns,
        )

        # Setup work directory and logging
        self._setup_work_dir()
        self._setup_logging()

        # Print startup banner (unless quiet mode for utility commands)
        if not self.quiet:
            if self.verbose_header:
                self._print_verbose_header()
            else:
                self._print_compact_header()

    def _get_version(self) -> str:
        """Return the installed package version, or 'dev' if unavailable."""
        try:
            import importlib.metadata

            return importlib.metadata.version("millstone")
        except Exception:
            return "dev"

    # Synthetic task values used by main() for non-task entrypoints.
    _SYNTHETIC_TASKS = frozenset({"review-design", "analyze", "design"})

    def _get_task_source(self) -> str:
        """Return a short description of the task source for the compact header."""
        if self.task and self.task not in self._SYNTHETIC_TASKS:
            return "1 direct task"
        from millstone.artifact_providers.mcp import MCPTasklistProvider

        tl_provider = self._outer_loop_manager.tasklist_provider
        if isinstance(tl_provider, MCPTasklistProvider):
            label_str = ", ".join(tl_provider._labels) if tl_provider._labels else "none"
            return f"{tl_provider._mcp_server} (labels: {label_str})"
        if isinstance(tl_provider, TkTasklistProvider):
            return f"tk {tl_provider.path} (max {self.max_tasks})"
        if not isinstance(tl_provider, FileTasklistProvider):
            return f"{self.config.get('tasklist_provider')} (max {self.max_tasks})"
        return f"{self.tasklist} (max {self.max_tasks})"

    def _get_cli_info(self) -> str:
        """Return a short CLI description for the compact header."""
        if (
            self._cli_builder
            == self._cli_reviewer
            == self._cli_sanity
            == self._cli_analyzer
            == self._cli_release_eng
            == self._cli_sre
        ):
            return self._cli_default
        return f"{self._cli_default} + overrides"

    def _print_compact_header(self) -> None:
        """Print a 2-line compact startup header."""
        version = self._get_version()
        task_source = self._get_task_source()
        cli_info = self._get_cli_info()
        print(f"millstone {version} | {task_source} | {cli_info}")
        print(f"Log: {self.log_file}")

    def _print_verbose_header(self) -> None:
        """Print the full multi-line startup header."""
        print("=== Orchestrator Started ===")
        print(f"Repo: {self.repo_dir}")
        print(f"Work dir: {self.work_dir}")
        print(f"Log file: {self.log_file}")
        print(f"Max cycles per task: {self.max_cycles}")
        if self.required_approvals > 1:
            print(f"Required approvals: {self.required_approvals}")
        print(f"LoC threshold: {self.loc_threshold}")
        print(f"Profile: {self.profile.id} (tier: {self.profile.capability_tier.value})")
        if self.profile.permitted_effect_classes:
            print(
                "Permitted effects: "
                + ", ".join(
                    sorted(
                        effect_class.value for effect_class in self.profile.permitted_effect_classes
                    )
                )
            )
        if self.task:
            print(f"Task: {self.task}")
        else:
            if self.roadmap:
                print(f"Roadmap: {self.roadmap}")
            from millstone.artifact_providers.mcp import MCPTasklistProvider

            tl_provider = self._outer_loop_manager.tasklist_provider
            if isinstance(tl_provider, MCPTasklistProvider):
                label_str = ", ".join(tl_provider._labels) if tl_provider._labels else "none"
                print(f"Tasklist: {tl_provider._mcp_server} (labels: {label_str})")
            elif isinstance(tl_provider, FileTasklistProvider):
                print(f"Tasklist: {self.tasklist}")
            else:
                print(f"Tasklist: {self._get_task_source()}")
            print(f"Max tasks: {self.max_tasks}")
            if self.compact_threshold > 0:
                print(f"Compact threshold: {self.compact_threshold}")
            else:
                print("Compact threshold: disabled")
        if self.dry_run:
            print("Mode: DRY RUN (no agent invocations)")
        if self.session_mode != "new_each_task":
            print(f"Session mode: {self.session_mode}")
        # Show CLI configuration
        if (
            self._cli_builder
            == self._cli_reviewer
            == self._cli_sanity
            == self._cli_analyzer
            == self._cli_release_eng
            == self._cli_sre
        ):
            print(f"CLI: {self._cli_default}")
        else:
            print(f"CLI (default): {self._cli_default}")
            if self._cli_builder != self._cli_default:
                print(f"CLI (builder): {self._cli_builder}")
            if self._cli_reviewer != self._cli_default:
                print(f"CLI (reviewer): {self._cli_reviewer}")
            if self._cli_sanity != self._cli_default:
                print(f"CLI (sanity): {self._cli_sanity}")
            if self._cli_analyzer != self._cli_default:
                print(f"CLI (analyzer): {self._cli_analyzer}")
            if self._cli_release_eng != self._cli_default:
                print(f"CLI (release_eng): {self._cli_release_eng}")
            if self._cli_sre != self._cli_default:
                print(f"CLI (sre): {self._cli_sre}")
        if self._model_builder is not None:
            print(f"Model (builder): {self._model_builder}")
        if self._model_analyzer is not None:
            print(f"Model (analyzer): {self._model_analyzer}")
        for role, effort in self._role_efforts.items():
            if effort is not None:
                print(f"Effort ({role}): {effort}")
        if self._model_reviewer is not None:
            print(f"Model (reviewer): {self._model_reviewer}")
        # Show detected project type
        project_lang = self.project_config.get("project", {}).get("language", "unknown")
        print(f"Project type: {project_lang}")
        print()

    @property
    def session_id(self) -> str | None:
        """Legacy property for backwards compatibility. Returns builder_session_id."""
        return self.builder_session_id

    @session_id.setter
    def session_id(self, value: str | None) -> None:
        """Legacy property setter. Sets builder_session_id."""
        self.builder_session_id = value

    @property
    def loop_definition(self):
        if self._loop_adapter is None or self.profile.loop_id is None:
            return None
        return self._loop_adapter.get_loop(self.profile.loop_id)

    def has_remaining_tasks(self) -> bool:
        """Check whether there are pending tasks to process.

        For remote backends (MCP, beads, jira, etc.) the provider is queried
        directly so that a stale or leftover local tasklist file does not
        shadow the remote backend. Only the local file-backed provider reads
        from the markdown file.
        """
        from millstone.artifact_providers.file import FileTasklistProvider
        from millstone.artifact_providers.mcp import MCPTasklistProvider
        from millstone.artifacts.models import TaskStatus

        provider = self._outer_loop_manager.tasklist_provider

        if self._operator_blocked_ids():
            return self._next_ready_task() is not None
        if isinstance(provider, FileTasklistProvider) and self._approved_task_ids is None:
            return self._tasklist_manager.has_remaining_tasks()

        # Remote / non-file provider (MCP, beads, jira, ...): query the
        # provider directly so the local stub file does not shadow it.
        if isinstance(provider, MCPTasklistProvider) and provider._agent_callback is None:
            provider.set_agent_callback(lambda p, **k: self.run_agent(p, role="author", **k))
        invalidate_cache = getattr(provider, "invalidate_cache", None)
        if callable(invalidate_cache):
            invalidate_cache()
        if self._approved_task_ids is not None:
            return self._next_ready_task() is not None
        tasks = provider.list_tasks()
        return any(t.status in (TaskStatus.todo, TaskStatus.in_progress) for t in tasks)

    def _operator_blocked_ids(self, *, announce: bool = False) -> set[str]:
        provider = self._outer_loop_manager.tasklist_provider
        if not isinstance(provider, (FileTasklistProvider, TkTasklistProvider)):
            return set()
        pending = OperatorChecks(self.work_dir).pending(provider.path)
        blocked = set()
        for token, gate in pending.items():
            blocked.update(gate["blocks"])
            if announce:
                progress(
                    f"Waiting for operator: {gate['action']} (blocks {', '.join(gate['blocks'])})"
                )
                progress(f"After verification run millstone --confirm-prerequisite {token}")
        return blocked

    def _next_ready_task(self) -> TasklistItem | None:
        provider = self._outer_loop_manager.tasklist_provider
        list_ready = getattr(provider, "list_ready_tasks", None)
        pending = (
            list_ready()
            if callable(list_ready)
            else (
                item
                for item in provider.list_tasks()
                if item.status in (TaskStatus.todo, TaskStatus.in_progress)
            )
        )
        blocked = self._operator_blocked_ids()
        pending = (item for item in pending if item.task_id not in blocked)
        if self._approved_task_ids is None:
            return next(iter(pending), None)
        ready_by_id = {task.task_id: task for task in pending}
        return next(
            (ready_by_id[task_id] for task_id in self._approved_task_ids if task_id in ready_by_id),
            None,
        )

    def _setup_work_dir(self):
        """Create work directory and ensure it's gitignored."""
        self.work_dir.mkdir(exist_ok=True)

        if not (self.repo_dir / ".git").exists():
            return
        # Avoid spawning Git on every launch for the standard anchored rule.
        rule = f"/{WORK_DIR_NAME}/".encode()
        ignore = self.repo_dir / ".gitignore"
        if ignore.is_file() and not ignore.is_symlink():
            rules = ignore.read_bytes().splitlines()
            if rule in rules and not any(line.startswith(b"!") for line in rules):
                return
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--", f"{WORK_DIR_NAME}/"],
            cwd=self.repo_dir,
            capture_output=True,
        )
        if ignored.returncode == 0:
            return
        if ignored.returncode != 1:
            raise RuntimeError("Cannot determine whether Git ignores the Millstone work directory")
        location = subprocess.check_output(
            ["git", "rev-parse", "--git-path", "info/exclude"], cwd=self.repo_dir, text=True
        ).strip()
        exclude = self.repo_dir / location
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a+b") as stream:
            stream.seek(0)
            existing = stream.read()
            if rule not in existing.splitlines():
                if existing and not existing.endswith(b"\n"):
                    stream.write(b"\n")
                stream.write(rule + b"\n")

    def _setup_logging(self):
        """Set up run logging path (lazy - file created on first log)."""
        runs_dir = self.work_dir / "runs"
        runs_dir.mkdir(exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_file = runs_dir / f"{timestamp}.log"
        # Don't create file yet - wait until first log() call

    def log(self, event: str, **data):
        """Log an event with optional data to the run log file.

        Args:
            event: Name of the event (e.g., "prompt_sent", "response_received")
            **data: Key-value pairs to log (e.g., agent="builder", prompt="...")

        For 'minimal' and 'normal' verbosity levels, Codex "thinking" blocks
        (text between 'thinking' and 'codex' markers) are filtered from output.

        For 'normal' verbosity level, the 'output' key (agent responses) is
        additionally summarized to first 500 + last 200 chars. Full output is
        stored separately in .millstone/runs/<timestamp>_full/ if truncated.
        """
        timestamp = datetime.now().isoformat()

        # For 'minimal' and 'normal' verbosity, filter reasoning traces from output
        if self.log_verbosity in ("minimal", "normal") and "output" in data:
            output = data["output"]
            if isinstance(output, str):
                filtered = filter_reasoning_traces(output)
                if filtered != output:
                    data = dict(data)  # Don't mutate original
                    data["output"] = filtered

        # For 'normal' verbosity, summarize 'output' field and store full separately
        if self.log_verbosity == "normal" and "output" in data:
            output = data["output"]
            if isinstance(output, str) and len(output) > 700:
                # Store full output in separate file
                full_dir = self.log_file.parent / f"{self.log_file.stem}_full"
                full_dir.mkdir(exist_ok=True)
                # Use timestamp and event to create unique filename
                ts_short = datetime.now().strftime("%H%M%S_%f")
                full_path = full_dir / f"{ts_short}_{event}.txt"
                full_path.write_text(output, encoding="utf-8")

                # Summarize for main log
                data = dict(data)  # Don't mutate original
                data["output"] = summarize_output(output)
                data["full_output_path"] = str(full_path)

        # Handle diff field based on log_diff_mode setting
        if "diff" in data:
            diff_content = data["diff"]
            if isinstance(diff_content, str):
                if self.log_diff_mode == "none":
                    # Suppress diffs entirely
                    data = dict(data) if data is not data else data  # Don't mutate original
                    del data["diff"]
                    data["diff_suppressed"] = True
                elif self.log_diff_mode == "summary":
                    # Store full diff in separate file
                    diff_file = self.log_file.with_suffix(".patch")
                    # Append to patch file if it exists (multiple diffs in one run)
                    with diff_file.open("a", encoding="utf-8") as df:
                        df.write(f"# Diff from event: {event}\n")
                        df.write(f"# Time: {timestamp}\n\n")
                        df.write(diff_content)
                        df.write("\n\n")
                    # Summarize: show stats + truncated preview
                    data = dict(data)  # Don't mutate original
                    data["diff"] = summarize_diff(diff_content)
                    data["full_diff_path"] = str(diff_file)

        # File created on first write (append mode creates if not exists)
        with self.log_file.open("a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 60}\n")
            f.write(f"[{timestamp}] {event}\n")
            f.write(f"{'=' * 60}\n")
            for key, value in data.items():
                f.write(f"\n--- {key} ---\n")
                f.write(f"{value}\n")

    def _setup_cycle_logging(self) -> None:
        """Set up cycle-specific logging for autonomous operation."""
        self._outer_loop_manager._setup_cycle_logging()

    def _cycle_log(self, phase: str, message: str) -> None:
        """Log a cycle-level decision with timestamp."""
        self._outer_loop_manager._cycle_log(phase, message)

    def _cycle_log_complete(self, status: str) -> None:
        """Write the cycle completion footer."""
        self._outer_loop_manager._cycle_log_complete(status)

    def _init_loc_baseline(self) -> None:
        """Initialize the LoC baseline to current HEAD.

        Called at the start of a run to set the baseline for per-task LoC tracking.
        The baseline is updated after each successful commit.
        """
        self.loc_baseline_ref = self.git("rev-parse", "HEAD").strip()

    def _update_loc_baseline(self) -> None:
        """Update the LoC baseline to current HEAD after a successful commit.

        This ensures subsequent tasks are measured against the new baseline,
        not cumulative uncommitted changes.
        """
        self.loc_baseline_ref = self.git("rev-parse", "HEAD").strip()

    def _get_state_file_path(self) -> Path:
        """Return the path to the state file."""
        return self.work_dir / STATE_FILE_NAME

    def _build_state_snapshot(self, halt_reason: str = "") -> dict[str, Any]:
        """Build the standard state payload for resumable halts."""
        state: dict[str, Any] = {
            "current_task_num": self.current_task_num,
            "builder_session_id": self.builder_session_id,
            "reviewer_session_id": self.reviewer_session_id,
            # Legacy key for backwards compatibility with older state files
            "session_id": self.builder_session_id,
            "loc_baseline_ref": self.loc_baseline_ref,
            "cycle": self.cycle,
            "halt_reason": halt_reason,
            "timestamp": datetime.now().isoformat(),
        }
        state.update(self._selected_task_state_snapshot())
        if self._approved_task_ids is not None:
            state["approved_task_ids"] = list(self._approved_task_ids)
        return state

    def _serialize_task_item(self, task: TasklistItem | None) -> dict[str, Any] | None:
        if task is None:
            return None
        return {
            "task_id": task.task_id,
            "title": task.title,
            "status": task.status.value,
            "design_ref": task.design_ref,
            "opportunity_ref": task.opportunity_ref,
            "risk": task.risk,
            "tests": task.tests,
            "criteria": task.criteria,
            "acceptance_criteria": list(task.acceptance_criteria or []),
            "context": task.context,
            "raw": task.raw,
        }

    def _deserialize_task_item(self, payload: dict[str, Any] | None) -> TasklistItem | None:
        if not payload:
            return None
        status_value = payload.get("status", TaskStatus.todo.value)
        with contextlib.suppress(ValueError):
            status = TaskStatus(status_value)
            return TasklistItem(
                task_id=payload.get("task_id", ""),
                title=payload.get("title", "") or "task",
                status=status,
                design_ref=payload.get("design_ref"),
                opportunity_ref=payload.get("opportunity_ref"),
                risk=payload.get("risk"),
                tests=payload.get("tests"),
                criteria=payload.get("criteria"),
                acceptance_criteria=list(payload.get("acceptance_criteria") or []),
                context=payload.get("context"),
                raw=payload.get("raw"),
            )
        return None

    def _selected_task_state_snapshot(self) -> dict[str, Any]:
        """Capture selected-task identity so inner-loop resumes keep the same scope."""
        snapshot = {
            "selected_task_line": self._selected_task_line,
            "selected_task_title": self._selected_task_title or self.current_task_title or None,
            "selected_task_context_file": self._selected_task_context_file,
            "current_task_id": self._current_task_id,
            "current_task_text": self._current_task_text,
            "current_task_group": self.current_task_group,
            "current_task_risk": self.current_task_risk,
            "selected_task_item": self._serialize_task_item(self._get_selected_task_item()),
        }
        return {k: v for k, v in snapshot.items() if v is not None}

    def _restore_selected_task_state(self, state: dict[str, Any]) -> None:
        """Restore saved selected-task identity for a resumed inner-loop run."""
        keys = {
            "selected_task_line",
            "selected_task_title",
            "selected_task_context_file",
            "current_task_id",
            "current_task_text",
            "current_task_group",
            "current_task_risk",
            "selected_task_item",
            "review_feedback",
            "review_direct_task",
            "task_impossible_review",
        }
        snapshot = {k: state.get(k) for k in keys if state.get(k) is not None}
        self._resumed_task_state = snapshot or None

    def save_state(self, halt_reason: str = "", **extra: object) -> None:
        """Save current orchestration state to state.json.

        Called when the orchestrator halts mid-task (e.g., LoC threshold,
        sensitive file detection) to enable resumption with --continue.

        Args:
            halt_reason: Why the orchestrator halted (for user context)
        """
        state = self._build_state_snapshot(halt_reason)
        state.update(extra)
        state_file = self._get_state_file_path()
        replace_project_bytes(state_file, json.dumps(state, indent=2).encode())
        self.log("state_saved", **{k: str(v) for k, v in state.items()})

    def save_decision_gate(self, gate: DecisionGate, *, merge_existing: bool = True) -> None:
        """Persist a pending supervisor decision alongside resumable run state."""
        state: dict[str, Any] = {}
        state_file = self._get_state_file_path()
        if merge_existing and state_file.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                state = json.loads(state_file.read_text())

        state.update(self._build_state_snapshot(gate.halt_reason))
        state["decision_gate"] = gate.to_dict()
        replace_project_bytes(state_file, json.dumps(state, indent=2).encode())
        self.log(
            "decision_gate_saved",
            gate_type=gate.gate_type,
            title=gate.title,
            halt_reason=gate.halt_reason,
        )

    def load_state(self) -> dict | None:
        """Load saved orchestration state from state.json.

        Returns:
            State dict if file exists and is valid, None otherwise.
            The returned dict always contains an ``outer_loop`` key (value is
            ``None`` when not present in the file, for backwards compatibility).
        """
        state_file = self._get_state_file_path()
        if not state_file.exists():
            return None
        try:
            state = json.loads(state_file.read_text())
            state.setdefault("outer_loop", None)
            state.setdefault("decision_gate", None)
            self.log("state_loaded", **{k: str(v) for k, v in state.items()})
            return state
        except (json.JSONDecodeError, KeyError) as e:
            self.log("state_load_failed", error=str(e))
            return None

    def clear_state(self) -> None:
        """Remove saved state file after successful completion or manual clear."""
        state_file = self._get_state_file_path()
        if state_file.exists():
            state_file.unlink()
            self.log("state_cleared")

    def clear_decision_gate(self) -> None:
        """Remove only the pending decision gate while keeping other state."""
        state = self.load_state()
        if not state or not state.get("decision_gate"):
            return
        state.pop("decision_gate", None)
        state_file = self._get_state_file_path()
        replace_project_bytes(state_file, json.dumps(state, indent=2).encode())
        self.log("decision_gate_cleared")

    def has_pending_decision_gate(self) -> bool:
        """Return True when state.json contains an unresolved decision gate."""
        state = self.load_state()
        return bool(state and state.get("decision_gate"))

    def save_outer_loop_checkpoint(self, stage: str, **kwargs: object) -> None:
        """Persist an outer-loop stage checkpoint to state.json.

        Reads any existing state (to preserve inner-loop fields), merges in an
        ``outer_loop`` section, and writes the result back.

        Args:
            stage: The completed outer-loop stage name
                   (``"analyze_complete"``, ``"design_complete"``, or
                   ``"plan_complete"``).
            **kwargs: Extra fields to store alongside the stage (e.g.
                      ``opportunity``, ``design_path``, ``tasks_created``).
        """
        state_file = self._get_state_file_path()
        state: dict = {}
        if state_file.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                state = json.loads(state_file.read_text())

        state["outer_loop"] = {
            "stage": stage,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **kwargs,
        }
        replace_project_bytes(state_file, json.dumps(state, indent=2).encode())
        self.log(
            "outer_loop_checkpoint_saved", stage=stage, **{k: str(v) for k, v in kwargs.items()}
        )

    def has_saved_state(self) -> bool:
        """Check if there is a saved state file."""
        return self._get_state_file_path().exists()

    def clear_sessions(self) -> bool:
        """Clear stored session IDs from state file.

        Removes builder_session_id and reviewer_session_id from the state file,
        effectively resetting session continuity. The rest of the state (like
        current_task_num) is preserved if present.

        Returns:
            True if sessions were cleared, False if no state file exists.
        """
        state_file = self._get_state_file_path()
        if not state_file.exists():
            return False

        try:
            state = json.loads(state_file.read_text())
            # Check if there are any sessions to clear
            had_sessions = bool(
                state.get("builder_session_id")
                or state.get("reviewer_session_id")
                or state.get("session_id")
            )

            # Clear session IDs
            state["builder_session_id"] = None
            state["reviewer_session_id"] = None
            state["session_id"] = None  # Legacy key

            # Write back updated state
            replace_project_bytes(state_file, json.dumps(state, indent=2).encode())
            self.log("sessions_cleared", had_sessions=str(had_sessions))

            # Also clear in-memory session IDs
            self.builder_session_id = None
            self.reviewer_session_id = None

            return had_sessions
        except (json.JSONDecodeError, KeyError) as e:
            self.log("sessions_clear_failed", error=str(e))
            return False

    def _print_decision_gate(self, gate: DecisionGate) -> None:
        """Print a deterministic decision-gate message for humans and automation."""
        progress("")
        progress("=" * 60)
        progress(f"DECISION GATE: {gate.title}")
        progress("=" * 60)
        progress("")
        progress(gate.message)
        for key, value in gate.details.items():
            progress(f"{key}: {value}")
        if gate.resume_commands:
            progress("")
            progress("Resume with one of:")
            for command in gate.resume_commands:
                progress(f"  {command}")
        progress("")

    def _halt_for_decision_gate(self, gate: DecisionGate, *, merge_existing: bool = True) -> None:
        """Persist and print a decision gate before returning control."""
        self.save_decision_gate(gate, merge_existing=merge_existing)
        self._print_decision_gate(gate)

    def _build_high_risk_decision_gate(self, task_text: str) -> DecisionGate:
        """Describe the saved approval decision for a high-risk task."""
        return DecisionGate(
            gate_type="high_risk",
            title="High-risk task approval required",
            message=(
                "This task is marked high risk and requires an explicit follow-up command "
                "instead of a stdin prompt."
            ),
            resume_commands=[
                "millstone --continue --approve-high-risk",
                "millstone --continue --no-approve",
            ],
            details={
                "task": self.current_task_title or task_text[:200],
                "risk": self.current_task_risk or "unknown",
            },
        )

    def _effect_approval_hook(self, intent: EffectIntent) -> bool:
        """Resolve effect approvals without prompting on stdin."""
        if self.no_approve or self.approve_effects:
            return True
        raise DecisionGateHalt(
            DecisionGate(
                gate_type="effect_approval",
                title="Effect approval required",
                message=(
                    "A C3 provider effect requires explicit approval before millstone may continue."
                ),
                resume_commands=[
                    "millstone --continue --approve-effects",
                    "millstone --continue --no-approve",
                ],
                details={
                    "effect_class": intent.effect_class.value,
                    "description": intent.description,
                    "idempotency_key": intent.idempotency_key or "",
                    "rollback_plan": intent.rollback_plan or "",
                },
            )
        )

    def _resolve_saved_eval_regression_gate(self, gate: DecisionGate) -> int:
        """Resolve a persisted eval-regression decision gate."""
        if self.on_eval_regression not in {"rollback", "ignore"}:
            self._print_decision_gate(gate)
            return DECISION_GATE_EXIT_CODE

        details = gate.details.get("details", {})
        task_text = str(gate.details.get("task_text", ""))
        reason = str(gate.details.get("reason", ""))
        commit_hash = str(gate.details.get("commit_hash", ""))

        if self.on_eval_regression == "rollback":
            if not commit_hash or not reason:
                print("Saved eval-regression gate is missing rollback context.")
                return 1
            progress("Resolving saved eval-regression gate with rollback policy...")
            success = self._eval_manager._perform_rollback(
                commit_hash,
                task_text,
                reason,
                details,
                self.log,
            )
            if success and self._eval_manager.last_rollback_context:
                self.last_rollback_context = self._eval_manager.last_rollback_context
            self.clear_state()
            return 0 if success else 1

        progress("Resolving saved eval-regression gate with ignore policy...")
        self.log(
            "eval_regression_ignored",
            commit=commit_hash[:8] if commit_hash else "",
            reason=reason,
        )
        self.clear_state()
        return 0

    def _handle_pending_decision_gate(self, state: dict[str, Any]) -> int | None:
        """Resolve or re-surface a saved decision gate during --continue."""
        gate = DecisionGate.from_dict(cast(dict[str, Any] | None, state.get("decision_gate")))
        if gate is None:
            return None

        if gate.gate_type == "high_risk":
            if self.no_approve or self.approve_high_risk:
                self.clear_decision_gate()
                return None
            self._print_decision_gate(gate)
            return DECISION_GATE_EXIT_CODE

        if gate.gate_type == "effect_approval":
            if self.no_approve or self.approve_effects:
                self.clear_decision_gate()
                return None
            self._print_decision_gate(gate)
            return DECISION_GATE_EXIT_CODE

        if gate.gate_type == "eval_regression":
            return self._resolve_saved_eval_regression_gate(gate)

        self._print_decision_gate(gate)
        return DECISION_GATE_EXIT_CODE

    def auto_clear_stale_sessions(self, max_age_hours: int = 24) -> bool:
        """Auto-clear session IDs if the state file is older than max_age_hours.

        This prevents accumulation of stale sessions that may no longer be valid
        with the underlying CLI tools.

        Args:
            max_age_hours: Maximum age in hours before sessions are auto-cleared.
                          Defaults to 24 hours.

        Returns:
            True if stale sessions were cleared, False otherwise.
        """
        state_file = self._get_state_file_path()
        if not state_file.exists():
            return False

        try:
            state = json.loads(state_file.read_text())
            timestamp_str = state.get("timestamp")
            if not timestamp_str:
                return False

            # Parse the timestamp
            state_time = datetime.fromisoformat(timestamp_str)
            age = datetime.now() - state_time
            age_hours = age.total_seconds() / 3600

            if age_hours > max_age_hours and (
                state.get("builder_session_id")
                or state.get("reviewer_session_id")
                or state.get("session_id")
            ):
                self.log(
                    "auto_clearing_stale_sessions",
                    age_hours=f"{age_hours:.1f}",
                    max_age_hours=str(max_age_hours),
                )
                return self.clear_sessions()
            return False
        except (json.JSONDecodeError, ValueError, KeyError) as e:
            self.log("stale_session_check_failed", error=str(e))
            return False

    def write_research_output(self, task_description: str, agent_output: str) -> Path:
        """Write research output to .millstone/research/ directory.

        Creates a timestamped markdown file containing the agent's full response
        and any structured data that can be extracted (sections like FINDINGS,
        RECOMMENDATIONS, AFFECTED_FILES, etc.).

        Args:
            task_description: The research task description (used for slug and header).
            agent_output: The full agent response to save.

        Returns:
            Path to the created research output file.
        """
        # Create research directory if it doesn't exist
        research_dir = self.work_dir / "research"
        research_dir.mkdir(parents=True, exist_ok=True)

        # Generate timestamp and slug for filename
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Create slug from task description: lowercase, replace spaces/special chars with hyphens
        slug = re.sub(r"[^a-z0-9]+", "-", task_description.lower())
        slug = slug.strip("-")[:50]  # Limit slug length
        if not slug:
            slug = "research"

        filename = f"{timestamp}_{slug}.md"
        output_file = research_dir / filename

        # Extract structured sections from agent output
        extracted_sections = self._extract_research_sections(agent_output)

        # Build markdown content
        content_parts = [
            f"# Research: {task_description}",
            "",
            f"**Timestamp:** {datetime.now().isoformat()}",
            f"**Task:** {task_description}",
            "",
        ]

        # Add extracted structured data if found
        if extracted_sections:
            content_parts.append("## Extracted Data")
            content_parts.append("")
            for section_name, section_content in extracted_sections.items():
                content_parts.append(f"### {section_name}")
                content_parts.append("")
                content_parts.append(section_content)
                content_parts.append("")

        # Add full agent response
        content_parts.append("## Full Agent Response")
        content_parts.append("")
        content_parts.append(agent_output)

        output_file.write_text("\n".join(content_parts))

        self.log(
            "research_output_saved",
            file=str(output_file),
            task=task_description[:200],
            sections_extracted=str(len(extracted_sections)),
        )

        return output_file

    def _extract_research_sections(self, agent_output: str) -> dict[str, str]:
        """Extract structured sections from agent research output.

        Looks for common section headers that research prompts might produce,
        such as FINDINGS, RECOMMENDATIONS, AFFECTED_FILES, SUMMARY, etc.

        Args:
            agent_output: The full agent response.

        Returns:
            Dict mapping section names to their content.
        """
        sections = {}

        # Common section patterns to look for (case-insensitive)
        section_patterns = [
            "FINDINGS",
            "RECOMMENDATIONS",
            "AFFECTED_FILES",
            "SUMMARY",
            "ANALYSIS",
            "CONCLUSIONS",
            "NEXT_STEPS",
            "RISKS",
            "DEPENDENCIES",
        ]

        for pattern in section_patterns:
            # Look for markdown headers or ALL CAPS section markers
            # Pattern 1: ## SECTION_NAME or # SECTION_NAME
            header_match = re.search(
                rf"^#+\s*{pattern}\s*$(.+?)(?=^#+\s|\Z)",
                agent_output,
                re.MULTILINE | re.IGNORECASE | re.DOTALL,
            )
            if header_match:
                content = header_match.group(1).strip()
                if content:
                    sections[pattern.title().replace("_", " ")] = content
                continue

            # Pattern 2: SECTION_NAME: or **SECTION_NAME:**
            inline_match = re.search(
                rf"(?:\*\*)?{pattern}(?:\*\*)?:\s*(.+?)(?=\n(?:\*\*)?[A-Z_]+(?:\*\*)?:|\Z)",
                agent_output,
                re.IGNORECASE | re.DOTALL,
            )
            if inline_match:
                content = inline_match.group(1).strip()
                if content:
                    sections[pattern.title().replace("_", " ")] = content

        return sections

    def preflight_checks(self) -> None:
        """Run pre-flight checks before starting orchestration.

        Verifies:
        1. claude CLI is installed and in PATH
        2. Current directory is a git repo
        3. Tasklist file exists (if not using --task)

        Raises:
            PreflightError: If any check fails
        """
        # Check 1: All configured CLIs are installed and working
        # Get unique set of CLIs configured for different roles
        configured_clis = {
            self._cli_default,
            self._cli_builder,
            self._cli_reviewer,
            self._cli_sanity,
            self._cli_analyzer,
        }
        for cli_name in configured_clis:
            provider = get_provider(cli_name)
            available, message = provider.check_available()
            if not available:
                raise PreflightError(message)

        # Check 2: Current directory is a git repo
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            cwd=self.repo_dir,
        )
        if result.returncode != 0 or result.stdout.strip() != "true":
            raise PreflightError(
                f"Not a git repository: {self.repo_dir}\nInitialize with: git init"
            )

        # Check 3: Tasklist file exists (only required for the file-backed provider).
        # Remote providers (MCP, beads, jira, ...) source tasks from their backend
        # and don't need a local stub file.
        if not self.task:
            from millstone.artifact_providers.file import FileTasklistProvider

            tl_provider = self._outer_loop_manager.tasklist_provider
            if isinstance(tl_provider, FileTasklistProvider):
                tasklist_path = self.repo_dir / self.tasklist
                if not tasklist_path.exists():
                    raise PreflightError(
                        f"Tasklist file not found: {tasklist_path}\n"
                        "Create it or use --task to specify a task directly."
                    )

    def _get_working_tree_status_lines(self) -> list[str] | None:
        """Return porcelain status lines for the current working tree.

        Returns:
            List of non-empty porcelain status lines, or None if git status fails.
        """
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            cwd=self.repo_dir,
        )
        if result.returncode != 0:
            return None
        return [line for line in result.stdout.strip().split("\n") if line]

    def check_dirty_working_directory(self) -> bool:
        """Check for uncommitted changes and warn if present.

        This is a non-blocking warning. Uncommitted changes from prior work
        will be included in the first task's diff and may trigger the LoC
        threshold. The operator may know what they're doing, so we just warn.

        Returns:
            True when the working tree is dirty, False otherwise.
        """
        status_lines = self._get_working_tree_status_lines()
        if status_lines is None:
            return False  # Git command failed, skip warning
        if not status_lines:
            return False  # Working directory is clean

        file_count = len(status_lines)
        print()
        print("⚠️  WARNING: Working directory has uncommitted changes")
        print(f"   {file_count} file(s) modified")
        print("   These will be included in the first task's diff and may trigger LoC threshold.")
        if self.loc_threshold > 0:
            print(
                f"   Consider committing first or running with --loc-threshold={self.loc_threshold * 2}"
            )
        else:
            print("   Consider committing first, or set --loc-threshold to a positive value.")
        print()
        return True

    def check_uncommitted_tasklist(self) -> None:
        """Check if the tasklist file has uncommitted changes and warn.

        This is a non-blocking warning. An uncommitted tasklist means that
        task completion markers (- [ ] → - [x]) from prior runs haven't been
        committed, which can cause confusion about which tasks are actually done.
        """
        if self.task:
            return  # No tasklist in --task mode

        tasklist_path = self.repo_dir / self.tasklist
        if not tasklist_path.exists():
            return  # Tasklist doesn't exist (will be caught by preflight_checks)

        # Check if tasklist has uncommitted changes
        result = subprocess.run(
            ["git", "status", "--porcelain", "--", str(tasklist_path)],
            capture_output=True,
            text=True,
            cwd=self.repo_dir,
        )
        if result.returncode != 0:
            return  # Git command failed, skip warning

        status_output = result.stdout.rstrip("\n")  # Preserve leading spaces
        if not status_output:
            return  # Tasklist is clean

        # Determine if it's modified, staged, or both
        # Git porcelain format: XY filename
        # X = index status (staged), Y = worktree status (unstaged)
        status_code = status_output[:2] if len(status_output) >= 2 else ""
        is_staged = status_code[0] in "MADRCU"
        is_modified = status_code[1] in "MADRCU"

        print()
        print(f"⚠️  WARNING: Tasklist has uncommitted changes: {self.tasklist}")
        if is_staged and is_modified:
            print("   Changes are both staged and unstaged.")
        elif is_staged:
            print("   Changes are staged but not committed.")
        else:
            print("   Changes are not staged.")
        print("   Task completion markers may not reflect actual repository state.")
        print("   Consider committing the tasklist before running.")
        print()

    def cleanup(self):
        """Remove known transient files from work directory.

        Only removes files that millstone itself creates as transient artifacts.
        User-created files (config, policy, notes, etc.) are never touched.
        """
        transient_files = {
            "STOP.md",
        }
        if self.work_dir.exists():
            for name in transient_files:
                item = self.work_dir / name
                if item.exists():
                    item.unlink()

    def _get_provider(self, role: str = "default") -> CLIProvider:
        """Get CLI provider for a given role.

        Args:
            role: Canonical roles include "author", "reviewer", "sanity", and "analyzer".
                "builder" is a backward-compatible alias resolved via the active profile.

        Returns:
            CLIProvider instance for the specified role.
        """
        canonical_role = self.profile.resolve_role(role)
        if (
            self._loop_adapter is not None
            and self.profile.loop_id is not None
            and canonical_role not in _ORCHESTRATOR_INTERNAL_ROLES
            and not self._loop_adapter.validate_role_id(self.profile.loop_id, canonical_role)
        ):
            raise ConfigurationError(
                f"Role {canonical_role!r} is not declared by loop {self.profile.loop_id!r}"
            )
        # Map role to CLI name
        cli_name = {
            "default": self._cli_default,
            "author": self._cli_builder,
            "builder": self._cli_builder,
            "reviewer": self._cli_reviewer,
            "sanity": self._cli_sanity,
            "analyzer": self._cli_analyzer,
            "release_eng": self._cli_release_eng,
            "sre": self._cli_sre,
        }.get(canonical_role, self._cli_default)

        # Return cached provider or create new one
        if cli_name not in self._providers:
            provider_kwargs = {"yolo": self._codex_yolo} if cli_name == "codex" else {}
            self._providers[cli_name] = get_provider(cli_name, **provider_kwargs)
        return self._providers[cli_name]

    def _is_run_claude_patched(self) -> bool:
        """Check if run_claude method is patched/mocked for testing.

        This is used solely to maintain backward compatibility with legacy tests
        that mock run_claude directly.
        """
        # Check instance-level patch (most common in tests)
        if "run_claude" in self.__dict__:
            return True
        # Check if it's a Mock object (via mock_calls or side_effect)
        if hasattr(self.run_claude, "mock_calls") or hasattr(self.run_claude, "side_effect"):
            return True
        # Check if function code is different (class-level patch)
        return bool(
            hasattr(self.run_claude, "__func__")
            and self.run_claude.__func__ is not Orchestrator.run_claude
        )

    def _stage_untracked_files(self) -> None:
        """Ensure untracked files are included in diffs (intent-to-add).

        Runs 'git add -N -- <file>' for all untracked files that are not ignored.
        This allows 'git diff HEAD' to see them as new files.
        """
        try:
            untracked = self.git("ls-files", "--others", "--exclude-standard").strip()
            if untracked:
                for file_path in untracked.split("\n"):
                    if file_path.strip():
                        subprocess.run(
                            ["git", "add", "-N", "--", file_path.strip()],
                            cwd=self.repo_dir,
                            capture_output=True,
                        )
        except Exception as e:
            self.log("git_add_intent_failed", error=str(e))

    def run_agent(
        self,
        prompt: str,
        *,
        resume: str | None = None,
        model: str | None = None,
        role: str = "default",
        output_schema: str | None = None,
        cwd: Path | None = None,
        read_only: bool = False,
    ) -> str:
        """Run an agent with a prompt and return its output."""
        self._last_agent_session_id = None
        provider = self._get_provider(role)
        canonical_role = self.profile.resolve_role(role)
        if model is None:
            model = {
                "author": self._model_builder,
                "builder": self._model_builder,
                "reviewer": self._model_reviewer,
                "analyzer": self._model_analyzer,
            }.get(canonical_role)

        # Determine if we should use specialized run_claude method
        # (which supports local execution and mocking in tests)
        cli_name = {
            "default": self._cli_default,
            "author": self._cli_builder,
            "builder": self._cli_builder,
            "reviewer": self._cli_reviewer,
            "sanity": self._cli_sanity,
            "analyzer": self._cli_analyzer,
            "release_eng": self._cli_release_eng,
            "sre": self._cli_sre,
        }.get(canonical_role, self._cli_default)

        def execute_run(p: str, r: str | None) -> CLIResult:
            kwargs: dict[str, Any] = {}
            effort_role = "builder" if canonical_role == "author" else canonical_role
            effort = self._role_efforts.get(effort_role)
            if effort is not None:
                allowed = _EFFORT_LEVELS.get(cli_name)
                if not allowed:
                    raise ConfigurationError(f"effort_{effort_role} is unsupported by {cli_name}")
                if effort not in allowed:
                    raise ConfigurationError(
                        f"Invalid effort_{effort_role} for {cli_name}. Choose from {', '.join(allowed)}"
                    )
                kwargs["effort"] = effort
            if r is not None:
                kwargs["resume"] = r
            if read_only:
                if cli_name not in {"codex", "claude", "antigravity"}:
                    raise ConfigurationError(f"Read-only planning unsupported by {cli_name}")
                kwargs["read_only"] = True
            elif (
                cli_name == "codex"
                and canonical_role == "author"
                and self.profile.capability_tier != CapabilityTier.C0_READ_ONLY
            ):
                kwargs["workspace_write"] = True

            if cli_name == "claude":
                if cwd is not None:
                    kwargs["cwd"] = cwd
                # Use the mockable run_claude_result method
                result = self.run_claude_result(
                    p,
                    model=model,
                    output_schema=output_schema,
                    schema_work_dir=str(self.work_dir) if output_schema else None,
                    **kwargs,
                )
            else:
                result = provider.run(
                    p,
                    model=model,
                    cwd=str(cwd or self.repo_dir),
                    output_schema=output_schema,
                    schema_work_dir=str(self.work_dir) if output_schema else None,
                    **kwargs,
                )

            self.log(
                "response_received",
                cli=cli_name,
                output=result.output,
                returncode=str(result.returncode),
                stderr=result.stderr if result.stderr and result.stderr != result.output else None,
            )
            error_message = result.error_message
            if (
                not error_message
                and result.returncode
                and canonical_role in {"reviewer", "release_eng"}
            ):
                error_message = result.stderr.strip() or f"CLI exited with code {result.returncode}"
            if error_message:
                self._last_agent_session_id = None
                self.log("cli_error", cli=cli_name, error=error_message)
                suggestion = cli_error_guidance(result.returncode, error_message)
                if suggestion:
                    progress(f"  Suggestion: {suggestion}")
                raise AgentExecutionError(f"{provider.name} ({canonical_role}): {error_message}")
            return result

        result = execute_run(prompt, resume)
        if result.returncode == 0:
            self._last_agent_session_id = result.session_id

        # Check for CLI errors
        if result.returncode != 0 and not result.stdout.strip():
            error_msg = (
                result.stderr.strip()
                if result.stderr
                else f"CLI exited with code {result.returncode}"
            )
            self.log("cli_error", cli=cli_name, returncode=str(result.returncode), error=error_msg)
            suggestion = cli_error_guidance(result.returncode, result.stderr or "")
            if suggestion:
                progress(f"  Suggestion: {suggestion}")
            progress("  Resume with: millstone --continue")

        # Unwrapping and token tracking
        final_output = extract_claude_result(result.stdout)

        # Track tokens for non-Claude providers (Claude tracking is handled in run_claude)
        if cli_name != "claude":
            self._task_tokens_in += len(prompt) // 4
            self._task_tokens_out += len(final_output) // 4

        # Check if response is empty and retry once if so
        should_retry = False
        if self.retry_on_empty_response:
            should_retry = is_empty_response(
                final_output, expected_schema=output_schema, min_length=self.min_response_length
            )

        if (
            should_retry
            and canonical_role == "author"
            and self._tasklist_baseline is not None
            and not self.task
        ):
            tasklist_path = self.repo_dir / self.tasklist
            if (
                tasklist_path.exists()
                and read_project_text(tasklist_path) != self._tasklist_baseline
            ):
                should_retry = False

        if should_retry:
            self.log("empty_response_retry", role=role, output_schema=output_schema)

            # Account for retry tokens (only for non-Claude, as run_claude handles it)
            if cli_name != "claude":
                self._task_tokens_in += len(prompt) // 4

            retry_result = execute_run(prompt, resume)
            self._last_agent_session_id = (
                retry_result.session_id if retry_result.returncode == 0 else None
            )
            final_output = extract_claude_result(retry_result.stdout)

            if cli_name != "claude":
                self._task_tokens_out += len(final_output) // 4

            if is_empty_response(
                final_output, expected_schema=output_schema, min_length=self.min_response_length
            ):
                self.log("empty_response_fallback", role=role, output_schema=output_schema)
                if output_schema == "sanity_check":
                    return '{"status": "HALT", "reason": "Agent returned empty response"}'
                if output_schema == "review_decision":
                    return '{"status": "REQUEST_CHANGES", "review": "Reviewer returned empty response", "summary": "Empty review response", "findings": ["Reviewer returned empty response"], "findings_by_severity": {"critical": [], "high": ["Reviewer returned empty response"], "medium": [], "low": [], "nit": []}, "impossible_condition": null, "tasklist_fix_recommendation": null}'

        return final_output

    def _agent_session_id(self, output: str) -> str | None:
        if self._last_agent_session_id:
            return self._last_agent_session_id
        match = re.search(r"session_id[\":\s]+([a-f0-9-]+)", output)
        return match.group(1) if match else None

    def run_claude_result(
        self,
        prompt: str,
        resume: str | None = None,
        model: str | None = None,
        output_schema: str | None = None,
        schema_work_dir: str | None = None,
        cwd: Path | None = None,
        read_only: bool = False,
    ) -> CLIResult:
        """Run Claude CLI agent and return full result object.

        This method handles the dual requirement of supporting full CLI results
        (error codes, stderr) in production, while supporting legacy string-only
        mocks in tests.
        """
        # Check if run_claude has been patched/mocked
        is_patched = self._is_run_claude_patched()

        if not is_patched:
            # Production path: Use provider directly to get real return codes and errors
            from millstone.agent_providers import get_provider

            provider = get_provider("claude")
            result = provider.run(
                prompt,
                resume=resume,
                model=model,
                cwd=str(cwd or self.repo_dir),
                output_schema=output_schema,
                schema_work_dir=schema_work_dir,
                **({"read_only": True} if read_only else {}),
            )
            # Track tokens for production path
            self._task_tokens_in += len(prompt) // 4
            self._task_tokens_out += len(result.output) // 4
            return result

        # Test/Mock path: Call the patched method which returns a string
        # Construct kwargs to avoid passing None values to fragile mocks
        kwargs: dict[str, Any] = {}
        if resume is not None:
            kwargs["resume"] = resume
        if model is not None:
            kwargs["model"] = model
        if output_schema is not None:
            kwargs["output_schema"] = output_schema
        if schema_work_dir is not None:
            kwargs["schema_work_dir"] = schema_work_dir
        if cwd is not None:
            kwargs["cwd"] = cwd

        output = self.run_claude(prompt, **kwargs)

        # Track tokens for mock path (using string length)
        # Note: If mock returned CLIResult, we use its output length
        out_str = output.output if isinstance(output, CLIResult) else str(output)
        self._task_tokens_in += len(prompt) // 4
        self._task_tokens_out += len(out_str) // 4

        # If the mock returned a CLIResult object (some do), pass it through
        if isinstance(output, CLIResult):
            return output

        # Wrap string output in a success result
        return CLIResult(output=str(output), returncode=0, stdout=str(output), stderr="")

    def run_claude(
        self,
        prompt: str,
        resume: str | None = None,
        model: str | None = None,
        output_schema: str | None = None,
        schema_work_dir: str | None = None,
        cwd: Path | None = None,
    ) -> str:
        """Run Claude CLI agent and return output string.

        This method is kept for backwards compatibility and to allow tests to
        patch agent execution with a simple string return.
        """
        # Instantiate/get the Claude provider directly to avoid recursion
        from millstone.agent_providers import get_provider

        provider = get_provider("claude")

        result = provider.run(
            prompt,
            resume=resume,
            model=model,
            cwd=str(cwd or self.repo_dir),
            output_schema=output_schema,
            schema_work_dir=schema_work_dir,
        )

        # Track token estimates (roughly 4 chars per token)
        self._task_tokens_in += len(prompt) // 4
        self._task_tokens_out += len(result.output) // 4

        return result.output

    def git(self, *args, check: bool = False) -> str:
        """Run git command and return output."""
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=check,
            cwd=self.repo_dir,
        )
        return result.stdout

    def _candidate_diff(
        self, base: str, *, tree: str | None = None, exclude: Path | None = None
    ) -> str:
        """Render the same content-sensitive patch for review and commit verification."""
        args = [
            "diff",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
        ]
        args.append(base)
        if tree is not None:
            args.append(tree)
        args.append("--")
        if exclude is not None and exclude.is_relative_to(self.repo_dir):
            args.append(f":(top,literal,exclude){exclude.relative_to(self.repo_dir).as_posix()}")
        return self.git(*args, check=True)

    def _commit_reviewed_changes(
        self,
        task_title: str,
        *,
        parent: str,
        expected_diff: str,
        reviewed_diff: str,
        review_base: str | None = None,
    ) -> bool:
        """Draft a message, then commit exactly the eligible, reviewed Git content."""
        default_message = next(
            (line.strip() for line in task_title.splitlines() if line.strip()),
            "Complete Millstone task",
        )
        builder_output = ""

        def fail(reason: str) -> bool:
            self.last_commit_failure = {
                "status": reason,
                "builder_output": builder_output,
            }
            self.log("commit_failed", reason=reason, builder_output=builder_output[:2000])
            progress(f"{self._task_prefix()} Git commit failed: {reason}")
            return False

        def matches_expected() -> bool:
            return (
                self.git("rev-parse", "HEAD", check=True).strip() == parent
                and self._candidate_diff(parent) == expected_diff
            )

        try:
            self.last_commit_failure = None
            if not expected_diff or not matches_expected():
                return fail("The pending patch no longer matches the approved change.")

            change = (
                f"Review base `{review_base or parent}`.\n\n## Approved Diff\n\n{reviewed_diff}"
            )
            if expected_diff != reviewed_diff:
                change += f"\n\n## Pending Commit Diff\n\n{expected_diff}"
            prompt = self.load_prompt("commit_prompt.md")
            if "{{APPROVED_CHANGE}}" in prompt:
                prompt = prompt.replace("{{APPROVED_CHANGE}}", change)
            else:
                prompt = f"{prompt}\n\n{change}"
            prompt = self._with_pinned_task(prompt, self._task_for_prompt())
            progress(f"{self._task_prefix()} Drafting commit message...")
            builder_output = self.run_agent(prompt, role="builder").strip()
            if not matches_expected():
                return fail("The pending patch changed while drafting the commit message.")

            paths = self.git("diff", "--name-only", "--no-renames", "-z", parent, "--", check=True)
            self.git(
                "--literal-pathspecs",
                "add",
                "-u",
                "--",
                *paths.rstrip("\0").split("\0"),
                check=True,
            )
            expected_tree = self.git("write-tree", check=True).strip()
            if self._candidate_diff(parent, tree=expected_tree) != expected_diff:
                return fail("The staged tree differs from the approved change.")
            if self.git("rev-parse", "HEAD", check=True).strip() != parent:
                return fail("HEAD changed before the verified commit.")

            message = builder_output or default_message
            self.git(
                "commit",
                "-m",
                message,
                "-m",
                "Generated with millstone orchestrator",
                check=True,
            )
            commit, parents, tree = (
                self.git("show", "-s", "--format=%H%n%P%n%T", "HEAD", check=True)
                .strip()
                .splitlines()
            )
            if commit == parent or parents != parent or tree != expected_tree:
                return fail("The resulting commit does not have the expected parent and tree.")
            self.log("commit_verified", commit=commit, parent=parents, tree=tree)
        except subprocess.CalledProcessError as error:
            return fail((error.stderr or str(error)).strip())
        self._update_loc_baseline()
        return True

    def load_prompt(self, name: str) -> str:
        """Load a prompt file from custom dir or package resources."""
        if self._custom_prompts_dir:
            content = read_project_text(self._custom_prompts_dir / name)
        else:
            # Default: load from package resources (works with pip/pipx install)
            content = files("millstone.prompts").joinpath(name).read_text(encoding="utf-8")

        # Append hidden tag for debugging and stable testing
        return f"{content}\n\n<!-- prompt_name: {name} -->"

    def _apply_provider_placeholders(self, prompt: str, placeholders: dict[str, str]) -> str:
        """Replace provider-specific placeholder tokens in a prompt.

        Only tokens present in *placeholders* are touched. Raises ``ValueError``
        if a provider key appears in the template but its resolved value is the
        empty string.
        """
        for key, value in placeholders.items():
            token = f"{{{{{key}}}}}"
            if token in prompt:
                if not value:
                    raise ValueError(f"Provider placeholder {token} resolved to empty string")
                prompt = prompt.replace(token, value)
        return prompt

    def get_task_prompt(self) -> str:
        """Generate prompt for a direct task (when --task is used)."""
        prompt = self.load_prompt("task_prompt.md").replace("{{TASK}}", self.task or "")
        prompt = self._apply_provider_placeholders(
            prompt,
            self._outer_loop_manager.tasklist_provider.get_prompt_placeholders(),
        )
        if self.shared_state_dir:
            prompt += (
                "\n\n---\n\n"
                "## Worktree Worker Notes\n\n"
                "- This run is a worktree worker (`--shared-state-dir` is set).\n"
                "- You MAY update tasklist task text/metadata for coherence if your implementation requires it.\n"
                "- Do NOT mark task checkboxes complete. The control plane handles completion marking.\n"
            )
        if self.no_tasklist_edits:
            prompt += (
                "\n\n---\n\n"
                "## Hard Constraint\n\n"
                f"- `--no-tasklist-edits` is active. Do NOT edit `{self.tasklist}`.\n"
                "- Do NOT check off tasks or rewrite task text.\n"
                "- The worktree control plane owns tasklist updates.\n"
            )
        return self._with_pinned_task(prompt, self._task_for_prompt())

    def _tasklist_fix_scope_notes(self) -> str:
        if not self._tasklist_fix_enabled():
            return ""

        provider_placeholders = self._outer_loop_manager.tasklist_provider.get_prompt_placeholders()
        update_instructions = provider_placeholders.get("TASKLIST_UPDATE_INSTRUCTIONS", "")
        targeted_update_instruction = self._tasklist_fix_targeted_update_instruction()
        notes = [
            "## Tasklist Repair Mode",
            "",
            "- Reviewer agreed the selected task contains an impossible or contradictory condition.",
            "- `--allow-tasklist-fix` is active for the selected task.",
            "- Do not persist a tasklist/backlog edit yourself during this fix cycle.",
            "- Adjust the repaired scope in code as needed, then return a structured repaired-task proposal for the selected task only.",
            "- The reviewer will review that exact proposal together with the code changes.",
            "- If approved, the orchestrator will apply exactly that reviewed proposal through the tasklist provider.",
            "- Do not edit, reorder, or summarize any other task.",
            "- Make the corresponding code changes needed for the repaired task scope, if any.",
        ]
        if update_instructions:
            notes.extend(
                ["", "Provider update behavior for the approved repair:", update_instructions]
            )
        if targeted_update_instruction:
            notes.extend(
                ["", "Selected-task target for the approved repair:", targeted_update_instruction]
            )
        if self._task_impossible_decision and self._task_impossible_decision.impossible_condition:
            notes.extend(
                [
                    "",
                    "Reviewer-confirmed impossible condition:",
                    self._task_impossible_decision.impossible_condition,
                ]
            )
        if (
            self._task_impossible_decision
            and self._task_impossible_decision.tasklist_fix_recommendation
        ):
            notes.extend(
                [
                    "",
                    "Recommended tasklist fix:",
                    self._task_impossible_decision.tasklist_fix_recommendation,
                ]
            )
        return "\n".join(notes)

    def _supports_tasklist_fix(self) -> bool:
        return not self.task

    def _tasklist_fix_allowed(self) -> bool:
        return self.allow_tasklist_fix and self._supports_tasklist_fix()

    def _tasklist_fix_enabled(self) -> bool:
        return self._tasklist_fix_allowed() and self._tasklist_fix_scope_active

    def _task_prefix(self) -> str:
        """Return the task prefix for progress messages, e.g., '[Task 2/5]'."""
        return f"[Task {self.current_task_num}/{self.total_tasks}]"

    def _build_current_task_item(self) -> TasklistItem | None:
        current_id = self._current_task_id
        if not current_id:
            return None

        metadata = (
            self._tasklist_manager._parse_task_metadata(self._current_task_text)
            if self._current_task_text
            else {}
        )
        title = (
            metadata.get("title") or self.current_task_title or self._current_task_text or "task"
        )
        return TasklistItem(
            task_id=current_id,
            title=title,
            status=TaskStatus.todo,
            design_ref=metadata.get("design_ref"),
            opportunity_ref=metadata.get("opportunity_ref"),
            risk=metadata.get("risk"),
            tests=metadata.get("tests"),
            criteria=metadata.get("criteria"),
            acceptance_criteria=metadata.get("acceptance_criteria") or [],
            context=metadata.get("context"),
        )

    def _get_selected_task_item(self) -> TasklistItem | None:
        if self._selected_task_item is not None:
            return self._selected_task_item
        if not self._current_task_id:
            return None
        if not self.task:
            with contextlib.suppress(Exception):
                item = self._outer_loop_manager.tasklist_provider.get_task(self._current_task_id)
                if item is not None:
                    self._selected_task_item = item
                    return item
        self._selected_task_item = self._build_current_task_item()
        return self._selected_task_item

    def _render_task_item(self, task: TasklistItem | None) -> str:
        if task is None:
            return "(unavailable)"
        lines = [
            f"- ID: {task.task_id}",
            f"- Title: {task.title}",
            f"- Status: {task.status.value}",
            f"- Design Ref: {task.design_ref or '<none>'}",
            f"- Opportunity Ref: {task.opportunity_ref or '<none>'}",
            f"- Risk: {task.risk or '<none>'}",
            f"- Tests: {task.tests or '<none>'}",
            f"- Criteria: {task.criteria or '<none>'}",
            f"- Context: {task.context or '<none>'}",
        ]
        if task.acceptance_criteria:
            lines.append("- Acceptance Criteria:")
            lines.extend(f"  - {criterion}" for criterion in task.acceptance_criteria)
        else:
            lines.append("- Acceptance Criteria: <none>")
        return "\n".join(lines)

    def _task_for_prompt(self) -> TasklistItem | None:
        """Use the pinned record, with a local preview before the run selects a task."""
        task = self._get_selected_task_item()
        if task is not None or self.task or self._selected_task_line:
            return task
        provider = self._outer_loop_manager.tasklist_provider
        if isinstance(provider, FileTasklistProvider):
            return next(
                (item for item in provider.list_tasks() if item.status == TaskStatus.todo), None
            )
        return None

    @staticmethod
    def _task_acceptance_criteria(task: TasklistItem | None) -> list[str]:
        if task is None:
            return []
        return task.acceptance_criteria or ([task.criteria] if task.criteria else [])

    def _with_pinned_task(self, prompt: str, task: TasklistItem | None) -> str:
        """Place the authoritative task and its requirements ahead of role instructions."""
        task_text = self.task or self._selected_task_line
        lines = ["## Pinned Task", ""]
        if task is not None:
            lines.append(f"ID: {task.task_id}")
            if not self.task:
                if isinstance(self._outer_loop_manager.tasklist_provider, FileTasklistProvider):
                    if task.raw:
                        task_text = f"- [ ] {task.raw.splitlines()[0]}"
                    else:
                        task_text = task_text or task.title
                else:
                    task_text = task.title
        if not task_text:
            return prompt
        lines.append(task_text)
        if task is not None:
            for name, value in (
                ("Tests", task.tests),
                ("Risk", task.risk),
                ("Design reference", task.design_ref),
                ("Opportunity reference", task.opportunity_ref),
                ("Context", task.context),
            ):
                if value:
                    lines.append(f"{name}: {value}")
        criteria = self._task_acceptance_criteria(task)
        if criteria:
            lines.append("Acceptance criteria:")
            lines.extend(f"- {criterion}" for criterion in criteria)
        else:
            lines.append("Acceptance criteria: none recorded.")
        return "\n".join(lines) + "\n\n---\n\n" + prompt

    def _tasklist_fix_targeted_update_instruction(self) -> str:
        task = self._get_selected_task_item()
        if task is None:
            return ""

        from millstone.artifact_providers.file import FileTasklistProvider
        from millstone.artifact_providers.jira import JiraTasklistProvider
        from millstone.artifact_providers.mcp import MCPTasklistProvider

        provider = self._outer_loop_manager.tasklist_provider
        if isinstance(provider, JiraTasklistProvider):
            return (
                f"Use the jira MCP tools to find issue '{task.task_id}' and update that existing "
                "issue in place. Do not create a duplicate issue or change any other issue."
            )
        if isinstance(provider, MCPTasklistProvider):
            return (
                f"Use the {provider._mcp_server} MCP tools to find task '{task.task_id}' and "
                "update that existing task in place. Do not create a duplicate task or change "
                "any other task."
            )
        if isinstance(provider, FileTasklistProvider):
            return (
                f"Update only the selected task with ID `{task.task_id}` in `{self.tasklist}`. "
                "Do not edit any other task."
            )
        return ""

    def _build_task_repair_proposal_prompt(self) -> str:
        task = self._get_selected_task_item()
        if task is None:
            raise ValueError("No selected task is available for task repair proposal")

        parts = [
            "Return ONLY one JSON object describing the repaired selected task.",
            "This proposal will be reviewed and then applied through the tasklist provider.",
            "",
            "Selected task update instruction:",
            self._tasklist_fix_targeted_update_instruction() or "(none)",
            "",
            "Current selected task:",
            self._render_task_item(task),
        ]
        if self._task_impossible_decision and self._task_impossible_decision.impossible_condition:
            parts.extend(
                [
                    "",
                    "Reviewer-confirmed impossible condition:",
                    self._task_impossible_decision.impossible_condition,
                ]
            )
        if (
            self._task_impossible_decision
            and self._task_impossible_decision.tasklist_fix_recommendation
        ):
            parts.extend(
                [
                    "",
                    "Reviewer-recommended tasklist fix:",
                    self._task_impossible_decision.tasklist_fix_recommendation,
                ]
            )
        parts.extend(
            [
                "",
                "Preserve any field that should remain unchanged by copying its current value.",
                "Set nullable fields to null only when the repaired task should clear them.",
                "Do not change the task status. The orchestrator will preserve the current status.",
            ]
        )
        return "\n".join(parts)

    def _collect_task_repair(self) -> TasklistItem:
        task = self._get_selected_task_item()
        if task is None:
            raise ValueError("No selected task is available for task repair")

        proposal_output = self.run_agent(
            self._build_task_repair_proposal_prompt(),
            resume=self.builder_session_id,
            role="author",
            output_schema="task_repair_proposal",
        )
        proposal = parse_task_repair_proposal(proposal_output)
        if proposal is None:
            raise ValueError("Builder did not return a valid task repair proposal")

        return TasklistItem(
            task_id=task.task_id,
            title=proposal.title,
            status=task.status,
            design_ref=proposal.design_ref,
            opportunity_ref=proposal.opportunity_ref,
            risk=proposal.risk,
            tests=proposal.tests,
            criteria=proposal.criteria,
            acceptance_criteria=proposal.acceptance_criteria or [],
            context=proposal.context,
        )

    def _ensure_tasklist_provider_author_callback(self) -> None:
        provider = self._outer_loop_manager.tasklist_provider
        if (
            hasattr(provider, "set_agent_callback")
            and getattr(provider, "_agent_callback", None) is None
        ):
            provider.set_agent_callback(lambda p, **k: self.run_agent(p, role="author", **k))

    def _can_finalize_remote_task_completion(self) -> tuple[bool, str | None]:
        """Check whether the active profile may perform direct remote task completion."""
        try:
            self._capability_gate.assert_permitted(CapabilityTier.C2_REMOTE_BOUNDED)
        except Exception as exc:
            return False, str(exc)
        if EffectClass.transactional not in self.profile.permitted_effect_classes:
            return False, "Effect class transactional is not in permitted_effect_classes"
        return True, None

    def _finalize_remote_task_completion(self) -> bool:
        """Ensure MCP-backed tasks are marked done after a successful task run."""
        from millstone.artifact_providers.mcp import MCPTasklistProvider

        if self.task or not self._current_task_id:
            return True

        provider = self._outer_loop_manager.tasklist_provider
        if not isinstance(provider, MCPTasklistProvider):
            return True

        allowed, reason = self._can_finalize_remote_task_completion()
        if not allowed:
            self.log(
                "remote_task_completion_skipped",
                task_id=self._current_task_id,
                reason=reason,
            )
            return True

        try:
            self._ensure_tasklist_provider_author_callback()
            provider.update_task_status(self._current_task_id, TaskStatus.done)
            self.log("remote_task_marked_complete", task_id=self._current_task_id)
            return True
        except Exception as exc:
            self.log(
                "remote_task_completion_failed",
                task_id=self._current_task_id,
                error=str(exc),
            )
            progress(f"{self._task_prefix()} ERROR: failed to mark remote task complete: {exc}")
            return False

    def extract_current_task_line(self) -> str:
        if self._selected_task_line:
            return self._selected_task_line
        return self._tasklist_manager.extract_current_task_line()

    def extract_current_task_title(self) -> str:
        if self._selected_task_title:
            return self._selected_task_title
        return self._tasklist_manager.extract_current_task_title()

    def extract_current_task_risk(self) -> str | None:
        if self.current_task_risk:
            return self.current_task_risk
        return self._tasklist_manager.extract_current_task_risk()

    def extract_current_task_context_file(self) -> str | None:
        if self._selected_task_context_file:
            return self._selected_task_context_file
        if self._selected_task_line or self.task:
            return None
        return self._tasklist_manager.extract_current_task_context_file()

    def extract_current_task_group(self) -> str | None:
        if self.current_task_group:
            return self.current_task_group
        return self._tasklist_manager.extract_current_task_group()

    def get_task_context_file_content(self) -> str | None:
        # Prefer cached context file to ensure stability during review cycles.
        context_file = self.extract_current_task_context_file()
        if not context_file:
            return None
        return self._tasklist_manager.get_task_context_file_content(
            log_callback=self.log,
            context_file_override=context_file,
        )

    def get_group_context(self, group_name: str | None = None) -> str | None:
        # Delegates to ContextManager
        return self._context_manager.get_group_context(
            group_name=group_name,
            current_task_group=self.current_task_group,
        )

    def accumulate_group_context(
        self,
        task_text: str,
        group_name: str | None = None,
        git_diff: str | None = None,
    ) -> bool:
        # Delegates to ContextManager
        return self._context_manager.accumulate_group_context(
            task_text=task_text,
            group_name=group_name,
            git_diff=git_diff,
            current_task_group=self.current_task_group,
            log_callback=self.log,
            extract_context_callback=self.extract_context_summary,
        )

    def extract_context_summary(
        self,
        task_text: str,
        git_diff: str,
    ) -> dict | None:
        # Delegates to ContextManager
        return self._context_manager.extract_context_summary(
            task_text=task_text,
            git_diff=git_diff,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=self.run_agent,
            log_callback=self.log,
        )

    def apply_risk_settings(self, risk_level: str | None) -> None:
        """Apply risk-based settings for the current task.

        Stores the task risk and adjusts max_cycles when the run is using the
        default cycle budget. Explicit or non-default configured max_cycles
        remain authoritative so CLI/config overrides propagate to the builder
        loop unchanged.

        Args:
            risk_level: The risk level ('low', 'medium', 'high') or None for default.
        """
        self.current_task_risk = risk_level

        if self._max_cycles_locked:
            self.max_cycles = self.base_max_cycles
            return

        if risk_level and risk_level in self.risk_settings:
            settings = self.risk_settings[risk_level]
            # Adjust max_cycles based on risk
            self.max_cycles = settings.get("max_cycles", self.base_max_cycles)
        else:
            # Use base max_cycles if no risk level or unknown
            self.max_cycles = self.base_max_cycles

    def requires_high_risk_approval(self) -> bool:
        """Check if current task requires approval due to high risk.

        Returns:
            True if task is high-risk and require_approval is set.
        """
        if self.no_approve or self.approve_high_risk:
            return False
        if self.current_task_risk != "high":
            return False
        settings = self.risk_settings.get("high", {})
        return settings.get("require_approval", False)

    def mark_task_complete(self) -> bool:
        # Delegates to TasklistManager
        return self._tasklist_manager.mark_task_complete(log_callback=self.log)

    def should_compact(self) -> bool:
        if isinstance(self._outer_loop_manager.tasklist_provider, TkTasklistProvider):
            return False
        # Delegates to TasklistManager (syncs completed_task_count first)
        self._tasklist_manager.completed_task_count = self.completed_task_count
        return self._tasklist_manager.should_compact()

    def verify_compaction(
        self,
        original_content: str,
        new_content: str,
        original_unchecked: list[str],
    ) -> tuple[bool, str]:
        # Delegates to TasklistManager
        return self._tasklist_manager.verify_compaction(
            original_content, new_content, original_unchecked
        )

    def run_compaction(self) -> bool:
        if isinstance(self._outer_loop_manager.tasklist_provider, TkTasklistProvider):
            raise PreflightError("tk stores individual tickets and does not support --compact.")
        # Delegates to TasklistManager (syncs completed_task_count before and after)
        self._tasklist_manager.completed_task_count = self.completed_task_count
        result = self._tasklist_manager.run_compaction(
            run_agent_callback=lambda p, schema_work_dir=None, **k: self.run_agent(
                p, role="author", **k
            ),
            get_prompt_callback=self.get_compact_prompt,
            log_callback=self.log,
        )
        self.completed_task_count = self._tasklist_manager.completed_task_count
        return result

    def _finalize_automatic_compaction(self) -> bool:
        """Commit tracked tasklist compaction so it cannot spill into the next task."""
        from millstone.artifact_providers.mcp import MCPTasklistProvider

        provider = self._outer_loop_manager.tasklist_provider
        if isinstance(provider, MCPTasklistProvider):
            return True

        status_lines = self._get_working_tree_status_lines()
        if status_lines is None:
            self.log("automatic_compaction_status_failed")
            progress("Automatic compaction completed, but git status failed.")
            return False
        if not status_lines:
            return True

        tasklist_path = str(self.tasklist)
        remaining_files = [line.split()[-1] for line in status_lines if line.strip()]
        unexpected_files = [path for path in remaining_files if path != tasklist_path]
        if unexpected_files:
            self.log(
                "automatic_compaction_unexpected_changes",
                tasklist=tasklist_path,
                files=",".join(unexpected_files),
            )
            progress(
                "Automatic compaction left unexpected working-tree changes; halting before the next task."
            )
            return False

        add_result = subprocess.run(
            ["git", "add", "--", tasklist_path],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
        )
        if add_result.returncode != 0:
            self.log(
                "automatic_compaction_git_add_failed",
                tasklist=tasklist_path,
                error=add_result.stderr.strip(),
            )
            progress("Automatic compaction could not stage the tasklist change.")
            return False

        commit_result = subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "Compact completed tasks in tasklist\n\nGenerated with millstone orchestrator",
            ],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
        )
        if commit_result.returncode != 0:
            self.log(
                "automatic_compaction_commit_failed",
                tasklist=tasklist_path,
                error=commit_result.stderr.strip(),
            )
            progress("Automatic compaction could not commit the tasklist change.")
            return False

        self._update_loc_baseline()
        progress("Auto-committed tasklist compaction.")
        return True

    def _run_automatic_compaction(self) -> bool:
        """Run compaction and finalize any tracked tasklist changes immediately."""
        if not self.run_compaction():
            return False
        return self._finalize_automatic_compaction()

    def run_eval(self, coverage: bool = False, mode: str | None = None) -> dict:
        def _emit_eval_evidence(eval_result: dict) -> None:
            record = make_eval_evidence(
                eval_result=eval_result,
                work_item_id=self._current_task_id,
                capability_tier=self.profile.capability_tier.value,
            )
            self._evidence_store.emit(record)

        return self._eval_manager.run_eval(
            coverage=coverage,
            mode=mode,
            log_callback=self.log,
            run_custom_eval_scripts_callback=self._run_custom_eval_scripts,
            emit_evidence_callback=_emit_eval_evidence,
        )

    def compare_evals(self) -> dict:
        # Delegates to EvalManager
        return self._eval_manager.compare_evals(log_callback=self.log)

    def _run_typing(self, cmd: str = "") -> dict:
        # Delegates to EvalManager (syncs thresholds first)
        self._eval_manager.category_thresholds = self.category_thresholds
        return self._eval_manager._run_typing(cmd)

    def _run_lint(self, cmd: str = "") -> dict:
        # Delegates to EvalManager (syncs thresholds first)
        self._eval_manager.category_thresholds = self.category_thresholds
        return self._eval_manager._run_lint(cmd)

    def _run_bandit(self) -> dict:
        # Delegates to EvalManager (syncs thresholds first)
        self._eval_manager.category_thresholds = self.category_thresholds
        return self._eval_manager._run_bandit()

    def _run_radon(self) -> dict:
        # Delegates to EvalManager (syncs thresholds first)
        self._eval_manager.category_thresholds = self.category_thresholds
        return self._eval_manager._run_radon()

    def _compute_composite_score(self, categories: dict) -> float:
        # Delegates to EvalManager (syncs weights first)
        self._eval_manager.category_weights = self.category_weights
        return self._eval_manager._compute_composite_score(categories)

    def _print_eval_trend_warnings(
        self, previous_eval: dict, current_eval: dict, delta: dict
    ) -> bool:
        # Delegates to EvalManager
        return self._eval_manager._print_eval_trend_warnings(
            previous_eval, current_eval, delta, log_callback=self.log
        )

    def _update_eval_summary(self, evals_dir: Path, timestamp_str: str, eval_result: dict) -> None:
        # Delegates to EvalManager
        return self._eval_manager._update_eval_summary(evals_dir, timestamp_str, eval_result)

    def save_task_metrics(
        self,
        task_text: str,
        outcome: str,
        cycles_used: int,
        eval_before: dict | None = None,
        eval_after: dict | None = None,
    ) -> Path:
        result = self._eval_manager.save_task_metrics(
            task_text=task_text,
            outcome=outcome,
            cycles_used=cycles_used,
            task_start_time=self._task_start_time,
            task_tokens_in=self._task_tokens_in,
            task_tokens_out=self._task_tokens_out,
            task_review_cycles=self._task_review_cycles,
            task_review_duration_ms=self._task_review_duration_ms,
            task_findings_count=self._task_findings_count,
            task_findings_by_severity=self._task_findings_by_severity,
            current_task_group=self.current_task_group,
            eval_before=eval_before,
            eval_after=eval_after,
            log_callback=self.log,
        )
        # Only emit review evidence for reviewer verdicts. Operational failure reasons
        # (eval_gate_failed, commit_failed, etc.) are not review verdicts and must not
        # be recorded as EvidenceKind.review to preserve the outcome contract.
        if outcome == "approved":
            record = make_review_evidence(
                task_text=task_text,
                outcome=outcome,
                cycles=cycles_used,
                findings_count=self._task_findings_count,
                findings_by_severity=dict(self._task_findings_by_severity),
                duration_ms=self._task_review_duration_ms,
                capability_tier=self.profile.capability_tier.value,
                work_item_id=self._current_task_id,
            )
            self._evidence_store.emit(record)
        return result

    def append_review_metric(
        self,
        task_text: str,
        verdict: str,
        findings: list[str] | None,
        findings_by_severity: dict[str, list[str]] | None,
        duration_ms: int,
        false_positive_indicator: bool = False,
    ) -> None:
        # Delegates to EvalManager
        return self._eval_manager.append_review_metric(
            task_text=task_text,
            verdict=verdict,
            findings=findings,
            findings_by_severity=findings_by_severity,
            duration_ms=duration_ms,
            cli_reviewer=self._cli_reviewer,
            false_positive_indicator=false_positive_indicator,
            log_callback=self.log,
        )

    def get_duration_by_complexity(self, limit: int = 100) -> dict:
        # Delegates to EvalManager
        return self._eval_manager.get_duration_by_complexity(
            limit=limit,
            parse_task_metadata_callback=self._tasklist_manager._parse_task_metadata,
        )

    def estimate_remaining_time(self, pending_tasks: list[dict]) -> dict:
        # Delegates to EvalManager
        return self._eval_manager.estimate_remaining_time(
            pending_tasks,
            parse_task_metadata_callback=self._tasklist_manager._parse_task_metadata,
        )

    def analyze_tasklist(self) -> dict:
        from millstone.artifact_providers.mcp import MCPTasklistProvider

        provider = self._outer_loop_manager.tasklist_provider
        if isinstance(provider, MCPTasklistProvider):
            label_str = ", ".join(provider._labels) if provider._labels else "none"
            print(f"Remote tasklist provider: {provider._mcp_server}")
            print(f"  Labels: {label_str}")

            # Fetch live task counts from the remote provider
            pending_count = 0
            completed_count = 0
            total_count = 0
            try:
                if provider._agent_callback is None:
                    provider.set_agent_callback(
                        lambda p, **k: self.run_agent(p, role="author", **k)
                    )
                provider.invalidate_cache()
                tasks = provider.list_tasks()
                for t in tasks:
                    if t.status == TaskStatus.done:
                        completed_count += 1
                    else:
                        pending_count += 1
                total_count = len(tasks)
                print(f"  Open tasks: {pending_count}")
            except Exception:
                print("  Open tasks: unable to fetch task count")

            print()
            print("Detailed task analysis is not available for remote providers.")
            print("Use --dry-run to inspect prompts that would be sent.")
            return {
                "pending_count": pending_count,
                "completed_count": completed_count,
                "total_count": total_count,
                "tasks": [],
                "dependencies": [],
                "suggested_order": [],
            }
        if not isinstance(provider, FileTasklistProvider):
            tasks = provider.list_tasks()
            held = self._operator_blocked_ids(announce=True)
            done = sum(t.status == TaskStatus.done for t in tasks)
            blocked = sum(
                t.status == TaskStatus.blocked
                or (t.task_id in held and t.status != TaskStatus.done)
                for t in tasks
            )
            ready = len(tasks) - blocked - done
            print(f"Tasklist: {self._get_task_source()}")
            print(f"Ready: {ready} | Blocked: {blocked} | Closed: {done}")
            return {
                "total_count": len(tasks),
                "pending_count": len(tasks) - done,
                "completed_count": done,
                "ready_count": ready,
                "blocked_count": blocked,
            }
        self._operator_blocked_ids(announce=True)
        return self._tasklist_manager.analyze_tasklist(
            estimate_time_callback=self.estimate_remaining_time,
            log_callback=self.log,
        )

    def _estimate_complexity(
        self,
        file_refs: list[str],
        keywords: list[tuple[str, str]],
        est_loc: int | None,
        ref_loc: int | None = None,
    ) -> str:
        # Delegates to TasklistManager
        return self._tasklist_manager._estimate_complexity(file_refs, keywords, est_loc, ref_loc)

    def split_task(self, task_number: int) -> dict:
        # Delegates to TasklistManager
        return self._tasklist_manager.split_task(
            task_number=task_number,
            run_agent_callback=lambda p, schema_work_dir=None, **k: self.run_agent(
                p, role="author", **k
            ),
            load_prompt_callback=self.load_prompt,
            log_callback=self.log,
        )

    def _run_eval_on_commit(self, task_text: str = "") -> bool:
        # Delegates to EvalManager (syncs baseline_eval first)
        self._eval_manager.baseline_eval = self.baseline_eval
        cycle_log_callback = self._cycle_log if getattr(self, "cycle_log_file", None) else None
        return self._eval_manager._run_eval_on_commit(
            task_text=task_text,
            task_prefix=self._task_prefix(),
            auto_rollback=self.auto_rollback,
            on_eval_regression=self.on_eval_regression,
            decision_gate_callback=lambda gate: self._halt_for_decision_gate(
                gate,
                merge_existing=False,
            ),
            cycle_log_callback=cycle_log_callback,
            log_callback=self.log,
            run_eval_callback=lambda: self.run_eval(),
        )

    def _run_eval_on_task(self, task_text: str = "") -> bool:
        # Delegates to EvalManager (syncs baseline_eval first)
        self._eval_manager.baseline_eval = self.baseline_eval
        cycle_log_callback = self._cycle_log if getattr(self, "cycle_log_file", None) else None
        return self._eval_manager._run_eval_on_task(
            eval_on_task=self.eval_on_task,
            task_text=task_text,
            task_prefix=self._task_prefix(),
            auto_rollback=self.auto_rollback,
            on_eval_regression=self.on_eval_regression,
            decision_gate_callback=lambda gate: self._halt_for_decision_gate(
                gate,
                merge_existing=False,
            ),
            cycle_log_callback=cycle_log_callback,
            log_callback=self.log,
            run_eval_callback=lambda mode: self.run_eval(mode=mode),
        )

    def _run_eval_gate(self, task_text: str = "") -> tuple[bool, dict | None]:
        # Delegates to EvalManager (syncs baseline_eval first)
        self._eval_manager.baseline_eval = self.baseline_eval
        return self._eval_manager._run_eval_gate(
            eval_on_task=self.eval_on_task,
            skip_eval=self.skip_eval,
            task_text=task_text,
            task_prefix=self._task_prefix(),
            log_callback=self.log,
            run_eval_callback=lambda mode: self.run_eval(mode=mode),
        )

    def _print_category_comparison(self, current_eval: dict) -> None:
        # Delegates to EvalManager (syncs baseline_eval first)
        self._eval_manager.baseline_eval = self.baseline_eval
        return self._eval_manager._print_category_comparison(current_eval)

    def _handle_eval_regression(
        self,
        current_eval: dict,
        task_text: str,
        reason: str,
        details: dict,
    ) -> bool:
        # Delegates to EvalManager
        cycle_log_callback = None
        if getattr(self, "cycle_log_file", None):
            cycle_log_callback = self._cycle_log
        return self._eval_manager._handle_eval_regression(
            current_eval=current_eval,
            task_text=task_text,
            reason=reason,
            details=details,
            on_eval_regression=self.on_eval_regression,
            cycle_log_callback=cycle_log_callback,
            log_callback=self.log,
        )

    def _perform_rollback(
        self,
        commit_hash: str,
        task_text: str,
        reason: str,
        details: dict,
    ) -> bool:
        # Delegates to EvalManager (syncs rollback context after)
        success = self._eval_manager._perform_rollback(
            commit_hash=commit_hash,
            task_text=task_text,
            reason=reason,
            details=details,
            log_callback=self.log,
        )
        if success and self._eval_manager.last_rollback_context:
            self.last_rollback_context = self._eval_manager.last_rollback_context
        return success

    def _load_rollback_context(self) -> dict | None:
        # Delegates to EvalManager (checks in-memory context first)
        if self.last_rollback_context:
            return self.last_rollback_context
        return self._eval_manager._load_rollback_context()

    def clear_rollback_context(self) -> None:
        # Delegates to EvalManager (clears both in-memory and file-based)
        self.last_rollback_context = None
        self._eval_manager.clear_rollback_context()

    def run_analyze(self, issues_file: str | None = None) -> dict:
        # Delegates to OuterLoopManager
        self._capability_gate.assert_permitted(CapabilityTier.C1_LOCAL_WRITE)
        return self._outer_loop_manager.run_analyze(
            issues_file=issues_file,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=lambda p, schema_work_dir=None, **k: self.run_agent(
                p, role="analyzer", **k
            ),
            reviewer_callback=lambda p, schema_work_dir=None, **k: self.run_agent(
                p, role="reviewer", **k
            ),
            load_rollback_context_callback=self._load_rollback_context,
            log_callback=self.log,
        )

    def run_design(
        self,
        opportunity: str,
        opportunity_id: str | None = None,
        *,
        revision: dict[str, str] | None = None,
        selected_opportunity: Opportunity | None = None,
    ) -> dict:
        # Delegates to OuterLoopManager
        self._capability_gate.assert_permitted(CapabilityTier.C1_LOCAL_WRITE)
        return self._outer_loop_manager.run_design(
            opportunity=opportunity,
            opportunity_id=opportunity_id,
            revision=revision,
            selected_opportunity=selected_opportunity,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=lambda p, schema_work_dir=None, **k: self.run_agent(
                p, role="author", **k
            ),
            reviewer_callback=lambda p, schema_work_dir=None, **k: self.run_agent(
                p, role="reviewer", **k
            ),
            log_callback=self.log,
        )

    def review_design(self, design_path: str, *, objective_context: str | None = None) -> dict:
        result = self._outer_loop_manager.review_design(
            design_path=design_path,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=lambda p, **k: self.run_agent(p, role="reviewer", **k),
            is_empty_response_callback=is_empty_response,
            parse_design_review_callback=parse_design_review,
            log_callback=self.log,
            objective_context=objective_context,
        )
        verdict = result.get("verdict", "unknown")
        record = make_design_review_evidence(
            design_path=design_path,
            outcome=verdict,
            strengths_count=len(result.get("strengths") or []),
            issues_count=len(result.get("issues") or []),
            capability_tier=self.profile.capability_tier.value,
        )
        self._evidence_store.emit(record)
        return result

    def run_review_diff(self, diff_content: str) -> dict:
        """Perform pre-merge QA review on a diff."""
        progress("Running pre-merge QA review...")
        prompt = self.load_prompt("review_diff_prompt.md")
        prompt = prompt.replace("{{DIFF_CONTENT}}", diff_content)
        prompt = prompt.replace("{{TASKLIST_SUMMARY}}", self.extract_current_task_title())

        output = self.run_agent(prompt, role="reviewer")

        data = parse_review_json(output)
        approved = (
            data is not None
            and data.get("verdict") == "APPROVED"
            and isinstance(data.get("reason"), str)
            and bool(data["reason"].strip())
        )

        return {"approved": approved, "output": output}

    def run_prepare_release(self) -> dict:
        """Prepare a new release based on completed tasks."""
        progress("Preparing release...")
        changelog_path = self.repo_dir / "CHANGELOG.md"
        changelog_content = ""
        release_commit = None
        try:
            base = self.git("rev-parse", "HEAD", check=True).strip()
            if (
                changelog_path.is_symlink()
                or self.git(
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--",
                    "CHANGELOG.md",
                    check=True,
                ).strip()
            ):
                raise ValueError(
                    "Commit or move existing CHANGELOG.md changes before preparing a release."
                )
            original_bytes = changelog_path.read_bytes() if changelog_path.exists() else None
            original = original_bytes.decode("utf-8") if original_bytes is not None else ""

            project_version = None
            if (
                tomllib is not None
                and self.git(
                    "ls-tree", "--name-only", base, "--", "pyproject.toml", check=True
                ).strip()
            ):
                project_toml = self.git("show", f"{base}:pyproject.toml", check=True)
                project_version = tomllib.loads(project_toml).get("project", {}).get("version")

            prompt = self._get_release_prompt(original)
            if project_version is not None:
                prompt += f"\n\nCommitted project version for this release: {project_version}\n"
            if self.dry_run:
                progress(prompt)
                return {"tag": None, "changelog_update": "", "dry_run": True}

            # The release prompt permits file edits. Give it a disposable copy,
            # then apply only the validated proposal to the real checkout.
            with tempfile.TemporaryDirectory(prefix="millstone-release-") as directory:
                proposal_dir = Path(directory)
                subprocess.run(
                    ["git", "init", "--quiet"], cwd=proposal_dir, capture_output=True, check=True
                )
                if original_bytes is not None:
                    (proposal_dir / "CHANGELOG.md").write_bytes(original_bytes)
                output = self.run_agent(prompt, role="release_eng", cwd=proposal_dir)

            version, updated = prepare_changelog(original, output)
            tag_name = f"v{version}"
            if self.git("tag", "--list", tag_name, check=True).strip():
                raise ValueError(f"Tag {tag_name} already exists.")
            if project_version is not None and project_version != version:
                raise ValueError(
                    f"Proposed version {version} does not match the committed "
                    f"pyproject.toml version {project_version}."
                )

            current = changelog_path.read_bytes() if changelog_path.exists() else None
            if (
                changelog_path.is_symlink()
                or current != original_bytes
                or self.git("rev-parse", "HEAD", check=True).strip() != base
                or self.git(
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--",
                    "CHANGELOG.md",
                    check=True,
                ).strip()
            ):
                raise ValueError(
                    "HEAD or CHANGELOG.md changed while the release was being prepared."
                )

            self._commit_release_changelog(changelog_path, original_bytes, updated, version, base)
            release_commit = self.git("rev-parse", "HEAD", check=True).strip()
            changelog_content = updated
            if (
                self.git("rev-parse", f"{release_commit}^", check=True).strip() != base
                or self.git("diff", "--name-only", base, release_commit, check=True).splitlines()
                != ["CHANGELOG.md"]
                or self.git("show", f"{release_commit}:CHANGELOG.md", check=True)
                != updated.replace("\r\n", "\n")
            ):
                raise ValueError("The release commit differs from the validated changelog update.")

            progress(f"Creating git tag {tag_name}...")
            self.git("tag", "-a", tag_name, "-m", f"Release {version}", release_commit, check=True)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                detail = (
                    error.stderr.decode(errors="replace")
                    if isinstance(error.stderr, bytes)
                    else error.stderr
                )
                message = detail.strip()
            else:
                message = str(error)
            if release_commit:
                message += f" Release commit {release_commit} was created without a tag."
            return {"changelog_update": changelog_content, "tag": None, "error": message}

        return {"changelog_update": changelog_content, "tag": tag_name}

    def _commit_release_changelog(
        self, path: Path, original: bytes | None, updated: str, version: str, base: str
    ) -> None:
        """Commit just the validated changelog and restore it if the commit fails."""
        content = updated.encode("utf-8")
        replace_project_bytes(path, content)
        added_to_index = False
        try:
            if original is None:
                self.git("add", "--intent-to-add", "--", path.name, check=True)
                added_to_index = True
            self.git("commit", "--only", "-m", f"Release {version}", "--", path.name, check=True)
        except subprocess.CalledProcessError:
            if (
                self.git("rev-parse", "HEAD", check=True).strip() == base
                and path.exists()
                and path.read_bytes() == content
            ):
                if original is None:
                    if added_to_index:
                        self.git("reset", "-q", "--", path.name, check=True)
                    path.unlink()
                else:
                    replace_project_bytes(path, original)
            raise

    def _get_release_prompt(self, changelog_content: str) -> str:
        prompt = self.load_prompt("release_prompt.md")
        tasklist_path = self.repo_dir / self.tasklist
        if tasklist_path.exists():
            content = read_project_text(tasklist_path)
            completed_lines = [
                line for line in content.splitlines() if line.strip().startswith("- [x]")
            ]
            completed_tasks = "\n".join(completed_lines) or "(no completed tasks)"
        else:
            # MCP provider or missing file: use git log since last tag.
            last_tag = self.git("describe", "--tags", "--abbrev=0").strip()
            log_range = [f"{last_tag}..HEAD"] if last_tag else ["-n", "20", "HEAD"]
            completed_tasks = (
                self.git("log", "--oneline", *log_range).strip() or "(no recent commits)"
            )
        return prompt.replace("{{COMPLETED_TASKS}}", completed_tasks).replace(
            "{{CHANGELOG_CONTENT}}", changelog_content
        )

    def run_sre_diagnose(self) -> dict:
        """Diagnose and mitigate an incident based on alerts."""
        progress("SRE: Diagnosing incident...")
        alerts_path = self.repo_dir / "alerts.json"
        alerts_json = alerts_path.read_text() if alerts_path.exists() else "[]"

        infra_path = self.repo_dir / "docs/maintainer/infrastructure/manifest.md"
        # Backward-compatible fallback for older repos.
        if not infra_path.exists():
            legacy_path = self.repo_dir / "docs/infrastructure/manifest.md"
            infra_path = legacy_path if legacy_path.exists() else infra_path
        infra_manifest = infra_path.read_text() if infra_path.exists() else "N/A"

        prompt = self.load_prompt("sre_prompt.md")
        prompt = prompt.replace("{{ALERTS_JSON}}", alerts_json)
        prompt = prompt.replace("{{INFRA_MANIFEST}}", infra_manifest)

        output = self.run_agent(prompt, role="sre")
        return {"mitigation_plan": output}

    def _validate_task(self, task_metadata: dict) -> dict:
        # Delegates to OuterLoopManager (syncs constraints first)
        self._outer_loop_manager.task_constraints = self.task_constraints
        return self._outer_loop_manager._validate_task(task_metadata)

    def _validate_generated_tasks(
        self,
        old_content: str,
        new_content: str,
        *,
        new_task_ids: list[str] | None = None,
    ) -> dict:
        # Delegates to OuterLoopManager (syncs constraints first)
        self._outer_loop_manager.task_constraints = self.task_constraints
        return self._outer_loop_manager._validate_generated_tasks(
            old_content, new_content, new_task_ids=new_task_ids
        )

    def _run_plan_agent(self, prompt: str, *, role: str, **kwargs: Any) -> str:
        """Give each planning turn a disposable source snapshot and no write tools."""
        with tempfile.TemporaryDirectory(prefix="millstone-plan-") as directory:
            snapshot = Path(directory)
            tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=self.repo_dir)
            for name in os.fsdecode(tracked).split("\0"):
                if not name:
                    continue
                source = self.repo_dir / name
                if not source.is_file() or source.resolve() != source.absolute():
                    continue
                target = snapshot / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            subprocess.run(["git", "init", "--quiet"], cwd=snapshot, check=True)
            return self.run_agent(prompt, role=role, cwd=snapshot, read_only=True, **kwargs)

    def run_plan(self, design_path: str, *, draft_id: str | None = None) -> dict:
        # Delegates to OuterLoopManager
        self._capability_gate.assert_permitted(CapabilityTier.C1_LOCAL_WRITE)
        live = self._outer_loop_manager.tasklist_provider
        draft = None
        if isinstance(live, FileTasklistProvider) and not live.path.exists():
            return {
                "success": False,
                "tasks_added": 0,
                "error": f"Tasklist file not found: {live.path}",
            }
        if isinstance(live, (TkTasklistProvider, FileTasklistProvider)):
            for cli_name in (self._cli_builder, self._cli_reviewer):
                if cli_name not in {"codex", "antigravity", "claude"}:
                    raise ConfigurationError(f"Read-only planning unsupported by {cli_name}")
            if draft_id is None:
                draft = PlanDraft.create(self.work_dir, live)
            else:
                if not re.fullmatch("[0-9a-f]{32}", draft_id):
                    raise ValueError("Invalid plan draft ID")
                draft = PlanDraft(self.work_dir / "plans" / draft_id, live)
        agent = self._run_plan_agent if draft else self.run_agent
        result = self._outer_loop_manager.run_plan(
            draft=draft,
            design_path=design_path,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=lambda p, schema_work_dir=None, **k: agent(p, role="author", **k),
            reviewer_callback=lambda p, schema_work_dir=None, **k: agent(p, role="reviewer", **k),
            log_callback=self.log,
            task_constraints=self.task_constraints,
        )

        if draft and draft_id is None and result.get("success") and not self.approve_plans:
            draft.publish(result["draft_digest"], result["approved_task_ids"])
            result["staged"] = False
        return result

    def _persist_pending_mcp_syncs(self, pending_syncs: list[dict]) -> None:
        """Write updated pending_mcp_syncs back to state.json.

        Called after each successful MCP write during sync so that
        ``last_synced_index`` is durably persisted for retry recovery.
        """
        state_file = self._get_state_file_path()
        state: dict = {}
        if state_file.exists():
            with contextlib.suppress(json.JSONDecodeError, OSError):
                state = json.loads(state_file.read_text())
        outer = state.get("outer_loop", {})
        checkpoint = outer.get("pipeline_checkpoint")
        if checkpoint:
            checkpoint["pending_mcp_syncs"] = pending_syncs
        else:
            outer["pending_mcp_syncs"] = pending_syncs
        state["outer_loop"] = outer
        replace_project_bytes(state_file, json.dumps(state, indent=2).encode())

    def _clear_pending_mcp_syncs(self) -> None:
        """Remove pending_mcp_syncs from state.json after successful sync."""
        state_file = self._get_state_file_path()
        if not state_file.exists():
            return
        state: dict = {}
        with contextlib.suppress(json.JSONDecodeError, OSError):
            state = json.loads(state_file.read_text())
        outer = state.get("outer_loop", {})
        outer.pop("pending_mcp_syncs", None)
        state["outer_loop"] = outer
        replace_project_bytes(state_file, json.dumps(state, indent=2).encode())

    def _sync_pending_mcp_writes(self, pending_syncs: list[dict]) -> None:
        """Process pending MCP syncs from a previous run's staging files.

        Reads each staging file via the appropriate file provider and writes
        the content to the corresponding MCP provider.  After successful sync,
        archives the staging file to ``<path>.synced``.

        Args:
            pending_syncs: List of pending sync entries from state.json.
        """
        from millstone.artifact_providers.file import FileOpportunityProvider
        from millstone.artifact_providers.mcp import MCPOpportunityProvider

        for entry in pending_syncs:
            sync_type = entry.get("type")
            staging_file = entry.get("staging_file")
            if not sync_type or not staging_file:
                continue

            staging_path = Path(staging_file)
            if not staging_path.is_absolute():
                staging_path = self.repo_dir / staging_file
            if not staging_path.exists():
                tracked = entry.get("approved_task_ids")
                if (
                    tracked
                    and set(tracked).issubset(entry.get("task_id_map", {}))
                    and Path(f"{staging_path}.synced").exists()
                ):
                    continue  # Saved canonical IDs survived a halt after the archive step.
                raise FileNotFoundError(
                    f"Staging file not found: {staging_path}. "
                    "Cannot sync pending MCP writes. The file may have been "
                    "manually deleted — check .millstone/state.json and clear "
                    "pending_mcp_syncs if the sync is no longer needed."
                )

            if sync_type == "local_tasks":
                live = self._outer_loop_manager.tasklist_provider
                if (
                    not isinstance(live, (FileTasklistProvider, TkTasklistProvider))
                    or staging_path.resolve().parent != (self.work_dir / "plans").resolve()
                ):
                    raise ValueError("Local planning provider or staging location changed")
                draft = PlanDraft(staging_path, live)
                ids = entry["approved_task_ids"]
                try:
                    draft.publish(entry["draft_digest"], ids)
                except (ValueError, OSError) as exc:
                    raise PreflightError(f"Cannot publish approved tasks: {exc}") from exc
                entry["task_id_map"] = {key: key for key in ids}
                progress(f"Published {len(ids)} approved tasks.")
                continue

            # Stale sync warning (>24h)
            created_at = entry.get("created_at", "")
            if created_at:
                try:
                    created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                    age_hours = (datetime.now(timezone.utc) - created_dt).total_seconds() / 3600
                    if age_hours > 24:
                        print(
                            f"[staging] WARNING: pending MCP sync for {sync_type} is "
                            f"{age_hours:.0f}h old — this may indicate an abandoned run. "
                            "Proceeding with sync."
                        )
                except (ValueError, TypeError):
                    pass

            if sync_type == "opportunities":
                opp_provider = self._outer_loop_manager.opportunity_provider
                if not isinstance(opp_provider, MCPOpportunityProvider):
                    print("[staging] Skipping sync: opportunity provider is not MCP-backed")
                    continue

                progress(f"[staging] Syncing pending MCP write: {sync_type} from {staging_file}")

                # Inject agent callback for MCP writes during sync
                opp_provider.set_agent_callback(
                    lambda p, **k: self.run_agent(p, role="analyzer", **k)
                )

                file_prov = FileOpportunityProvider(staging_path)
                opportunities = file_prov.list_opportunities()
                if not opportunities and staging_path.stat().st_size > 0:
                    raise ValueError(
                        f"Staging file {staging_path} has content but parsed to "
                        "zero opportunities. The file may be corrupt — inspect "
                        "it manually and clear pending_mcp_syncs from "
                        ".millstone/state.json when resolved."
                    )
                last_synced = entry.get("last_synced_index", 0)
                synced_count = 0

                for i, opp in enumerate(opportunities):
                    if i < last_synced:
                        continue
                    opp_provider.write_opportunity(opp)
                    synced_count += 1
                    # Persist progress after each successful write so that a
                    # mid-sync failure can resume without replaying items.
                    entry["last_synced_index"] = i + 1
                    self._persist_pending_mcp_syncs(pending_syncs)

                # Archive the staging file
                archived_path = Path(str(staging_path) + ".synced")
                staging_path.rename(archived_path)
                # Clear pending syncs from state now that sync is complete
                self._clear_pending_mcp_syncs()
                progress(
                    f"[staging] Sync complete: {synced_count} item(s) written to MCP; "
                    f"staging file archived to {archived_path}"
                )
            elif sync_type == "designs":
                from millstone.artifact_providers.file import FileDesignProvider
                from millstone.artifact_providers.mcp import MCPDesignProvider

                design_provider = self._outer_loop_manager.design_provider
                if not isinstance(design_provider, MCPDesignProvider):
                    print("[staging] Skipping sync: design provider is not MCP-backed")
                    continue

                progress(f"[staging] Syncing pending MCP write: {sync_type} from {staging_file}")

                # Inject agent callback for MCP writes during sync
                design_provider.set_agent_callback(
                    lambda p, **k: self.run_agent(p, role="author", **k)
                )

                file_design_prov = FileDesignProvider(staging_path)
                designs = file_design_prov.list_designs()
                if not designs and staging_path.stat().st_size > 0:
                    raise ValueError(
                        f"Staging file {staging_path} has content but parsed to "
                        "zero designs. The file may be corrupt — inspect it "
                        "manually and clear pending_mcp_syncs from "
                        ".millstone/state.json when resolved."
                    )
                last_synced = entry.get("last_synced_index", 0)
                synced_count = 0

                for i, design in enumerate(designs):
                    if i < last_synced:
                        continue
                    design_provider.write_design(design)
                    synced_count += 1
                    entry["last_synced_index"] = i + 1
                    self._persist_pending_mcp_syncs(pending_syncs)

                # Archive the staging directory
                archived_path = Path(str(staging_path) + ".synced")
                staging_path.rename(archived_path)
                self._clear_pending_mcp_syncs()
                progress(
                    f"[staging] Sync complete: {synced_count} design(s) written to MCP; "
                    f"staging directory archived to {archived_path}"
                )
            elif sync_type == "tasks":
                from millstone.artifact_providers.mcp import MCPTasklistProvider

                task_provider = self._outer_loop_manager.tasklist_provider
                if not isinstance(task_provider, MCPTasklistProvider):
                    print("[staging] Skipping sync: tasklist provider is not MCP-backed")
                    continue

                progress(f"[staging] Syncing pending MCP write: {sync_type} from {staging_file}")

                # Inject agent callback for MCP writes during sync
                task_provider.set_agent_callback(
                    lambda p, **k: self.run_agent(p, role="author", **k)
                )

                file_task_prov = FileTasklistProvider(staging_path)
                tasks = file_task_prov.list_tasks()
                if not tasks and staging_path.stat().st_size > 0:
                    raise ValueError(
                        f"Staging file {staging_path} has content but parsed to "
                        "zero tasks. The file may be corrupt — inspect it "
                        "manually and clear pending_mcp_syncs from "
                        ".millstone/state.json when resolved."
                    )
                last_synced = entry.get("last_synced_index", 0)
                synced_count = 0

                for i, task in enumerate(tasks):
                    if i < last_synced:
                        continue
                    approved_ids = entry.get("approved_task_ids")
                    if approved_ids is None:
                        task_provider.append_tasks([task])
                    elif task.task_id in approved_ids:
                        local_id = task.task_id
                        task_provider.append_tasks([task], staging_reference=staging_path.stem)
                        entry.setdefault("task_id_map", {})[local_id] = task.task_id
                    synced_count += 1
                    entry["last_synced_index"] = i + 1
                    self._persist_pending_mcp_syncs(pending_syncs)

                # Archive the staging file
                archived_path = Path(str(staging_path) + ".synced")
                staging_path.rename(archived_path)
                self._clear_pending_mcp_syncs()
                progress(
                    f"[staging] Sync complete: {synced_count} task(s) written to MCP; "
                    f"staging file archived to {archived_path}"
                )
            else:
                print(f"[staging] Skipping unknown sync type: {sync_type}")

    def _resume_from_stage(
        self, stage: str, outer: dict, *, enforce_gates: bool = True
    ) -> int | None:
        """Resume outer-loop from a checkpoint stage.

        If the checkpoint contains a ``pipeline_checkpoint`` key, delegates
        to the pipeline executor for resume.  Otherwise falls through to the
        legacy stage-based resume path.

        Args:
            stage: The checkpoint stage name (e.g. "analyze_complete").
            outer: The outer_loop section from state.json.
            enforce_gates: When True, approval gates (approve_designs,
                approve_plans) are respected and may halt the resume.
                When False (e.g. --continue), gates are skipped since the
                user explicitly approved by re-running.

        Returns an exit code if the stage was handled (including halting at a
        gate), or None if the stage is unknown and the caller should fall
        through to a full cycle.
        """
        progress(f"Resuming cycle from checkpoint: {stage}")

        # Pipeline-based resume: if checkpoint contains pipeline_checkpoint,
        # delegate to the pipeline executor.
        pipeline_cp = outer.get("pipeline_checkpoint")
        if pipeline_cp:
            from millstone.loops.pipeline.cli import build_resume_pipeline
            from millstone.loops.pipeline.executor import (
                PipelineCheckpoint,
                PipelineExecutor,
            )

            checkpoint = PipelineCheckpoint.from_dict(pipeline_cp)
            resume_config = {
                "approve_opportunities": self.approve_opportunities,
                "approve_designs": self.approve_designs,
                "approve_plans": self.approve_plans,
                "no_approve": self.no_approve,
                "review_designs": self.review_designs,
            }
            pipeline = build_resume_pipeline(checkpoint, self, resume_config)
            # Resuming approves only the stage already shown to the operator.
            executor = PipelineExecutor(pipeline, self, enforce_gates=True)
            # The execute stage re-enters run(). This invocation has already
            # loaded the pipeline checkpoint, so the inner loop must not replay it.
            was_continuing = self.continue_run
            self.continue_run = False
            try:
                result = executor.run(resume_from=checkpoint)
            finally:
                self.continue_run = was_continuing
            saved = self.load_state() if result == 0 and not enforce_gates else None
            saved_stage = ((saved or {}).get("outer_loop") or {}).get("stage")
            if (
                result == 0
                and not enforce_gates
                and saved_stage in (None, stage)
                and not (saved or {}).get("approved_task_ids")
            ):
                self.clear_state()
            return result

        # Legacy stage-based resume path
        if stage == "analyze_complete":
            design_result = self.run_design(opportunity=outer.get("opportunity", ""))
            if not design_result.get("success"):
                return 1
            design_ref = design_result.get("design_file") or design_result.get("design_id") or ""
            # Respect approve_designs gate when enforcement is active
            if enforce_gates and self.approve_designs:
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
                # Build pending syncs for design if staged
                pending_syncs: list[dict] = []
                if design_result.get("staged"):
                    pending_syncs.append(
                        {
                            "type": "designs",
                            "staging_file": design_result["staging_file"],
                            "last_synced_index": 0,
                            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    )
                self.save_outer_loop_checkpoint(
                    "design_complete",
                    design_path=design_ref,
                    opportunity=outer.get("opportunity", ""),
                    pending_mcp_syncs=pending_syncs if pending_syncs else None,
                )
                return 0
            # No gate — continue to plan
            plan_result = self.run_plan(design_path=design_ref)
            if not plan_result.get("success"):
                return 1
            # Respect approve_plans gate when enforcement is active
            if (enforce_gates or plan_result.get("draft_digest")) and self.approve_plans:
                progress("")
                progress("=" * 60)
                progress("APPROVAL GATE: Review proposed tasks before publication")
                progress("=" * 60)
                progress("")
                progress("After reviewing the proposed tasks, run millstone --continue.")
                progress("")
                progress("Or run with --no-approve for fully autonomous operation.")
                plan_pending_syncs: list[dict] = []
                if plan_result.get("staged"):
                    plan_pending_syncs.append(pending_publication(plan_result))
                self.save_outer_loop_checkpoint(
                    "plan_complete",
                    design_path=design_ref,
                    tasks_created=plan_result.get("tasks_added", 0),
                    pending_mcp_syncs=plan_pending_syncs if plan_pending_syncs else None,
                )
                return 0
            self.clear_state()
            return self.run()

        elif stage == "design_complete":
            plan_result = self.run_plan(design_path=outer.get("design_path", ""))
            if not plan_result.get("success"):
                return 1
            # Respect approve_plans gate when enforcement is active
            if (enforce_gates or plan_result.get("draft_digest")) and self.approve_plans:
                progress("")
                progress("=" * 60)
                progress("APPROVAL GATE: Review proposed tasks before publication")
                progress("=" * 60)
                progress("")
                progress("After reviewing the proposed tasks, run millstone --continue.")
                progress("")
                progress("Or run with --no-approve for fully autonomous operation.")
                design_plan_pending_syncs: list[dict] = []
                if plan_result.get("staged"):
                    design_plan_pending_syncs.append(pending_publication(plan_result))
                self.save_outer_loop_checkpoint(
                    "plan_complete",
                    design_path=outer.get("design_path", ""),
                    tasks_created=plan_result.get("tasks_added", 0),
                    pending_mcp_syncs=design_plan_pending_syncs
                    if design_plan_pending_syncs
                    else None,
                )
                return 0
            self.clear_state()
            return self.run()

        elif stage == "plan_complete":
            self.clear_state()
            for entry in outer.get("pending_mcp_syncs") or []:
                if entry.get("type") == "local_tasks":
                    return self.run_approved_plan(entry["approved_task_ids"])
            return self.run()

        else:
            progress(f"Warning: unknown outer_loop stage '{stage}', running full cycle.")
            return None

    def run_cycle(self) -> int:
        # Process any pending MCP syncs from a previous halted run.
        # When syncs exist, resume from the saved outer-loop stage
        # (e.g. analyze_complete → design → plan → execute) instead of
        # restarting the full cycle — the analysis output has already been
        # produced and just needed to be flushed to MCP.
        state = self.load_state()
        if state:
            outer = state.get("outer_loop") or {}
            pending_syncs = outer.get("pending_mcp_syncs")
            if pending_syncs:
                self._sync_pending_mcp_writes(pending_syncs)
                # Resume from the checkpoint stage after syncing,
                # respecting downstream approval gates.
                stage = outer.get("stage")
                if stage:
                    result = self._resume_from_stage(stage, outer)
                    if result is not None:
                        return result
        # No pending syncs or no checkpoint — run full cycle from scratch.
        self._capability_gate.assert_permitted(CapabilityTier.C1_LOCAL_WRITE)
        return self._outer_loop_manager.run_cycle(
            has_remaining_tasks_callback=self.has_remaining_tasks,
            run_callback=self.run,
            run_analyze_callback=self.run_analyze,
            run_design_callback=self.run_design,
            review_design_callback=self.review_design,
            run_plan_callback=self.run_plan,
            run_eval_callback=self.run_eval,
            eval_on_commit=self.eval_on_commit,
            log_callback=self.log,
            save_checkpoint_callback=self.save_outer_loop_checkpoint,
        )

    def get_tasklist_prompt(self) -> str:
        """Generate prompt for tasklist-based task execution.

        If the current task is part of a group and there is accumulated context
        from previous tasks in that group, it is appended to the prompt.

        If the task has a context file annotation (<!-- context: path -->), the
        content of that file is also appended to the prompt.
        """
        task = self._task_for_prompt()
        prompt = self.load_prompt("tasklist_prompt.md")
        prompt = prompt.replace("{{WORKING_DIRECTORY}}", str(self.repo_dir))
        placeholders = self._outer_loop_manager.tasklist_provider.get_prompt_placeholders()
        if self.no_tasklist_edits or self._tasklist_fix_enabled():
            placeholders["TASKLIST_COMPLETE_INSTRUCTIONS"] = (
                "Leave the tasklist unchanged. Millstone handles tasklist updates."
            )
        prompt = self._apply_provider_placeholders(prompt, placeholders)
        # Backward-compat: custom --prompts-dir templates may still use {{TASKLIST_PATH}}
        prompt = prompt.replace("{{TASKLIST_PATH}}", self.tasklist)

        # Retain the criteria token for custom templates.
        acceptance_criteria = self._task_acceptance_criteria(task)
        if acceptance_criteria:
            criteria_lines = "\n".join(f"- {c}" for c in acceptance_criteria)
            criteria_blurb = f"\nYour implementation must satisfy:\n{criteria_lines}\n"
        else:
            criteria_blurb = ""
        prompt = prompt.replace("{{ACCEPTANCE_CRITERIA}}", criteria_blurb)

        # Append group context if available
        group_context = self.get_group_context()
        if group_context:
            prompt += "\n\n---\n\n## Group Context\n\n"
            prompt += f"This task is part of the **{self.current_task_group}** group. "
            prompt += "Below is context from previously completed tasks in this group. "
            prompt += "Use this to understand patterns, decisions, and approaches established earlier.\n\n"
            prompt += group_context

        # Append task-specific context file if specified
        context_file_content = self.get_task_context_file_content()
        if context_file_content:
            context_file_path = self.extract_current_task_context_file()
            prompt += "\n\n---\n\n## Task Context\n\n"
            prompt += f"The following context has been provided for this task from `{context_file_path}`:\n\n"
            prompt += context_file_content

        tasklist_fix_notes = self._tasklist_fix_scope_notes()
        if tasklist_fix_notes:
            prompt += f"\n\n---\n\n{tasklist_fix_notes}"

        return self._with_pinned_task(prompt, task)

    def get_review_prompt(
        self,
        builder_output: str = "",
        git_diff: str | None = None,
        task_repair: TasklistItem | None = None,
        sanity_flags: str | None = None,
        review_base: str | None = None,
    ) -> str:
        """Generate prompt for review."""
        task = self._task_for_prompt()
        prompt = self.load_prompt("review_prompt.md")
        prompt = prompt.replace("{{WORKING_DIRECTORY}}", str(self.repo_dir))
        # Backward-compat: custom --prompts-dir templates may still contain the
        # literal default path instead of a provider token.  Rewrite before
        # injecting dynamic content so we never mutate diff/author payloads.
        prompt = prompt.replace(".millstone/tasklist.md", self.tasklist)
        prompt = self._apply_provider_placeholders(
            prompt,
            self._outer_loop_manager.tasklist_provider.get_prompt_placeholders(),
        )
        # Retain the criteria token for custom templates.
        acceptance_criteria = self._task_acceptance_criteria(task)
        if acceptance_criteria:
            criteria_lines = "\n".join(f"- {c}" for c in acceptance_criteria)
            criteria_blurb = f"Verify each criterion is met:\n{criteria_lines}\n\n"
        else:
            criteria_blurb = ""
        prompt = prompt.replace("{{ACCEPTANCE_CRITERIA}}", criteria_blurb)
        # Inject sanity check flags if present
        sanity_blurb = ""
        if sanity_flags:
            sanity_blurb = (
                "\n\n---\n\n## Automated Sanity Check Flags\n\n"
                "The automated pre-review sanity check flagged the following concerns. "
                "Evaluate these flags as part of your review — they may be false positives:\n\n"
                f"{sanity_flags}\n"
            )
        if "{{SANITY_FLAGS}}" not in prompt and sanity_blurb:
            prompt += sanity_blurb
        snapshot = ""
        if review_base:
            diff_digest = sha256((git_diff or "").encode("utf-8")).hexdigest()
            snapshot = f"Review base {review_base}. Candidate diff SHA-256 {diff_digest}."
        inputs = {
            "{{GIT_DIFF}}": git_diff or "",
            "{{AUTHOR_OUTPUT}}": builder_output,
            "{{ACCEPTANCE_CRITERIA}}": criteria_blurb,
            "{{SANITY_FLAGS}}": sanity_blurb,
            "{{REVIEW_SNAPSHOT}}": snapshot,
        }
        prompt = re.sub(r"\{\{[A-Z_]+\}\}", lambda match: inputs.get(match[0], match[0]), prompt)
        if self._tasklist_fix_enabled():
            prompt += "\n\n---\n\n## Tasklist Repair Review\n\n"
            prompt += (
                "Tasklist repair mode is active for the selected task in the active tasklist "
                "provider. Review the selected task's "
                "proposed repaired task together with the code changes. Do not approve edits to any other task.\n"
            )
            if task_repair is not None:
                prompt += "\nProposed repaired task:\n\n"
                prompt += f"```text\n{self._render_task_item(task_repair)}\n```\n"
                prompt += (
                    "If you approve, this exact repaired-task proposal will be applied through "
                    "the tasklist provider after review.\n"
                )
            if (
                self._task_impossible_decision
                and self._task_impossible_decision.impossible_condition
            ):
                prompt += "\nReviewer-confirmed impossible condition:\n\n"
                prompt += f"{self._task_impossible_decision.impossible_condition}\n"
            if (
                self._task_impossible_decision
                and self._task_impossible_decision.tasklist_fix_recommendation
            ):
                prompt += "\nReviewer-recommended tasklist fix:\n\n"
                prompt += f"{self._task_impossible_decision.tasklist_fix_recommendation}\n"
        return self._with_pinned_task(prompt, task)

    def get_compact_prompt(self) -> str:
        """Generate prompt for tasklist compaction."""
        prompt = self.load_prompt("compact_tasklist.md")
        prompt = self._apply_provider_placeholders(
            prompt,
            self._outer_loop_manager.tasklist_provider.get_prompt_placeholders(),
        )
        return prompt

    def get_research_prompt(self) -> str:
        """Generate prompt for research/analysis mode.

        Uses research_prompt.md template with the task description.
        Research mode is for exploration tasks that don't produce code changes.
        """
        task_description = self.task if self.task else self.extract_current_task_title()
        return self.load_prompt("research_prompt.md").replace("{{TASK}}", task_description)

    def sanity_check_impl(self, agent_output: str, git_status: str, git_diff: str) -> str | None:
        # Delegates to InnerLoopManager.  Returns flag reason or None.
        return self._inner_loop_manager.sanity_check_impl(
            agent_output=agent_output,
            git_status=git_status,
            git_diff=git_diff,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=self.run_agent,
            pinned_task_context=self._with_pinned_task("", self._task_for_prompt()),
        )

    def sanity_check_review(self, review_output: str) -> str | None:
        # Delegates to InnerLoopManager.  Returns flag reason or None.
        return self._inner_loop_manager.sanity_check_review(
            review_output=review_output,
            load_prompt_callback=self.load_prompt,
            run_agent_callback=self.run_agent,
        )

    def mechanical_checks(self) -> bool:
        # Delegates to InnerLoopManager (manages skip_mechanical_checks state)
        passed, skip_consumed = self._inner_loop_manager.mechanical_checks(
            loc_baseline_ref=self.loc_baseline_ref,
            skip_mechanical_checks=self._skip_mechanical_checks,
            no_tasklist_edits=self.no_tasklist_edits,
            tasklist_path=None if (self.task and not self.no_tasklist_edits) else self.tasklist,
            tasklist_baseline=self._tasklist_baseline,
            log_callback=self.log,
            save_state_callback=self.save_state,
            git_callback=self.git,
            selected_task_id=self._current_task_id,
        )
        if skip_consumed:
            self._skip_mechanical_checks = False
        return passed

    def _log_policy_violation(self, violation_type: str, message: str) -> None:
        # Delegates to InnerLoopManager
        self._inner_loop_manager._log_policy_violation(
            violation_type=violation_type,
            message=message,
            log_callback=self.log,
        )

    def _analyze_task_complexity(self, task_text: str) -> dict:
        """Analyze task complexity using the analyzer agent.

        Returns:
            Dict with 'complexity' (simple/medium/complex) and 'reasoning'.
        """
        # Check if enabled (skip if disabled to save tokens/time)
        if not self.config.get("model_selection", {}).get("enabled", False):
            return {}

        progress(f"{self._task_prefix()} Analyzing task complexity...")

        # Extract referenced files
        file_refs = self._extract_file_refs(task_text)

        # Get context file content if available
        context_content = self.get_task_context_file_content()

        # Prepare files section
        files_info = []
        if file_refs:
            files_info.append(f"Referenced files: {', '.join(file_refs)}")
        if context_content:
            context_path = self.extract_current_task_context_file()
            files_info.append(f"Context file ({context_path}):\n{context_content[:2000]}...")

        files_str = "\n\n".join(files_info) if files_info else "No specific files referenced."

        prompt = (
            self.load_prompt("complexity_prompt.md")
            .replace("{{TASK}}", task_text)
            .replace("{{FILES}}", files_str)
        )

        # Run analyzer
        response = self.run_agent(prompt, role="analyzer", output_schema="complexity_analysis")

        # Parse JSON
        result = {"complexity": "medium", "reasoning": "Failed to parse response"}
        try:
            import re

            # Use non-greedy match to find the first valid JSON object
            json_match = re.search(r"\{[\s\S]*?\}", response)
            if json_match:
                parsed = json.loads(json_match.group(0))
                if "complexity" in parsed:
                    result = parsed
        except Exception as e:
            self.log("complexity_analysis_failed", error=str(e), response=response)

        self.log("task_complexity_analysis", **result)
        progress(
            f"{self._task_prefix()} Task Complexity: {result.get('complexity', 'unknown').upper()}"
        )
        return result

    def _build_scoped_feedback_prompt(self, feedback: str) -> str:
        """Return follow-up builder instructions that preserve single-task scope."""
        prompt = self.get_task_prompt() if self.task else self.get_tasklist_prompt()
        return (
            f"{prompt}\n\n## Review Feedback\n\n"
            "This feedback describes an earlier candidate. Before editing, check each finding "
            "against the current checkout. Fix findings that still apply to the pinned task and "
            "preserve intervening changes. Check the final patch against the current base. If a "
            "finding is already resolved or its suggested fix conflicts with the current base, "
            f"report what you observed.\n\n{feedback}"
        )

    def _task_impossible_feedback(self, decision: ReviewDecision) -> str:
        parts = [
            "Reviewer agreed the selected task is impossible as written.",
        ]
        if decision.impossible_condition:
            parts.extend(["", "Impossible condition:", decision.impossible_condition])
        if decision.tasklist_fix_recommendation:
            parts.extend(["", "Required tasklist repair:", decision.tasklist_fix_recommendation])
        if decision.review:
            parts.extend(["", "Reviewer notes:", decision.review])
        return "\n".join(parts)

    def run_single_task(self) -> bool:
        """Run a single task through the build-review cycle.

        Returns:
            True if task was approved and committed, False otherwise.
        """
        self._capability_gate.assert_permitted(CapabilityTier.C1_LOCAL_WRITE)

        # Reset per-task state
        self.cycle = 0
        if self.session_mode == "new_each_task":
            self.builder_session_id = None
            self.reviewer_session_id = None

        # Initialize tracking
        self._task_start_time = datetime.now()
        self._task_tokens_in = 0
        self._task_tokens_out = 0
        self._task_review_cycles = 0
        self._task_review_duration_ms = 0
        self._task_findings_count = 0
        self._task_findings_by_severity = {
            "critical": 0,
            "high": 0,
            "medium": 0,
            "low": 0,
            "nit": 0,
        }
        self._task_previous_diff = None
        self._selected_task_item = None
        self._tasklist_fix_scope_active = False
        self._task_impossible_decision = None
        self._selected_task_line = None
        self._selected_task_title = None
        self._selected_task_context_file = None

        # Pin identity and task metadata together before invoking either role.
        resume_state = self._resumed_task_state or {}
        self._resumed_task_state = None
        review_feedback = resume_state.get("review_feedback")
        restored_task_state = (
            resume_state
            if not self.task and (review_feedback is None or resume_state.get("selected_task_item"))
            else None
        )
        provider = self._outer_loop_manager.tasklist_provider

        if self.task:
            self.current_task_title = self.task[:50] + "..." if len(self.task) > 50 else self.task
            task_text = self.task
            metadata = self._tasklist_manager._parse_task_metadata(task_text)
            self._current_task_id = metadata.get("task_id") or (
                re.sub(r"[^a-z0-9]+", "-", task_text.lower()).strip("-")[:30] or None
            )
            self.apply_risk_settings(metadata.get("risk"))
            self.current_task_group = None
            self._selected_task_line = task_text
            self._selected_task_context_file = metadata.get("context_file")
        elif restored_task_state:
            self.current_task_title = restored_task_state.get("selected_task_title") or "task"
            task_text = restored_task_state.get("current_task_text") or self.current_task_title
            self._current_task_id = restored_task_state.get("current_task_id")
            self.apply_risk_settings(restored_task_state.get("current_task_risk"))
            self.current_task_group = restored_task_state.get("current_task_group")
            self._selected_task_line = restored_task_state.get("selected_task_line") or task_text
            self._selected_task_item = self._deserialize_task_item(
                restored_task_state.get("selected_task_item")
            )
        else:
            selected = self._next_ready_task()
            if selected is None:
                progress("No task remained available to pin.")
                return False
            self._selected_task_item = selected
            self._current_task_id = selected.task_id
            self.current_task_title = selected.title or "task"
            task_text = self.current_task_title
            self.apply_risk_settings(selected.risk)
            self.current_task_group = None
            self._selected_task_line = selected.title
            if isinstance(provider, FileTasklistProvider):
                self.current_task_group = self._tasklist_manager.extract_current_task_group(
                    task_id=selected.task_id
                )
                if selected.raw:
                    self._selected_task_line = f"- [ ] {selected.raw.splitlines()[0]}"

        if not self.task and self._current_task_id in self._operator_blocked_ids():
            return False
        self._selected_task_title = self.current_task_title
        self._current_task_text = task_text
        pinned = self._get_selected_task_item()
        if not self.task and pinned:
            # Old checkpoints also cached inline Context prose as a path. Re-derive
            # the explicit annotation from the pinned record, never the live queue.
            self._selected_task_context_file = self._tasklist_manager.context_path(pinned.raw or "")

        if review_feedback is not None:
            live_task = self._selected_task_item
            if not self.task and self._current_task_id:
                live_task = None
                try:
                    ready = getattr(provider, "list_ready_tasks", None)
                    if callable(ready):
                        live_task = next(
                            (item for item in ready() if item.task_id == self._current_task_id),
                            None,
                        )
                    else:
                        live_task = provider.get_task(self._current_task_id)
                except Exception as exc:
                    self.log(
                        "saved_task_lookup_failed", task_id=self._current_task_id, error=str(exc)
                    )
            if (
                resume_state.get("review_direct_task", False) != bool(self.task)
                or resume_state.get("current_task_id") != self._current_task_id
                or resume_state.get("current_task_text") != task_text
                or resume_state.get("selected_task_item") != self._serialize_task_item(live_task)
            ):
                progress("The task awaiting review revisions no longer matches the pinned task.")
                return False

        impossible_review = resume_state.get("task_impossible_review")
        if impossible_review is not None:
            if not self._tasklist_fix_allowed():
                progress(
                    "The selected task requires repair. Resume with: "
                    "millstone --continue --allow-tasklist-fix"
                )
                return False
            decision = parse_review_decision(json.dumps(impossible_review))
            if decision is None or decision.status != ReviewStatus.TASK_IMPOSSIBLE:
                progress("The saved task repair checkpoint is invalid.")
                return False
            self._task_impossible_decision = decision
            self._tasklist_fix_scope_active = True

        tasklist_provider = self._outer_loop_manager.tasklist_provider
        pending_file_task = None
        if (
            not self.task
            and isinstance(tasklist_provider, FileTasklistProvider)
            and self._selected_task_item is not None
            and self._selected_task_item.status == TaskStatus.todo
        ):
            pending_file_task = (tasklist_provider, self._selected_task_item.task_id)

        # Worker mode: when --shared-state-dir is set, emit result.json + heartbeats
        # for the worktree control plane to consume.
        worker_task_id: str | None = None
        worker_state = None
        worker_hb_stop = None
        worker_started_at = time.time()
        if self.shared_state_dir:
            import threading

            from millstone.runtime.parallel_state import ParallelState

            worker_state = ParallelState(Path(self.shared_state_dir), state_lock=_NoopLock())
            meta = self._tasklist_manager._parse_task_metadata(task_text)
            task_id_value = meta.get("task_id")
            if isinstance(task_id_value, str) and task_id_value:
                worker_task_id = task_id_value
            else:
                worker_task_id = self._tasklist_manager.generate_task_id(task_text)

            worker_hb_stop = threading.Event()

            def _hb_loop() -> None:
                while not worker_hb_stop.is_set():
                    try:
                        worker_state.write_heartbeat(worker_task_id)
                    except Exception as exc:
                        logging.debug(
                            "Worker heartbeat write failed for task_id=%s: %s",
                            worker_task_id,
                            exc,
                        )
                    worker_hb_stop.wait(self.parallel_heartbeat_interval)

            try:
                worker_state.write_heartbeat(worker_task_id)
            except Exception as exc:
                logging.debug(
                    "Worker heartbeat write failed for task_id=%s: %s",
                    worker_task_id,
                    exc,
                )

            threading.Thread(target=_hb_loop, daemon=True).start()

        def _worker_finish(
            status: str, review_summary: str | None = None, error: str | None = None
        ) -> None:
            if worker_hb_stop is not None:
                worker_hb_stop.set()
            if worker_state is None or worker_task_id is None:
                return
            try:
                branch = self.git("rev-parse", "--abbrev-ref", "HEAD").strip()
                commit_sha = self.git("rev-parse", "HEAD").strip()
            except Exception:
                branch = None
                commit_sha = None
            try:
                worker_state.write_task_result(
                    worker_task_id,
                    {
                        "task_id": worker_task_id,
                        "status": status,
                        "branch": branch,
                        "commit_sha": commit_sha,
                        "risk": self.current_task_risk,
                        "review_summary": review_summary,
                        "error": error,
                        "started_at": worker_started_at,
                        "completed_at": time.time(),
                    },
                )
            except Exception as exc:
                # Best-effort; worker results are helpful but must not break the run.
                logging.debug(
                    "Worker result write failed for task_id=%s: %s",
                    worker_task_id,
                    exc,
                )

        self._tasklist_baseline = None
        if not self.task:
            tasklist_path = self.repo_dir / self.tasklist
            if tasklist_path.exists():
                self._tasklist_baseline = read_project_text(tasklist_path)

        # Progress info
        info_parts = []
        if self.current_task_risk:
            info_parts.append(f"risk: {self.current_task_risk}")
        if self.current_task_group:
            info_parts.append(f"group: {self.current_task_group}")
        progress(
            f'{self._task_prefix()} Starting: "{self.current_task_title}"'
            + (f" [{', '.join(info_parts)}]" if info_parts else "")
        )

        # High-risk gate
        if self.requires_high_risk_approval():
            gate = self._build_high_risk_decision_gate(task_text)
            self._halt_for_decision_gate(gate, merge_existing=False)
            self.log("high_risk_gate_halted", task=task_text)
            _worker_finish("failed", error=gate.halt_reason)
            return False

        # Research mode (Short circuit)
        if self.research:
            progress(f"{self._task_prefix()} Running researcher...")
            builder_output = self.run_agent(self.get_research_prompt(), role="author")
            output_file = self.write_research_output(task_text, builder_output)
            self.log("research_completed", task=task_text[:200], output_file=str(output_file))
            if not self.task:
                self.mark_task_complete()
                if not self._finalize_remote_task_completion():
                    _worker_finish(
                        "failed",
                        review_summary=builder_output[:4000],
                        error="remote_task_completion",
                    )
                    return False
            progress(f"{self._task_prefix()} Research completed -> {output_file}")
            _worker_finish("success", review_summary=builder_output[:4000])
            return True

        # Capture baseline for eval
        eval_enabled = self.eval_on_commit or (self.eval_on_task != "none" and not self.skip_eval)
        eval_before = self._get_eval_before_task() if eval_enabled else None

        # Track empty-diff retry state
        empty_diff_retried = False

        # Record HEAD before builder runs so we can detect early commits
        pre_build_head = self.git("rev-parse", "HEAD").strip()

        # Define Loop components
        def builder_producer(feedback: str | None = None) -> BuilderArtifact:
            task_repair: TasklistItem | None = None
            notice = ""
            if self.verification:
                notice = (
                    "\n\nMillstone will run project verification after your pass. "
                    "Do not run this command yourself or request sandbox exceptions: "
                    f"{json.dumps(self.verification.command)}"
                )
            if feedback:
                progress(
                    f"{self._task_prefix()} Cycle {self.cycle + 1}/{self.max_cycles}: Applying fixes..."
                )
                msg = self._build_scoped_feedback_prompt(feedback)
                output = self.run_agent(msg + notice, resume=self.builder_session_id, role="author")
            else:
                progress(f"{self._task_prefix()} Running builder...")
                self._analyze_task_complexity(task_text)
                prompt = self.get_task_prompt() if self.task else self.get_tasklist_prompt()
                output = self.run_agent(prompt + notice, role="author")

            self.builder_session_id = self._agent_session_id(output) or self.builder_session_id
            if feedback and self._tasklist_fix_enabled():
                task_repair = self._collect_task_repair()

            # Ensure untracked files are included in diff (for reviewer visibility)
            self._stage_untracked_files()

            # Detect if builder committed its own changes (HEAD advanced)
            nonlocal pre_build_head
            current_head = self.git("rev-parse", "HEAD").strip()
            builder_committed = current_head != pre_build_head
            review_base = pre_build_head

            if builder_committed:
                progress(
                    f"{self._task_prefix()} Builder committed changes directly "
                    f"(HEAD advanced from {pre_build_head[:8]} to {current_head[:8]}). "
                    "Using committed diff for review."
                )
                self.log(
                    "builder_early_commit",
                    old_head=pre_build_head,
                    new_head=current_head,
                )
                # Use the diff from the builder's commit(s) for review.
                # Also include any uncommitted changes on top of the builder's commits.
                git_diff = self._candidate_diff(pre_build_head)
                git_status = self.git("diff", "--stat", pre_build_head)
            else:
                git_diff = self._candidate_diff(current_head)
                git_status = self.git("status", "--short")

            # Update pre_build_head so the next cycle (if reviewer rejects)
            # correctly detects whether the builder commits again.
            if builder_committed:
                pre_build_head = current_head

            return BuilderArtifact(
                output,
                git_status,
                git_diff,
                builder_committed=builder_committed,
                task_repair=task_repair,
                review_base=review_base,
                commit_parent=current_head,
            )

        def builder_validator(artifact: BuilderArtifact) -> tuple[bool, str | None]:
            nonlocal empty_diff_retried, pre_build_head

            if not self.mechanical_checks():
                return False, "Mechanical checks failed"

            self.log(
                "git_state",
                cycle=str(self.cycle + 1),
                status=artifact.git_status,
                diff=artifact.git_diff,
            )

            # Retry once on empty diff before sanity check fails
            # This catches cases where the builder didn't make changes but should have
            # Skip nudge if builder already committed (diff extracted from commits)
            if (
                not artifact.git_status.strip()
                and not empty_diff_retried
                and not artifact.builder_committed
            ):
                empty_diff_retried = True
                progress(f"{self._task_prefix()} No changes detected, nudging builder to retry...")
                nudge_msg = (
                    "No file changes were detected. If this task requires creating or modifying files, "
                    "please make the necessary changes now. If the task is truly read-only (verification, "
                    "research, or analysis), confirm that no changes are needed."
                )
                retry_output = self.run_agent(
                    nudge_msg, resume=self.builder_session_id, role="author"
                )

                # Update artifact with new state
                artifact.output = retry_output
                self._stage_untracked_files()  # Re-check for new untracked files
                retry_head = self.git("rev-parse", "HEAD", check=True).strip()
                if retry_head != artifact.commit_parent:
                    artifact.builder_committed = True
                    pre_build_head = retry_head
                artifact.commit_parent = retry_head
                artifact.git_status = self.git("status", "--short")
                artifact.git_diff = self._candidate_diff(artifact.review_base or retry_head)

                # Re-log git state after retry
                self.log(
                    "git_state",
                    cycle=str(self.cycle + 1),
                    status=artifact.git_status,
                    diff=artifact.git_diff,
                    note="after_empty_diff_retry",
                )

            sanity_flags = self.sanity_check_impl(
                artifact.output, artifact.git_status, artifact.git_diff
            )
            # Merge dangerous pattern flags (from mechanical checks) with sanity flags
            dangerous_flags = self._inner_loop_manager.dangerous_flags
            if dangerous_flags:
                sanity_flags = (
                    f"{sanity_flags}\n\n{dangerous_flags}" if sanity_flags else dangerous_flags
                )
            artifact.sanity_flags = sanity_flags
            if self.verification:
                progress(f"{self._task_prefix()} Running project verification...")
                check = self.verification.run(self.repo_dir)
                artifact.verification = check
                self.log(
                    "project_verification",
                    cycle=self.cycle + 1,
                    exit_code=check.exit_code,
                    error=check.error,
                )
                if not check.passed:
                    progress(f"Project verification failed ({check.error or check.exit_code}).")
                if (
                    self.git("rev-parse", "HEAD", check=True).strip() != artifact.commit_parent
                    or self._candidate_diff(artifact.review_base or artifact.commit_parent)
                    != artifact.git_diff
                    or self.git("ls-files", "--others", "--exclude-standard", check=True).strip()
                ):
                    return (
                        False,
                        "Candidate changed during verification. Review the changes and retry.",
                    )

            return True, None

        def builder_reviewer(artifact: BuilderArtifact) -> BuilderVerdict:
            review_start = time.time()
            # Always resume the reviewer within a task's fix-loop cycles so it
            # retains context of its prior feedback.  Session IDs are already
            # reset between tasks in run_single_task() when session_mode is
            # "new_each_task", so this won't leak across tasks.
            reviewer_resume = self.reviewer_session_id

            prompt = self.get_review_prompt(
                artifact.output,
                artifact.git_diff,
                artifact.task_repair,
                sanity_flags=artifact.sanity_flags,
                review_base=artifact.review_base,
            )
            if artifact.verification and self.verification:
                prompt += (
                    "\n\nUse this cycle's check for the candidate above. Do not rerun it or "
                    "request sandbox exceptions. Command: "
                    f"{json.dumps(self.verification.command)}\n\n"
                    + artifact.verification.evidence()
                )
            review_output = self.run_agent(
                prompt,
                role="reviewer",
                output_schema="review_decision",
                resume=reviewer_resume,
            )

            self._task_review_duration_ms += int((time.time() - review_start) * 1000)

            self.reviewer_session_id = (
                self._agent_session_id(review_output) or self.reviewer_session_id
            )

            # Try to parse verdict first - if parseable, review is actionable
            approved, decision = self.is_approved(review_output)

            # Give sanity and the builder the same excerpt when structured feedback is absent.
            review_excerpt = review_output[:4000]
            if len(review_output) > len(review_excerpt):
                review_excerpt += "\n\n[Review excerpt truncated]"
            review_sanity_flag: str | None = None
            if decision is None:
                is_empty_fallback = (
                    "Reviewer returned empty response" in review_output
                    and "REQUEST_CHANGES" in review_output
                )
                if not is_empty_fallback:
                    review_sanity_flag = self.sanity_check_review(review_excerpt)
                    if review_sanity_flag:
                        print(f"WARN: Review sanity check flagged: {review_sanity_flag}")
                        # Treat unparseable + flagged review as REQUEST_CHANGES
                        approved = False

            if artifact.verification and not artifact.verification.passed:
                approved = False

            # Update metrics and diff for false positive detection
            if decision:
                self._task_findings_count += decision.findings_count
                if decision.findings_by_severity:
                    for s, f in decision.findings_by_severity.items():
                        self._task_findings_by_severity[s] += len(f)
                if decision.status == ReviewStatus.TASK_IMPOSSIBLE:
                    self._task_impossible_decision = decision
                    if self._tasklist_fix_allowed():
                        self._tasklist_fix_scope_active = True

            if not approved:
                self._task_review_cycles += 1
                self._task_previous_diff = artifact.git_diff

            feedback_text = ""
            if decision is not None:
                feedback_text = decision.review or decision.summary or ""
                if decision.status == ReviewStatus.TASK_IMPOSSIBLE:
                    feedback_text = self._task_impossible_feedback(decision)
                if not approved:
                    findings = list(decision.findings or [])
                    for group in (decision.findings_by_severity or {}).values():
                        findings.extend(group)
                    unique_findings = dict.fromkeys(
                        finding.strip() for finding in findings if finding.strip()
                    )
                    if unique_findings:
                        details = "\n".join(f"- {finding}" for finding in unique_findings)
                        if feedback_text:
                            feedback_text += "\n\n"
                        feedback_text += f"Review findings:\n{details}"
            feedback_text = feedback_text or review_excerpt
            if review_sanity_flag:
                feedback_text = (
                    f"[Review sanity check flagged: {review_sanity_flag}]\n\n" + feedback_text
                )

            if artifact.verification and not approved:
                feedback_text = artifact.verification.evidence() + "\n\n" + feedback_text
            return BuilderVerdict(approved, decision, review_output, feedback_text)

        # State tracking for the loop
        loop_state: dict[str, str | None] = {"failure_reason": None, "completion": None}

        def builder_on_success(artifact: BuilderArtifact, verdict: BuilderVerdict) -> bool:
            parent = artifact.commit_parent
            if (
                self.git("rev-parse", "HEAD", check=True).strip() != parent
                or self._candidate_diff(artifact.review_base or parent) != artifact.git_diff
            ):
                loop_state["failure_reason"] = "changes_after_review"
                progress(f"{self._task_prefix()} Working tree changed during review.")
                return False

            pending_diff = (
                self._candidate_diff(parent) if artifact.builder_committed else artifact.git_diff
            )
            if artifact.task_repair is not None:
                repair = artifact.task_repair
                if pending_file_task and not self.no_tasklist_edits:
                    repair = replace(repair, status=TaskStatus.done)
                repair_path = None
                if isinstance(tasklist_provider, FileTasklistProvider):
                    repair_path = tasklist_provider.path
                elif isinstance(tasklist_provider, TkTasklistProvider):
                    repair_path = tasklist_provider.path / f"{repair.task_id}.md"
                outside_repair = self._candidate_diff(parent, exclude=repair_path)
                try:
                    self._ensure_tasklist_provider_author_callback()
                    tasklist_provider.update_task(repair)
                    self._selected_task_item = repair
                except Exception as exc:
                    loop_state["failure_reason"] = f"task_repair_failed: {exc}"
                    return False
                if (
                    self.git("rev-parse", "HEAD", check=True).strip() != parent
                    or self._candidate_diff(parent, exclude=repair_path) != outside_repair
                ):
                    loop_state["failure_reason"] = "changes_after_review"
                    progress(
                        f"{self._task_prefix()} Task repair changed files outside the approved repair."
                    )
                    return False
                pending_diff = self._candidate_diff(parent)

            # Detect false positive
            is_false_positive = False
            if self._task_previous_diff is not None:
                is_false_positive = is_whitespace_or_comment_only_change(
                    self._task_previous_diff, artifact.git_diff
                )

            self.append_review_metric(
                task_text=self._current_task_text,
                verdict=verdict.decision.status.value if verdict.decision else "APPROVED",
                findings=verdict.decision.findings if verdict.decision else [],
                findings_by_severity=verdict.decision.findings_by_severity
                if verdict.decision
                else {},
                duration_ms=self._task_review_duration_ms,
                false_positive_indicator=is_false_positive,
            )

            if self.eval_on_task != "none" and not self.skip_eval:
                gate_passed, _ = self._run_eval_gate(task_text=task_text)
                if not gate_passed:
                    loop_state["failure_reason"] = "eval_gate_failed"
                    return False
                if (
                    self.git("rev-parse", "HEAD", check=True).strip() != parent
                    or self._candidate_diff(parent) != pending_diff
                ):
                    loop_state["failure_reason"] = "changes_after_review"
                    progress(f"{self._task_prefix()} Evaluation changed the working tree.")
                    return False

            provider = self._outer_loop_manager.tasklist_provider
            closed_ticket: tuple[TkTasklistProvider, str, TaskStatus] | None = None
            ticket_path: Path | None = None
            outside_ticket = ""
            if isinstance(provider, TkTasklistProvider) and not self.task and self._current_task_id:
                task_id = self._current_task_id
                try:
                    ticket = provider.get_task(task_id)
                    if ticket is None or ticket.status == TaskStatus.blocked:
                        raise ValueError(f"selected ticket {task_id} is missing or blocked")
                    if ticket.status != TaskStatus.done:
                        ticket_path = provider.path / f"{task_id}.md"
                        outside_ticket = self._candidate_diff(parent, exclude=ticket_path)
                        provider.update_task_status(task_id, TaskStatus.done)
                        closed_ticket = (provider, task_id, ticket.status)
                except (KeyError, OSError, ValueError) as exc:
                    progress(f"{self._task_prefix()} ERROR: failed to close tk ticket: {exc}")
                    loop_state["failure_reason"] = "tk_task_completion_failed"
                    return False

            def fail_completion(reason: str) -> bool:
                loop_state["failure_reason"] = reason
                if closed_ticket is not None:
                    tk_provider, task_id, previous_status = closed_ticket
                    try:
                        ticket = tk_provider.get_task(task_id)
                        if ticket is not None and ticket.status == TaskStatus.done:
                            tk_provider.update_task_status(task_id, previous_status)
                    except (KeyError, OSError, ValueError) as exc:
                        progress(f"{self._task_prefix()} ERROR: failed to reopen tk ticket: {exc}")
                return False

            if ticket_path is not None:
                if (
                    self.git("rev-parse", "HEAD", check=True).strip() != parent
                    or self._candidate_diff(parent, exclude=ticket_path) != outside_ticket
                ):
                    return fail_completion("changes_after_review")
                pending_diff = self._candidate_diff(parent)

            if pending_diff and not self._commit_reviewed_changes(
                task_text,
                parent=parent,
                expected_diff=pending_diff,
                reviewed_diff=artifact.git_diff,
                review_base=artifact.review_base,
            ):
                return fail_completion("commit_failed")
            if not pending_diff and artifact.builder_committed:
                self._update_loc_baseline()
            if not self._finalize_remote_task_completion():
                return fail_completion("remote_task_completion")
            if self.eval_on_commit and not self._run_eval_on_commit(task_text=task_text):
                return fail_completion("eval_regression")
            self.accumulate_group_context(task_text, git_diff=artifact.git_diff)
            loop_state["completion"] = (
                "Completed and committed"
                if pending_diff or artifact.builder_committed
                else "Completed without a Git change"
            )
            return True

        # Run the review loop.  When required_approvals > 1, each approval
        # round gets a fresh reviewer session while the builder keeps context.
        # The commit (on_success) only runs after the final approval.
        total_cycles = 0
        result: LoopResult | None = None

        def builder_terminal_status(
            verdict: BuilderVerdict,
        ) -> tuple[bool, bool, str | None]:
            decision = verdict.decision
            if decision is None or decision.status != ReviewStatus.TASK_IMPOSSIBLE:
                return False, False, None
            if self._tasklist_fix_allowed():
                return False, False, None
            condition = decision.impossible_condition or "Selected task is impossible as written"
            return True, False, f"Task impossible: {condition}"

        approved_and_committed = False
        try:
            for approval_round in range(1, self.required_approvals + 1):
                is_final_round = approval_round == self.required_approvals

                if approval_round > 1:
                    # Fresh reviewer for each additional approval round
                    self.reviewer_session_id = None
                    progress(
                        f"{self._task_prefix()} Approval {approval_round}/{self.required_approvals}: "
                        "starting additional review..."
                    )

                loop = ArtifactReviewLoop(
                    name="Builder",
                    producer=builder_producer,
                    validator=builder_validator,
                    reviewer=builder_reviewer,
                    is_approved=lambda v: v.approved,
                    max_cycles=self.max_cycles,
                    on_cycle_start=lambda c: setattr(
                        self, "cycle", c - 1
                    ),  # Keep self.cycle aligned with cycle body
                    on_success=builder_on_success if is_final_round else None,
                    terminal_status=builder_terminal_status,
                )

                result = loop.run(initial_feedback=review_feedback if approval_round == 1 else None)
                total_cycles += result.cycles

                if not result.success:
                    break

                if is_final_round:
                    approved_and_committed = True
                else:
                    progress(
                        f"{self._task_prefix()} Approval {approval_round}/{self.required_approvals} granted."
                    )
        finally:
            # The builder may mark a checklist task done before review. A failed
            # review, interruption, or failed commit must leave the task pending.
            if pending_file_task and not approved_and_committed:
                provider, task_id = pending_file_task
                try:
                    if provider.reopen_task(task_id):
                        self.log("task_reopened", task_id=task_id)
                except OSError as exc:
                    progress(f"{self._task_prefix()} Could not reopen task {task_id}: {exc}")

        self.cycle = total_cycles  # Final cycle count

        # Logging final state
        assert result is not None  # At least one round always runs
        if result.success:
            self.save_task_metrics(
                task_text,
                "approved",
                self.cycle,
                eval_before,
                self._get_latest_eval() if eval_enabled else None,
            )
            progress(
                f"{self._task_prefix()} {loop_state['completion']} after {self.cycle} cycle(s)"
            )
            review_summary = result.verdict.feedback if result.verdict else None
            _worker_finish("success", review_summary=review_summary)
            return True
        else:
            if (
                result.verdict
                and result.verdict.decision
                and result.verdict.decision.status == ReviewStatus.TASK_IMPOSSIBLE
            ):
                reason = "task_impossible"
            else:
                reason = loop_state["failure_reason"] or result.error or "Unknown failure"
            last_feedback = result.feedback
            if reason == "task_impossible" and self._supports_tasklist_fix() and result.verdict:
                last_feedback = result.verdict.feedback
            if last_feedback and result.verdict:
                impossible_review = self._task_impossible_decision
                self.save_state(
                    "Task repair pending" if impossible_review else "Review revisions pending",
                    review_feedback=last_feedback,
                    review_direct_task=bool(self.task),
                    task_impossible_review=asdict(impossible_review) if impossible_review else None,
                )
                resume_flags = " --allow-tasklist-fix" if impossible_review else ""
                progress(f"Review feedback saved. Resume with: millstone --continue{resume_flags}")
            self.save_task_metrics(task_text, reason.lower().replace(" ", "_"), self.cycle)
            self.log("run_completed", result=reason.upper(), cycles=str(self.cycle))
            review_summary = result.verdict.feedback if result.verdict else None
            _worker_finish("failed", review_summary=review_summary, error=reason)
            self._print_failure_summary(
                self.current_task_title,
                result.artifact.output if result.artifact else None,
                result.verdict,
                error=result.error,
            )
            return False

    def _print_failure_summary(
        self,
        task_title: str,
        last_builder_output: str | None,
        last_verdict: "BuilderVerdict | None",
        *,
        error: str | None = None,
    ) -> None:
        """Print a structured failure summary to stdout when a task is abandoned."""
        if self.quiet:
            return

        sep = "=" * 42
        print(f"\n{sep}")
        print(f'Task Failed: "{task_title}"')
        if error:
            print(f"Reason: {error}")
        print()

        if last_builder_output is not None:
            lines = last_builder_output.splitlines()
            truncated = lines[:20]
            print("Last builder output (truncated to 20 lines):")
            for line in truncated:
                print(f"  {line}")
            if len(lines) > 20:
                print(f"  ... ({len(lines) - 20} more lines)")
        else:
            print("Last builder output: (none)")
        print()

        if last_verdict is None:
            print("Reviewer verdict: N/A")
        else:
            if (
                last_verdict.decision
                and last_verdict.decision.status == ReviewStatus.TASK_IMPOSSIBLE
            ):
                verdict_label = "TASK IMPOSSIBLE"
            else:
                verdict_label = "REJECTED" if not last_verdict.approved else "APPROVED"
            print(f"Reviewer verdict: {verdict_label}")
            print("Reviewer feedback:")
            feedback = last_verdict.feedback.strip() if last_verdict.feedback else ""
            if feedback:
                for line in feedback.splitlines():
                    print(f"  {line}")
            else:
                print("  (none)")
            if (
                last_verdict.decision
                and last_verdict.decision.status == ReviewStatus.TASK_IMPOSSIBLE
            ):
                if last_verdict.decision.impossible_condition:
                    print()
                    print("Impossible condition:")
                    print(f"  {last_verdict.decision.impossible_condition}")
                if last_verdict.decision.tasklist_fix_recommendation:
                    print()
                    print("Recommended tasklist fix:")
                    print(f"  {last_verdict.decision.tasklist_fix_recommendation}")
        print()

        if last_verdict and last_verdict.decision:
            if last_verdict.decision.status == ReviewStatus.TASK_IMPOSSIBLE:
                if self._tasklist_fix_enabled():
                    print(
                        "Suggestion: The selected task was still impossible after review.\n"
                        "Revise the selected task in the tasklist/backlog and rerun once the "
                        "requirement is satisfiable."
                    )
                elif self.task:
                    print(
                        "Suggestion: Revise the direct task description to remove the impossible "
                        "constraint and rerun."
                    )
                else:
                    if self._supports_tasklist_fix():
                        print(
                            "Suggestion: Revise the selected task in the tasklist/backlog to remove the impossible "
                            "constraint.\n"
                            "Re-run with --allow-tasklist-fix if you want millstone to repair the "
                            "selected task through the tasklist provider during execution after reviewer "
                            "confirmation."
                        )
            else:
                print(
                    "Suggestion: Revise the task description to clarify requirements,\n"
                    'or add acceptance criteria so the builder knows what "done" looks like.'
                )
        elif last_verdict or not error:
            print(
                "Suggestion: Revise the task description to clarify requirements,\n"
                'or add acceptance criteria so the builder knows what "done" looks like.'
            )
        print()
        print(f"Log: {self.log_file}")
        print(sep)

    def _remaining_count(self) -> int | str:
        """Count unfinished local tasks without issuing remote requests at exit."""
        from millstone.artifact_providers.file import FileTasklistProvider

        provider = self._outer_loop_manager.tasklist_provider
        if self._approved_task_ids is not None or isinstance(
            provider, (FileTasklistProvider, TkTasklistProvider)
        ):
            with contextlib.suppress(OSError, ValueError):
                return sum(
                    task.status != TaskStatus.done
                    and (self._approved_task_ids is None or task.task_id in self._approved_task_ids)
                    for task in provider.list_tasks()
                )
        return "unknown"

    def _print_run_summary(
        self,
        tasks_completed: int,
        tasks_failed: int,
        _exit_reason: str,
        run_start_time: float,
        remaining: int | str = 0,
    ) -> None:
        """Print a structured 3-line summary at the end of run().

        Skipped in quiet mode.

        Args:
            tasks_completed: Number of tasks that succeeded.
            tasks_failed: Number of tasks that failed.
            exit_reason: Short label for why the run ended (e.g. "success", "halted").
            run_start_time: Value from time.monotonic() captured at run start.
        """
        if self.quiet:
            return

        import time

        elapsed = format_elapsed(time.monotonic() - run_start_time)

        print("=== Run Summary ===")
        print(
            f"Tasks: {tasks_completed} completed, {tasks_failed} failed, "
            f"{remaining} remaining | Total: {elapsed}"
        )
        print(f"Log: {self.log_file}")

    def run_dry_run(self) -> int:
        """Show what would be executed without invoking an agent. Returns exit code 0."""
        print("=== DRY RUN MODE ===")
        print("Showing prompts and files that would be used (no agent invocations)")
        print()

        # Show prompt files that would be used
        print("--- Prompt Files ---")
        prompt_files = [
            "tasklist_prompt.md" if not self.task else "task_prompt.md",
            "review_prompt.md",
            "sanity_check_impl.md",
            "sanity_check_review.md",
            "commit_prompt.md",
        ]
        for pf in prompt_files:
            if self._custom_prompts_dir:
                path = self._custom_prompts_dir / pf
                exists = "✓" if path.exists() else "✗"
                print(f"  {exists} {path}")
            else:
                # Using package resources - check if loadable
                try:
                    files("millstone.prompts").joinpath(pf).read_text(encoding="utf-8")
                    print(f"  ✓ [package] millstone/prompts/{pf}")
                except FileNotFoundError:
                    print(f"  ✗ [package] millstone/prompts/{pf}")
        print()

        # Show the builder prompt that would be sent
        print("--- Builder Prompt ---")
        prompt = self.get_task_prompt() if self.task else self.get_tasklist_prompt()
        print(prompt)
        print()

        # Show the review prompt that would be sent
        print("--- Review Prompt ---")
        review_prompt = self.get_review_prompt()
        print(review_prompt)
        print()

        # Show tasklist file info if applicable
        if not self.task:
            print("--- Tasklist Info ---")
            from millstone.artifact_providers.mcp import MCPTasklistProvider

            provider = self._outer_loop_manager.tasklist_provider
            if isinstance(provider, MCPTasklistProvider):
                print(f"  Provider: {provider._mcp_server} (remote)")
                label_str = ", ".join(provider._labels) if provider._labels else "none"
                print(f"  Labels: {label_str}")
                project_str = ", ".join(provider._projects) if provider._projects else "none"
                print(f"  Projects: {project_str}")
            elif isinstance(provider, TkTasklistProvider):
                tasks = provider.list_tasks()
                ready = sum(
                    task.status in (TaskStatus.todo, TaskStatus.in_progress) for task in tasks
                )
                print(f"  Provider: tk ({provider.path})")
                print(f"  Ready tickets: {ready}")
                print(
                    f"  Blocked tickets: {sum(task.status == TaskStatus.blocked for task in tasks)}"
                )
                print(f"  Closed tickets: {sum(task.status == TaskStatus.done for task in tasks)}")
            else:
                tasklist_path = self.repo_dir / self.tasklist
                print(f"  File: {tasklist_path}")
                print(f"  Exists: {tasklist_path.exists()}")
                if tasklist_path.exists():
                    content = read_project_text(tasklist_path)
                    unchecked = len(re.findall(r"^- \[ \]", content, re.MULTILINE))
                    self.completed_task_count = self.count_completed_tasks()
                    startup_worktree_dirty = bool(self._get_working_tree_status_lines())
                    print(f"  Unchecked tasks: {unchecked}")
                    print(f"  Completed tasks: {self.completed_task_count}")
                    print(f"  Compact threshold: {self.compact_threshold}")
                    if self.should_compact():
                        if startup_worktree_dirty:
                            print(
                                "  Compaction: WOULD TRIGGER, but startup auto-compaction is skipped while the working tree is dirty"
                            )
                        else:
                            print("  Compaction: WOULD TRIGGER (completed >= threshold)")
                    elif self.compact_threshold <= 0:
                        print("  Compaction: DISABLED")
                    else:
                        print("  Compaction: not needed (completed < threshold)")
            print()

        # Show work directory info
        print("--- Work Directory ---")
        print(f"  Path: {self.work_dir}")
        print(f"  Exists: {self.work_dir.exists()}")
        print()

        print("=== END DRY RUN ===")
        return 0

    def run_approved_plan(self, task_ids: list[str]) -> int:
        """Run only the approved worklist through the normal task loop."""
        previous = self._approved_task_ids
        self._approved_task_ids = tuple(task_ids)
        if (
            self._resumed_task_state
            and self._resumed_task_state.get("current_task_id") not in task_ids
        ):
            self._resumed_task_state = None
            self.builder_session_id = None
            self.reviewer_session_id = None
        try:
            return self.run()
        finally:
            self._approved_task_ids = previous

    def run(self) -> int:
        """Run the orchestration loop. Returns exit code."""
        if isinstance(self._outer_loop_manager.tasklist_provider, TkTasklistProvider):
            if self.parallel_enabled:
                raise PreflightError(
                    "tk tasklists support sequential execution. Disable --worktrees."
                )
            if self.no_tasklist_edits and not self.task:
                raise PreflightError("Completing a tk task requires updating its ticket status.")
        # Worktree control plane: must run before dry-run handling so it can
        # provide its own dry-run behavior (worktree layout plan).
        if self.parallel_enabled:
            if self.continue_run:
                parallel_saved = self.load_state() or {}
                outer = parallel_saved.get("outer_loop") or {}
                checkpoint = outer.get("pipeline_checkpoint") or {}
                if any(
                    i.get("metadata", {}).get("approved_task_ids") is not None
                    for i in checkpoint.get("items", [])
                ):
                    return self._resume_from_stage(outer["stage"], outer, enforce_gates=False) or 0
                if (
                    self._approved_task_ids is None
                    and parallel_saved.get("approved_task_ids") is not None
                ):
                    self._approved_task_ids = tuple(parallel_saved["approved_task_ids"])
            if sys.platform == "win32" and not self.dry_run:
                raise PreflightError("Parallel worktree execution requires a POSIX platform.")

            from millstone.runtime.parallel import ParallelOrchestrator

            parallel_result = ParallelOrchestrator(self).run()
            if self._approved_task_ids is not None and not self.dry_run:
                if parallel_result != 0 or self._remaining_count() != 0:
                    self.save_state(
                        halt_reason="max_tasks_reached" if parallel_result == 0 else "parallel_halt"
                    )
                else:
                    self.clear_state()
            return parallel_result

        # Handle dry-run mode
        if self.dry_run:
            return self.run_dry_run()

        import time

        run_start_time = time.monotonic()
        tasks_completed = 0
        tasks_failed = 0

        # Restore the checkpoint before selecting or resuming a task.
        if self.continue_run:
            state = self.load_state()
            if state:
                if self._approved_task_ids is None and state.get("approved_task_ids") is not None:
                    self._approved_task_ids = tuple(state["approved_task_ids"])
                print("=== CONTINUING FROM SAVED STATE ===")
                print(f"Halted at: {state.get('timestamp', 'unknown')}")
                print(f"Reason: {state.get('halt_reason', 'unknown')}")
                print()
                # Restore relevant state
                self.loc_baseline_ref = state.get("loc_baseline_ref")
                # Load both session IDs (with fallback to legacy session_id for old state files)
                self.builder_session_id = state.get("builder_session_id") or state.get("session_id")
                self.reviewer_session_id = state.get("reviewer_session_id")
                decision_gate_result = self._handle_pending_decision_gate(state)
                if decision_gate_result is not None:
                    self._print_run_summary(
                        0, 0, "decision_gate", run_start_time, remaining="unknown"
                    )
                    return decision_gate_result
                # Route to the correct outer-loop stage if a checkpoint exists.
                # Stages: analyze_complete -> design_complete -> plan_complete -> inner loop.
                outer = state.get("outer_loop")
                review_pending = state.get("review_feedback") is not None
                if review_pending:
                    self._restore_selected_task_state(state)
                if outer and outer.get("stage"):
                    # Outer-loop resume: builder hasn't run yet, so mechanical
                    # checks must remain active for the first task.
                    stage = outer["stage"]
                    print(f"Outer-loop stage checkpoint: {stage}")
                    print()
                    # Process any pending MCP syncs from the previous run.
                    pending_syncs = outer.get("pending_mcp_syncs")
                    if pending_syncs:
                        self._sync_pending_mcp_writes(pending_syncs)
                    # --continue acknowledges the current checkpoint only.
                    result = self._resume_from_stage(stage, outer, enforce_gates=False)
                    if result is not None:
                        self._print_run_summary(
                            0, 0, "outer_loop_resume", run_start_time, remaining="unknown"
                        )
                        return result
                elif not review_pending and state.get("halt_reason") not in (
                    "max_tasks_reached",
                    "approved_tasks_blocked",
                ):
                    # Inner-loop resume (LoC/sensitive-file halt): user has
                    # already reviewed the diff, so skip mechanical checks.
                    self._skip_mechanical_checks = True
                    self._restore_selected_task_state(state)
            else:
                print("Warning: --continue specified but no saved state found.")
                print("Running normally...")
                print()

        # Auto-clear stale sessions older than 24 hours (unless explicitly continuing)
        if not self.continue_run and self.auto_clear_stale_sessions(max_age_hours=24):
            print("Auto-cleared stale session IDs (older than 24 hours).")

        # Handle --session mode (unless already set by --continue)
        if (
            self.session_mode not in ("new_each_task", "continue_within_run")
            and not self.builder_session_id
        ):
            if self.session_mode == "continue_across_runs":
                # Load session IDs from saved state
                state = self.load_state()
                if state and (state.get("builder_session_id") or state.get("session_id")):
                    self.builder_session_id = state.get("builder_session_id") or state.get(
                        "session_id"
                    )
                    self.reviewer_session_id = state.get("reviewer_session_id")
                    print(f"Resuming builder session: {self.builder_session_id}")
                    if self.reviewer_session_id:
                        print(f"Resuming reviewer session: {self.reviewer_session_id}")
                else:
                    print(
                        "Warning: --session continue_across_runs specified but no saved session found."
                    )
                    print("Starting fresh session...")
            else:
                # Treat session_mode as an explicit session ID (for builder only)
                self.builder_session_id = self.session_mode
                print(f"Using builder session: {self.builder_session_id}")

        # Run pre-flight checks before starting
        self.preflight_checks()

        # Initialize LoC baseline for per-task tracking (unless continuing)
        if not self.continue_run or not self.loc_baseline_ref:
            self._init_loc_baseline()

        startup_worktree_dirty = False

        # Warn about uncommitted changes (non-blocking, but skip if continuing)
        if not self.continue_run:
            startup_worktree_dirty = self.check_dirty_working_directory()
            self.check_uncommitted_tasklist()

        # Count completed tasks in tasklist (for compaction tracking)
        if not self.task:
            self.completed_task_count = self.count_completed_tasks()

            # Check if compaction is needed before starting (skip if continuing)
            if not self.continue_run and self.should_compact():
                if startup_worktree_dirty:
                    progress(
                        "Skipping startup tasklist compaction because the working tree has uncommitted changes."
                    )
                else:
                    if not self._run_automatic_compaction():
                        self.log(
                            "run_completed",
                            result="HALTED",
                            reason="startup_compaction_failed",
                            tasks_completed="0",
                        )
                        self._print_run_summary(
                            0,
                            1,
                            "startup_compaction_failed",
                            run_start_time,
                            remaining=self._remaining_count(),
                        )
                        return 1

        # Capture baseline eval if eval_on_commit or eval_on_task is enabled
        # Note: skip_eval only affects eval_on_task gate, not eval_on_commit
        eval_on_task_enabled = self.eval_on_task != "none" and not self.skip_eval
        eval_enabled = self.eval_on_commit or eval_on_task_enabled
        if eval_enabled and not self.continue_run:
            # Determine which mode to use for baseline
            if self.eval_on_commit:
                progress("Running baseline eval (--eval-on-commit)...")
                self.baseline_eval = self.run_eval()
            else:
                mode_display = f"(--eval-on-task {self.eval_on_task})"
                progress(f"Running baseline eval {mode_display}...")
                self.baseline_eval = self.run_eval(mode=self.eval_on_task)
            if not self.baseline_eval.get("_passed", False):
                progress("Warning: Baseline tests already failing. Will only halt on NEW failures.")
            self.log(
                "baseline_eval_captured",
                passed=str(self.baseline_eval.get("_passed", False)),
                failed_count=str(len(self.baseline_eval.get("failed_tests", []))),
                mode=self.eval_on_task if not self.eval_on_commit else "default",
            )

        # Log run start
        self.log(
            "run_started",
            task=self.task or "(from tasklist)",
            tasklist=self.tasklist,
            max_cycles=str(self.max_cycles),
            max_tasks=str(self.max_tasks),
            loc_threshold=str(self.loc_threshold),
            compact_threshold=str(self.compact_threshold),
            completed_task_count=str(self.completed_task_count),
            continue_run=str(self.continue_run),
        )

        try:
            # For --task mode, only run once
            if self.task:
                self.current_task_num = 1
                self.total_tasks = 1
                success = self.run_single_task()
                if success:
                    tasks_completed = 1
                    progress("=== SUCCESS ===")
                    self.log("run_completed", result="SUCCESS", tasks_completed="1")
                    self.clear_state()  # Clear state on success
                    self._print_run_summary(1, 0, "success", run_start_time, remaining=0)
                    return 0
                else:
                    tasks_failed = 1
                    if self.has_pending_decision_gate():
                        self.log("run_completed", result="DECISION_GATE", tasks_completed="0")
                        self._print_run_summary(0, 1, "decision_gate", run_start_time, remaining=0)
                        return DECISION_GATE_EXIT_CODE
                    self.log("run_completed", result="FAILED", tasks_completed="0")
                    self._print_run_summary(0, 1, "failed", run_start_time, remaining=0)
                    return 1

            # For tasklist mode, run up to max_tasks
            for task_num in range(1, self.max_tasks + 1):
                # Check if there are remaining tasks before starting
                review_pending = (
                    self._resumed_task_state is not None
                    and self._resumed_task_state.get("review_feedback") is not None
                )
                if not review_pending and not self.has_remaining_tasks():
                    remaining = self._remaining_count()
                    self._operator_blocked_ids(announce=True)
                    if (
                        self._approved_task_ids is not None
                        and isinstance(remaining, int)
                        and remaining > 0
                    ):
                        progress(
                            f"=== NO RUNNABLE APPROVED TASKS === {remaining} unfinished task(s)"
                        )
                        self.save_state(halt_reason="approved_tasks_blocked")
                        return 1
                    reason = "no_remaining_tasks"
                    if isinstance(remaining, int) and remaining > 0:
                        reason = "no_runnable_tasks"
                        progress(f"=== NO RUNNABLE TASKS === {remaining} unfinished task(s)")
                    else:
                        progress(
                            f"=== NO MORE TASKS === All tasklist tasks complete ({tasks_completed} this run)"
                        )
                    self.log(
                        "run_completed",
                        result="SUCCESS",
                        reason=reason,
                        tasks_completed=str(tasks_completed),
                    )
                    self.clear_state()  # Clear state on success
                    self._print_run_summary(
                        tasks_completed,
                        tasks_failed,
                        reason,
                        run_start_time,
                        remaining=remaining,
                    )
                    return 0

                # Set task tracking for progress output
                self.current_task_num = task_num
                self.total_tasks = self.max_tasks

                success = self.run_single_task()
                if success:
                    tasks_completed += 1
                    self.clear_state()  # Clear state after each successful task

                    # Inter-task compaction: reduce completed-task verbosity
                    # before the next builder sees the file, removing the
                    # motivation to reorganize and drop unchecked tasks.
                    if not self.task:
                        self.completed_task_count = self.count_completed_tasks()
                        if self.should_compact() and not self._run_automatic_compaction():
                            progress(
                                f"=== HALTED after {tasks_completed} task(s) === automatic compaction failed"
                            )
                            self.log(
                                "run_completed",
                                result="HALTED",
                                reason="inter_task_compaction_failed",
                                tasks_completed=str(tasks_completed),
                            )
                            self._print_run_summary(
                                tasks_completed,
                                tasks_failed + 1,
                                "inter_task_compaction_failed",
                                run_start_time,
                                remaining=self._remaining_count(),
                            )
                            return 1
                else:
                    tasks_failed += 1
                    # Stop on first failure
                    if self.has_pending_decision_gate():
                        progress(f"=== DECISION GATE after {tasks_completed} task(s) ===")
                        self.log(
                            "run_completed",
                            result="DECISION_GATE",
                            tasks_completed=str(tasks_completed),
                        )
                        self._print_run_summary(
                            tasks_completed,
                            tasks_failed,
                            "decision_gate",
                            run_start_time,
                            remaining=self._remaining_count(),
                        )
                        return DECISION_GATE_EXIT_CODE
                    progress(f"=== HALTED after {tasks_completed} task(s) ===")
                    self.log(
                        "run_completed",
                        result="HALTED",
                        tasks_completed=str(tasks_completed),
                    )
                    self._print_run_summary(
                        tasks_completed,
                        tasks_failed,
                        "halted",
                        run_start_time,
                        remaining=self._remaining_count(),
                    )
                    return 1

            progress(
                f"=== MAX TASKS REACHED === Completed {tasks_completed} task(s), returning control."
            )
            self.log(
                "run_completed",
                result="SUCCESS",
                tasks_completed=str(tasks_completed),
            )
            if self._approved_task_ids is not None and self._remaining_count() != 0:
                self.save_state(halt_reason="max_tasks_reached")
            else:
                self.clear_state()
            self._print_run_summary(
                tasks_completed,
                tasks_failed,
                "max_tasks_reached",
                run_start_time,
                remaining=self._remaining_count(),
            )
            return 0

        finally:
            self.cleanup()


def main():
    # Preserve the selected encoding and escape only characters the sink cannot represent.
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, "errors", None) in ("strict", "surrogateescape") and hasattr(
            stream, "reconfigure"
        ):
            stream.reconfigure(errors="backslashreplace")
    try:
        _main()
    except (PolicyConfigError, ConfigurationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def _main():
    # Load config file first (if it exists) to use as defaults
    config = load_config()
    max_cycles_flag_provided = any(
        arg == "--max-cycles" or arg.startswith("--max-cycles=") for arg in sys.argv[1:]
    )
    # commit_tasklist=True provides the legacy tracked path as the default,
    # but only when the user has not explicitly configured a tasklist path.
    if (
        config.get("commit_tasklist", False)
        and config.get("tasklist") == DEFAULT_CONFIG["tasklist"]
    ):
        config["tasklist"] = "docs/tasklist.md"

    parser = argparse.ArgumentParser(
        description="Builder-Reviewer Orchestrator: Wraps stochastic LLM calls in a deterministic "
        "builder-reviewer workflow. Reads tasks from a tasklist file or accepts direct task input, "
        "then iterates through build-review cycles until approval or max cycles reached.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Common workflows:
  1) One task now
     %(prog)s --task "add login page"
  2) Existing backlog (local)
     %(prog)s --migrate-tasklist backlog.md
     %(prog)s
  3) Design -> plan -> execute (skip analyze)
     %(prog)s --deliver "Add retry logic to API client"
  4) New project / fresh app
     %(prog)s --init
     %(prog)s --deliver "Build a CLI app for ..."
  5) Full autonomous improvement loop
     %(prog)s --cycle

Examples:
  %(prog)s                           Run using default tasklist (.millstone/tasklist.md)
  %(prog)s --tasklist TODO.md        Use custom tasklist file
  %(prog)s --max-cycles 5            Allow up to 5 build-review iterations
  %(prog)s --dry-run                 Preview prompts without invoking the configured CLI

Configuration:
  Settings can be stored in .millstone/config.toml. CLI flags override config file values.
  Example config.toml:
    max_cycles = 5
    loc_threshold = 0
    tasklist = "TODO.md"
    roadmap = "docs/roadmap.md"
    max_tasks = 10
    prompts_dir = "my_prompts"

Remote backlog scoping (Jira / Linear / GitHub):
  Narrow the working task set without changing backend credentials or project scope.
  Single-value shortcut (simplest):
    [tasklist_filter]
    label = "sprint-1"        # equivalent to labels = ["sprint-1"]
    assignee = "alice"        # equivalent to assignees = ["alice"]
    status = "Todo"           # equivalent to statuses = ["Todo"]
  Multi-value (explicit list form, takes precedence over shortcut):
    [tasklist_filter]
    labels   = ["sprint-1", "backend"]
    assignees = ["alice", "bob"]
    statuses  = ["Todo", "In Progress"]
  Backend-specific extras (via tasklist_provider_options):
    # GitHub milestone:
    [tasklist_provider_options]
    filter = {milestone = "v2.0"}
    # Linear cycle / project:
    [tasklist_provider_options]
    filter = {cycles = ["Sprint 5"], projects = ["Platform"]}
""",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=config["max_cycles"],
        metavar="N",
        help="Maximum write/review iterations before halting. Applies to both the inner "
        "build-review loop (code tasks) and the outer-loop authoring steps (analyze, design, "
        "plan). If the reviewer requests changes N times without approval, the orchestrator "
        "stops for human intervention. Higher values allow more automated fixes but risk "
        f"infinite loops. (default: {config['max_cycles']})",
    )
    parser.add_argument(
        "--required-approvals",
        type=int,
        default=config.get("required_approvals", 1),
        metavar="N",
        help="Number of independent reviewer approvals required before committing. "
        "Each reviewer gets a fresh context and up to --max-cycles fix loops with the "
        "builder. The builder retains its session across all approval rounds. "
        f"(default: {config.get('required_approvals', 1)})",
    )
    parser.add_argument(
        "--allow-tasklist-fix",
        action="store_true",
        default=config.get("allow_tasklist_fix", False),
        help="Allow the builder to repair the selected tasklist entry only after the reviewer "
        "returns TASK_IMPOSSIBLE for that task. "
        "Without this flag, impossible tasks exit early with a recommended tasklist fix.",
    )
    parser.add_argument(
        "--loc-threshold",
        type=int,
        default=config["loc_threshold"],
        metavar="N",
        help="Maximum lines of code changed (additions + deletions) before requiring "
        "human review. Large changes bypass automated approval as a safety measure. "
        f"Set to 0 to disable. Set higher for refactoring tasks, lower for security-sensitive repos. (default: {config['loc_threshold']})",
    )
    parser.add_argument(
        "--task",
        type=str,
        default=None,
        metavar="DESCRIPTION",
        help="Execute a specific task directly instead of reading from the tasklist. "
        "Useful for one-off tasks or testing. When set, --tasklist is ignored. "
        "Example: --task 'add user authentication endpoint'",
    )
    parser.add_argument(
        "--tasklist",
        type=str,
        default=config["tasklist"],
        metavar="PATH",
        help="Path to the markdown tasklist file containing tasks. The builder picks "
        "the first unchecked task (- [ ]) and marks it complete (- [x]) when done. "
        f"Ignored if --task is provided. (default: {config['tasklist']})",
    )
    parser.add_argument(
        "--migrate-tasklist",
        type=str,
        default=None,
        metavar="PATH",
        help="Convert a local backlog file into canonical tasklist format and write it to "
        "--tasklist (default: .millstone/tasklist.md). Accepts markdown checklists, bullet "
        "lists, numbered lists, TODO-prefixed lines, or one-task-per-line text files.",
    )
    parser.add_argument(
        "--roadmap",
        type=str,
        default=config.get("roadmap"),
        metavar="PATH",
        help="Path to the markdown roadmap file containing high-level goals. "
        "When using --cycle, the orchestrator pulls the next goal from here if the tasklist is empty.",
    )
    parser.add_argument(
        "--prompts-dir",
        type=str,
        default=config.get("prompts_dir"),
        metavar="PATH",
        help="Path to custom prompts directory. Overrides built-in prompts with "
        "project-specific versions. The directory should contain prompt files like "
        "tasklist_prompt.md, review_prompt.md, etc. If not specified, uses "
        "built-in prompts from the millstone package.",
    )
    parser.add_argument(
        "--repo-dir",
        type=str,
        default=None,
        metavar="PATH",
        help="Repository directory to operate on. Useful for running in a git worktree. "
        "Defaults to current working directory.",
    )
    parser.add_argument("--worker-verification", type=json.loads, help=argparse.SUPPRESS)
    parser.add_argument(
        "--shared-state-dir",
        type=str,
        default=None,
        metavar="PATH",
        help="Shared state directory used for worktree workers (result.json, heartbeats). "
        "When set, millstone runs in worker mode and will not start the worktree control plane.",
    )
    parser.add_argument(
        "--worktrees",
        action="store_true",
        default=bool(config.get("parallel_enabled", False)),
        help="Enable worktree execution mode (control plane). Defaults to parallel_enabled from config.toml.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=int(config.get("parallel_concurrency", 1)),
        metavar="N",
        help="Maximum number of in-flight task worktrees in worktree mode. "
        "Defaults to parallel_concurrency from config.toml.",
    )
    parser.add_argument(
        "--base-branch",
        type=str,
        default=None,
        metavar="NAME",
        help="Base branch to land onto in worktree mode (e.g., main). "
        "If omitted, defaults to the current branch name.",
    )
    parser.add_argument(
        "--base-ref",
        type=str,
        default=None,
        metavar="REF",
        help="Base ref/commit SHA to fork task branches from in worktree mode. "
        "If omitted, defaults to the tip of --base-branch.",
    )
    parser.add_argument(
        "--integration-branch",
        type=str,
        default=str(config.get("parallel_integration_branch", "millstone/integration")),
        metavar="NAME",
        help="Integration branch used as the serialized merge queue target in worktree mode.",
    )
    parser.add_argument(
        "--merge-strategy",
        type=str,
        choices=("merge", "cherry-pick"),
        default=str(config.get("parallel_merge_strategy", "merge")),
        help="Integration strategy for worktree mode: merge or cherry-pick.",
    )
    parser.add_argument(
        "--worktree-root",
        type=str,
        default=str(config.get("parallel_worktree_root", ".millstone/worktrees")),
        metavar="PATH",
        help="Root directory for git worktrees in worktree mode.",
    )
    parser.add_argument(
        "--merge-max-retries",
        type=int,
        default=2,
        metavar="N",
        help="Maximum retries for integrate+land when base advances mid-run (default: 2).",
    )
    parser.add_argument(
        "--worktree-cleanup",
        type=str,
        choices=("always", "on_success", "never"),
        default=str(config.get("parallel_cleanup", "on_success")),
        help="Cleanup policy for worktree mode (default from config).",
    )
    parser.add_argument(
        "--no-tasklist-edits",
        action="store_true",
        default=False,
        help="Disallow editing the tasklist file during a run (used for worktree workers).",
    )
    parser.add_argument(
        "--high-risk-concurrency",
        type=int,
        default=1,
        metavar="N",
        help="Maximum number of concurrent high-risk tasks in worktree mode (default: 1).",
    )
    parser.add_argument(
        "--max-tasks",
        "-n",
        type=int,
        default=config["max_tasks"],
        metavar="N",
        help="Maximum number of tasklist tasks to process before returning control. "
        "After each task is approved and committed, picks the next unchecked task. "
        f"Stops early if no unchecked tasks remain. Ignored when using --task. (default: {config['max_tasks']})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show prompts and files that would be used without invoking the agent. "
        "Displays the builder prompt, review prompt, and tasklist info. "
        "Useful for debugging prompt issues or verifying configuration.",
    )
    parser.add_argument(
        "--research",
        action="store_true",
        help="Run in research/analysis mode. The agent explores and analyzes without "
        "making code changes. Skips the 'no changes' mechanical check and commit "
        "delegation. Output is saved to .millstone/research/ as timestamped markdown. "
        "Useful for codebase exploration, infrastructure evaluation, or documentation tasks.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose logging output. Overrides log_verbosity config to 'verbose', "
        "showing full agent output including reasoning traces. Useful for debugging "
        "specific runs. Without this flag, output is summarized per log_verbosity setting.",
    )
    parser.add_argument(
        "--full-diff",
        action="store_true",
        help="Show full diffs in logs. Overrides log_diff_mode config to 'full', "
        "showing complete diffs inline instead of summaries. Useful for debugging "
        "specific runs when you need to see exact changes without checking .patch files.",
    )
    parser.add_argument(
        "--verbose-header",
        action="store_true",
        help="Print the full multi-line startup banner instead of the compact 2-line default.",
    )
    # CLI provider arguments
    available_clis = ", ".join(list_providers())
    parser.add_argument(
        "--cli",
        type=str,
        default=config.get("cli", "claude"),
        metavar="NAME",
        help=f"CLI tool to use for all agent roles. Available: {available_clis}. "
        f"(default: {config.get('cli', 'claude')})",
    )
    parser.add_argument(
        "--cli-builder",
        type=str,
        default=config.get("cli_builder"),
        metavar="NAME",
        help="CLI tool for builder role. Overrides --cli for build tasks. "
        f"Available: {available_clis}.",
    )
    parser.add_argument(
        "--cli-reviewer",
        type=str,
        default=config.get("cli_reviewer"),
        metavar="NAME",
        help="CLI tool for reviewer role. Overrides --cli for code review. "
        f"Available: {available_clis}.",
    )
    parser.add_argument(
        "--model-builder",
        default=config.get("model_builder"),
        metavar="MODEL",
        help="Model ID for the builder CLI. Defaults to the CLI's configured model.",
    )
    parser.add_argument(
        "--model-analyzer",
        default=config.get("model_analyzer"),
        metavar="MODEL",
        help="Model for the analyzer CLI.",
    )
    for role in _EFFORT_ROLES:
        parser.add_argument(
            "--effort-" + role.replace("_", "-"),
            default=config.get(f"effort_{role}"),
            metavar="LEVEL",
            help=f"Reasoning effort for {role} (Codex or Antigravity).",
        )
    parser.add_argument(
        "--model-reviewer",
        default=config.get("model_reviewer"),
        metavar="MODEL",
        help="Model ID for the reviewer CLI. Defaults to the CLI's configured model.",
    )
    parser.add_argument(
        "--cli-sanity",
        type=str,
        default=config.get("cli_sanity"),
        metavar="NAME",
        help="CLI tool for sanity checks. Overrides --cli for sanity validation. "
        f"Available: {available_clis}.",
    )
    parser.add_argument(
        "--cli-analyzer",
        type=str,
        default=config.get("cli_analyzer"),
        metavar="NAME",
        help="CLI tool for analyzer role. Overrides --cli for analyze/design/plan. "
        f"Available: {available_clis}.",
    )
    parser.add_argument(
        "--cli-release-eng",
        type=str,
        default=config.get("cli_release_eng"),
        metavar="NAME",
        help="CLI tool for release engineering role. Overrides --cli for release preparation. "
        f"Available: {available_clis}.",
    )
    parser.add_argument(
        "--cli-sre",
        type=str,
        default=config.get("cli_sre"),
        metavar="NAME",
        help="CLI tool for SRE role. Overrides --cli for incident diagnosis. "
        f"Available: {available_clis}.",
    )
    parser.add_argument(
        "--codex-yolo",
        action="store_true",
        default=bool(config.get("codex_yolo", False)),
        help="Pass --yolo to Codex CLI invocations. Opt-in only because it bypasses "
        "Codex approval prompts and sandboxing.",
    )
    parser.add_argument(
        "--compact-threshold",
        type=int,
        default=config["compact_threshold"],
        metavar="N",
        help="Number of completed tasks that triggers automatic tasklist compaction. "
        "When the count of completed tasks (- [x]) reaches this threshold, "
        "runs a compaction step before the next build cycle to reduce token usage. "
        f"Set to 0 to disable automatic compaction. (default: {config['compact_threshold']})",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Force immediate compaction of completed tasks in the tasklist "
        "to reduce token usage, regardless of --compact-threshold. Useful for manual cleanup "
        "of long-running tasklists.",
    )
    parser.add_argument(
        "--review-diff",
        type=str,
        metavar="PATH",
        help="Perform a pre-merge QA review on a diff file. Outputs verdict and feedback.",
    )
    parser.add_argument(
        "--prepare-release",
        action="store_true",
        help="Validate and commit a generated changelog entry, then tag the release commit.",
    )
    parser.add_argument(
        "--sre",
        action="store_true",
        help="Run SRE diagnosis loop. Analyzes alerts.json and infrastructure manifest to propose mitigation.",
    )
    parser.add_argument(
        "--continue",
        dest="continue_run",
        action="store_true",
        help="Resume a task with its saved reviewer feedback and rerun the checks. After a "
        "line-count or sensitive-file halt, continue after manually reviewing the changes. "
        "Also resumes an interrupted outer-loop pipeline from its saved stage. State is stored in "
        ".millstone/state.json and cleared after successful completion.",
    )
    parser.add_argument(
        "--session",
        type=str,
        default=config.get("session_mode", "new_each_task"),
        metavar="MODE",
        help="Session persistence mode for builder/reviewer. Accepts: "
        "'new' or 'new_each_task' (fresh session each task, default), "
        "'continue_within_run' (preserve session for all tasks in single invocation), "
        "'continue' or 'continue_across_runs' (resume session from .millstone/state.json), "
        "or a specific session ID to resume. Config file uses session_mode key.",
    )
    parser.add_argument(
        "--clear-sessions",
        action="store_true",
        help="Clear stored session IDs from .millstone/state.json and exit. "
        "Use this to reset session continuity when sessions become invalid or stale. "
        "Sessions are also auto-cleared if they are older than 24 hours.",
    )
    parser.add_argument(
        "--eval",
        action="store_true",
        help="Run tests and capture results. Executes pytest, parses output, and stores "
        "structured results in .millstone/evals/<timestamp>.json. Prints a human-readable "
        "summary to stdout. Exits 0 if all tests pass, 1 if any tests fail.",
    )
    parser.add_argument(
        "--cov",
        action="store_true",
        help="When used with --eval, also collect coverage data. Runs pytest with "
        "--cov and --cov-report=json, then includes coverage metrics in the eval results.",
    )
    parser.add_argument(
        "--eval-compare",
        action="store_true",
        help="Compare the two most recent eval results and report changes. "
        "Shows tests that started failing, tests that started passing, coverage delta, "
        "and duration delta. Exits 0 if no new failures, 1 if regressions detected. "
        "Requires at least 2 eval files in .millstone/evals/.",
    )
    parser.add_argument(
        "--eval-summary",
        action="store_true",
        help="Show cost-normalized improvement summary across recent tasks. "
        "Displays per-task metrics including duration, token usage, cycles, and eval deltas. "
        "Useful for understanding ROI of different task types. "
        "Reads data from .millstone/tasks/.",
    )
    parser.add_argument(
        "--metrics-report",
        action="store_true",
        help="Generate summary report from review metrics. Shows approval rate, average cycles "
        "to approval, common finding categories, and reviewer comparison (if multiple CLIs used). "
        "Reads data from .millstone/metrics/reviews.jsonl.",
    )
    parser.add_argument(
        "--analyze-tasklist",
        action="store_true",
        help="Analyze the tasklist and report: task count, estimated complexity per task "
        "(simple/medium/complex based on file references and keywords), suggested task ordering, "
        "and potential dependencies between tasks. Useful for planning and understanding "
        "the scope of pending work.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show tasklist status with progress estimation. Displays pending task count, "
        "complexity breakdown, and estimated remaining time based on historical task metrics. "
        "This is an alias for --analyze-tasklist that focuses on progress tracking.",
    )
    parser.add_argument(
        "--split-task",
        type=int,
        default=None,
        metavar="N",
        help="Interactive task splitting. Analyzes task number N from the tasklist and suggests "
        "how to break it down into smaller, more atomic subtasks based on file/component boundaries. "
        "The agent examines the task description and referenced files, then proposes a breakdown. "
        "Task numbers are 1-indexed and match the order shown by --analyze-tasklist. "
        "Example: --split-task 3",
    )
    parser.add_argument(
        "--eval-on-commit",
        action="store_true",
        default=config.get("eval_on_commit", False),
        help="Run evals automatically after each commit. Before starting, captures a baseline "
        "eval. After each successful commit, runs eval and compares against the baseline. "
        "If new test failures are introduced, halts with an error message. Pre-existing test "
        "failures do not block operation. (default: from config or False)",
    )
    parser.add_argument(
        "--on-eval-regression",
        choices=("prompt", "rollback", "ignore"),
        default=None,
        metavar="POLICY",
        help="Policy when post-commit eval detects a regression: 'prompt' asks whether to "
        "revert, 'rollback' reverts automatically, and 'ignore' keeps the commit without "
        "prompting and halts for manual intervention. If omitted, uses config and remains "
        "compatible with --auto-rollback.",
    )
    parser.add_argument(
        "--auto-rollback",
        action="store_true",
        default=config.get("auto_rollback", False),
        help="Deprecated compatibility alias for --on-eval-regression=rollback. When used with "
        "--eval-on-commit, a regressed commit is automatically reverted. Prefer "
        "--on-eval-regression for new automation.",
    )
    parser.add_argument(
        "--eval-on-task",
        type=str,
        default=config.get("eval_on_task", "none"),
        metavar="MODE",
        help="Run eval suite after each approved task. MODE can be: 'none' (disabled, default), "
        "'smoke' (quick tests with fail-fast, no coverage), 'full' (all tests with coverage), "
        "or a path to a custom test suite/script (e.g., 'tests/smoke/', 'scripts/eval.sh'). "
        "Before starting, captures a baseline eval using the specified mode. After each task approval, "
        "runs eval and compares against baseline. If new test failures are introduced, halts. "
        "(default: from config or 'none')",
    )
    parser.add_argument(
        "--skip-eval",
        action="store_true",
        default=False,
        help="Skip the eval gate for this run, even if --eval-on-task is configured. "
        "Useful for documentation-only changes or other cases where running evals is unnecessary. "
        "When set, no baseline eval is captured and the eval gate check is bypassed.",
    )
    parser.add_argument(
        "--analyze",
        action="store_true",
        help="Run the analysis agent to scan for improvement opportunities. "
        "The agent examines the codebase for code quality issues, test gaps, "
        "documentation gaps, architecture issues, performance issues, and security issues. "
        "The output is gated through an iterative write/review/fix loop: a reviewer checks "
        "the analysis and requests revisions until it approves or --max-cycles is exhausted. "
        "Results are written to opportunities.md in the repo root. Exits 0 on success. "
        "(Supersedes prior behavior: --analyze previously ran once with no review step; "
        "it now runs the same iterative write/review/fix loop as --design and --plan.)",
    )
    parser.add_argument(
        "--issues",
        type=str,
        default=None,
        metavar="PATH",
        help="Path to a file containing known issues to consider during analysis. "
        "Used with --analyze to incorporate external issue reports (bug reports, feature "
        "requests) into the analysis. The file format is flexible (markdown with issue "
        "descriptions). The analysis agent will deduplicate findings that match known issues.",
    )
    parser.add_argument(
        "--design",
        type=str,
        default=None,
        metavar="OPPORTUNITY",
        help="Run the design agent to create an implementation spec for an opportunity. "
        "The agent analyzes the opportunity, explores options, and writes a design document "
        "to .millstone/designs/<slug>.md by default (or designs/<slug>.md when commit_designs = true). "
        "The slug is a kebab-case version of the opportunity title. "
        "The output is gated through an iterative write/review/fix loop: a reviewer checks "
        "the design and requests revisions until it approves or --max-cycles is exhausted. "
        "Example: --design 'Add retry logic to API calls'",
    )
    parser.add_argument(
        "--review-design",
        type=str,
        default=None,
        metavar="PATH",
        help="Review a design document for quality and completeness. "
        "Evaluates the design against criteria like measurable success criteria, "
        "completeness, alternatives considered, and appropriate scoping. "
        "Uses the haiku model for cost efficiency. "
        "Exits 0 if APPROVED, 1 if NEEDS_REVISION. "
        "Example: --review-design .millstone/designs/add-retry-logic.md",
    )
    parser.add_argument(
        "--plan",
        type=str,
        default=None,
        metavar="PATH",
        help="Run the planning agent to break a design into executable tasks. "
        "Reads the design document and current tasklist, then appends a sequence "
        "of atomic, testable tasks to the tasklist. Tasks are ordered by dependency "
        "and self-contained so the builder can implement each independently. "
        "The output is gated through an iterative write/review/fix loop: a reviewer checks "
        "the task breakdown and requests revisions until it approves or --max-cycles is exhausted. "
        "Exits 0 if tasks were added, 1 if no tasks were added. "
        "Example: --plan .millstone/designs/add-retry-logic.md",
    )
    parser.add_argument(
        "--deliver",
        type=str,
        default=None,
        metavar="OBJECTIVE",
        help="Run design -> optional design review -> plan -> execute for one objective. "
        "This explicitly skips analyze, creates --tasklist if missing for file-backed tasklists, "
        "and halts if pending tasks already exist to avoid mixing scopes. "
        "Example: --deliver 'Add retry logic to API client'",
    )
    parser.add_argument(
        "--cycle",
        action="store_true",
        help="Run the full autonomous cycle from analysis through design, planning, build, and eval. "
        "If there are pending tasks in the tasklist, skips straight to executing them. "
        "If no pending tasks, runs analysis to find opportunities, designs a solution "
        "for the top High Priority opportunity, breaks it into tasks, then executes. "
        "Exits 0 on success, 1 on failure or if halted for human review.",
    )
    parser.add_argument(
        "--no-approve",
        action="store_true",
        help="Disable approval gates for fully autonomous operation. By default, --cycle "
        "pauses at each phase (after analyze, design, plan) for human review. This flag "
        "sets approve_opportunities, approve_designs, and approve_plans to False and "
        "suppresses interactive approval prompts such as the high-risk task gate, allowing "
        "the run to continue without human intervention. Use with caution in trusted/low-risk scenarios.",
    )
    parser.add_argument(
        "--approve-high-risk",
        action="store_true",
        help="Explicitly approve a previously halted high-risk task decision gate. "
        "Use with --continue after millstone saves a high-risk approval gate in state.json.",
    )
    parser.add_argument(
        "--approve-effects",
        action="store_true",
        help="Explicitly approve previously halted C3 effect-application gates. "
        "Use with --continue after millstone saves an effect approval gate in state.json.",
    )
    parser.add_argument(
        "--complete",
        action="store_true",
        help="When combined with --plan, --design, or --analyze, continue executing all "
        "remaining outer-loop stages through to task implementation. "
        "--plan file.md --complete runs plan then executes all resulting tasks. "
        "--design 'objective' --complete runs design, plan, then executes. "
        "--analyze --complete runs analyze, selects top opportunity, then design, plan, execute. "
        "Equivalent to --through execute.",
    )
    parser.add_argument(
        "--through",
        type=str,
        default=None,
        choices=["design", "plan", "execute"],
        metavar="STAGE",
        help="Continue through the named stage and stop. "
        "Example: --analyze --through plan stops after planning. "
        "--design 'obj' --through execute chains design, plan, execute.",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="Scaffold a new millstone project. Detects project type (Python/Node/Go/Rust), "
        "prompts for test command and CLI tool, then writes .millstone/config.toml and "
        ".millstone/tasklist.md. Refuses to overwrite an existing config unless --force is set.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Non-interactive mode for --init. Accepts all detected defaults without prompting.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force overwrite of existing .millstone/config.toml when using --init.",
    )
    parser.add_argument(
        "--confirm-prerequisite",
        metavar="ID",
        help="Record completion of one verified operator prerequisite and exit.",
    )
    args = parser.parse_args()
    role_efforts = {role: getattr(args, f"effort_{role}") for role in _EFFORT_ROLES}
    if args.confirm_prerequisite:
        try:
            action = OperatorChecks(Path.cwd() / WORK_DIR_NAME).confirm(args.confirm_prerequisite)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"Confirmed prerequisite: {action}")
        return

    # Handle --init: scaffold project and exit (before any tasklist checks)
    if args.init:
        from millstone.commands.init import run_init

        repo_dir = Path(args.repo_dir) if args.repo_dir else None
        sys.exit(run_init(yes=args.yes, force=args.force, repo_dir=repo_dir))

    # Validate --compact is not used with --task
    if args.compact and args.task:
        parser.error("--compact cannot be used with --task. Compaction operates on tasklist files.")

    # Validate --cov requires --eval
    if args.cov and not args.eval:
        parser.error("--cov requires --eval. Use: --eval --cov")

    # Validate --issues requires --analyze
    if args.issues and not args.analyze:
        parser.error("--issues requires --analyze. Use: --analyze --issues PATH")

    # Validate --deliver exclusivity with other outer-loop entrypoints
    if args.deliver and (
        args.analyze or args.design or args.plan or args.cycle or args.review_design
    ):
        parser.error(
            "--deliver cannot be combined with --analyze, --design, --review-design, --plan, or --cycle."
        )

    # Validate --complete usage
    if args.complete and not (args.plan or args.design or args.analyze):
        parser.error("--complete requires --plan, --design, or --analyze")
    if args.complete and (args.deliver or args.cycle):
        parser.error("--complete cannot be used with --deliver or --cycle")

    # Validate --through usage
    if args.through and not (args.plan or args.design or args.analyze):
        parser.error("--through requires --plan, --design, or --analyze")
    if args.through and (args.deliver or args.cycle):
        parser.error("--through cannot be used with --deliver or --cycle")
    if args.through and args.complete:
        parser.error(
            "--through and --complete are mutually exclusive (--complete is --through execute)"
        )

    # Preserve config values not exposed as CLI args (CLI overrides config)
    prompts_dir = args.prompts_dir if args.prompts_dir else config.get("prompts_dir")
    eval_scripts = config.get("eval_scripts", [])
    # Compute effective log_verbosity: --verbose flag overrides config
    log_verbosity = "verbose" if args.verbose else config.get("log_verbosity", "normal")
    _configure_python_logging_for_verbosity(log_verbosity)
    # Compute effective log_diff_mode: --full-diff flag overrides config
    log_diff_mode = "full" if args.full_diff else config.get("log_diff_mode", "summary")
    # Compute effective verbose_header: --verbose-header flag overrides config
    verbose_header = args.verbose_header or config.get("verbose_header", False)

    # Handle --migrate-tasklist: normalize a local backlog into markdown checklist format
    if args.migrate_tasklist:
        try:
            source_path = Path(args.migrate_tasklist)
            output_path = Path(args.tasklist)
            result = _migrate_local_backlog(source_path=source_path, output_path=output_path)
            print("Tasklist migration complete:")
            print(f"  Source: {result['source_path']}")
            print(f"  Output: {result['output_path']}")
            print(
                f"  Tasks: {result['task_count']} total "
                f"({result['pending_count']} pending, {result['completed_count']} completed)"
            )
            print()
            print("Next step:")
            print("  millstone")
            sys.exit(0)
        except Exception as e:
            print(f"Error migrating tasklist: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --clear-sessions: clear stored session IDs and exit
    if args.clear_sessions:
        # Minimal orchestrator for clear-sessions - just needs work directory
        orchestrator = Orchestrator(
            task="clear-sessions",  # Dummy task to avoid tasklist requirement
            dry_run=False,
            quiet=True,  # Suppress startup banner for utility command
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            if orchestrator.clear_sessions():
                print("Session IDs cleared from .millstone/state.json")
            else:
                print("No session IDs to clear (state file not found or no sessions stored).")
            sys.exit(0)
        except Exception as e:
            print(f"Error clearing sessions: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --eval: run tests and exit (before tasklist check since it doesn't need tasklist)
    if args.eval:
        # Minimal orchestrator for eval - just needs work directory
        orchestrator = Orchestrator(
            task="eval",  # Dummy task to avoid tasklist requirement
            dry_run=False,
            eval_scripts=eval_scripts,
            quiet=True,  # Suppress startup banner for utility command
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            eval_result = orchestrator.run_eval(coverage=args.cov)
            sys.exit(0 if eval_result.get("_passed", False) else 1)
        except Exception as e:
            print(f"Error running eval: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --eval-compare: compare eval results and exit
    if args.eval_compare:
        # Minimal orchestrator for eval-compare - just needs work directory
        orchestrator = Orchestrator(
            task="eval-compare",  # Dummy task to avoid tasklist requirement
            dry_run=False,
            quiet=True,  # Suppress startup banner for utility command
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            result = orchestrator.compare_evals()
            sys.exit(1 if result.get("_has_regressions", False) else 0)
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"Error comparing evals: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --eval-summary: show cost-normalized improvement summary
    if args.eval_summary:
        # Minimal orchestrator for eval-summary - just needs work directory
        orchestrator = Orchestrator(
            task="eval-summary",  # Dummy task to avoid tasklist requirement
            dry_run=False,
            quiet=True,  # Suppress startup banner for utility command
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            orchestrator.print_eval_summary()
            sys.exit(0)
        except Exception as e:
            print(f"Error showing eval summary: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --metrics-report: generate review metrics summary
    if args.metrics_report:
        # Minimal orchestrator for metrics-report - just needs work directory
        orchestrator = Orchestrator(
            task="metrics-report",  # Dummy task to avoid tasklist requirement
            dry_run=False,
            quiet=True,  # Suppress startup banner for utility command
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            orchestrator.print_metrics_report()
            sys.exit(0)
        except Exception as e:
            print(f"Error showing metrics report: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --analyze-tasklist or --status: analyze tasklist and report statistics
    if args.analyze_tasklist or args.status:
        # Orchestrator needs tasklist path to analyze
        orchestrator = Orchestrator(
            tasklist=args.tasklist,
            max_tasks=args.max_tasks,
            dry_run=False,
            quiet=True,  # Suppress startup banner for utility command
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            orchestrator.analyze_tasklist()
            sys.exit(0)
        except Exception as e:
            print(f"Error analyzing tasklist: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --split-task: analyze a task and suggest subtasks
    if args.split_task is not None:
        using_remote_provider = config.get("tasklist_provider", "file") != "file"
        if using_remote_provider:
            print(
                "Task splitting is not supported for remote providers.",
                file=sys.stderr,
            )
            print(
                "Use your provider's native interface to manage tasks.",
                file=sys.stderr,
            )
            sys.exit(1)
        orchestrator = Orchestrator(
            tasklist=args.tasklist,
            dry_run=False,
            cli=args.cli,
            cli_analyzer=args.cli_analyzer,
            model_analyzer=args.model_analyzer,
            role_efforts=role_efforts,
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            result = orchestrator.split_task(task_number=args.split_task)
            sys.exit(0 if result.get("success", False) else 1)
        except Exception as e:
            print(f"Error splitting task: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle --review-design: review a design document and exit
    if args.review_design:
        # Minimal orchestrator for review-design - just needs work directory
        orchestrator = Orchestrator(
            role_efforts=role_efforts,
            task="review-design",  # Dummy task to avoid tasklist requirement
            dry_run=False,
            profile=config.get("profile", "dev_implementation"),
            cli=args.cli,
            cli_reviewer=args.cli_reviewer,
            model_reviewer=args.model_reviewer,
            cli_sanity=args.cli_sanity,
            log_verbosity=log_verbosity,
            log_diff_mode=log_diff_mode,
            verbose_header=verbose_header,
        )
        try:
            result = orchestrator.review_design(design_path=args.review_design)
            sys.exit(0 if result.get("approved", False) else 1)
        except Exception as e:
            print(f"Error reviewing design: {e}", file=sys.stderr)
            sys.exit(1)

    # Handle outer-loop pipeline commands: --analyze, --design, --plan, --deliver, --cycle
    if any([args.analyze, args.design, args.plan, args.deliver, args.cycle]):
        from millstone.loops.pipeline.cli import (
            build_pipeline_from_args,
            resolve_cycle_pipeline,
        )
        from millstone.loops.pipeline.executor import PipelineExecutor

        using_remote_provider = config.get("tasklist_provider", "file") != "file"

        # Bootstrap tasklist file for --deliver (file provider only)
        if args.deliver and not using_remote_provider:
            _ensure_tasklist_file(Path.cwd() / args.tasklist)

        # Determine whether we need a full orchestrator (with tasklist, execution
        # capabilities) or a minimal one (just outer-loop agent calls).
        # Full orchestrator is needed when pipeline includes plan or execute stages,
        # or for --deliver/--cycle which always chain through execution.
        # --plan always needs full because it writes tasks into the tasklist.
        _through = args.through
        if _through is None and args.complete:
            _through = "execute"
        needs_full = args.plan or args.deliver or args.cycle or _through in ("plan", "execute")

        _on_eval_regression = (
            args.on_eval_regression
            if args.on_eval_regression is not None
            else config.get("on_eval_regression")
        )

        # Resolve approval gates — used by both orchestrator constructors
        # (for MCP staging decisions) and the pipeline executor (for halts).
        if args.no_approve:
            _approve_opportunities = False
            _approve_designs = False
            _approve_plans = False
        else:
            _approve_opportunities = config.get("approve_opportunities", True)
            _approve_designs = config.get("approve_designs", True)
            _approve_plans = config.get("approve_plans", True)

        if needs_full:
            # Ensure tasklist file exists for file providers
            if not using_remote_provider and not args.deliver:
                _ensure_tasklist_file(Path.cwd() / args.tasklist)
            review_designs = config.get("review_designs", True)
            orchestrator = Orchestrator(
                max_cycles=args.max_cycles,
                required_approvals=args.required_approvals,
                allow_tasklist_fix=args.allow_tasklist_fix,
                max_cycles_locked=max_cycles_flag_provided,
                loc_threshold=args.loc_threshold,
                tasklist=args.tasklist,
                roadmap=args.roadmap,
                max_tasks=args.max_tasks,
                dry_run=args.dry_run,
                prompts_dir=prompts_dir,
                compact_threshold=args.compact_threshold,
                eval_on_commit=args.eval_on_commit,
                auto_rollback=args.auto_rollback,
                on_eval_regression=_on_eval_regression,
                eval_scripts=eval_scripts,
                eval_on_task=args.eval_on_task,
                skip_eval=args.skip_eval,
                review_designs=review_designs,
                approve_opportunities=_approve_opportunities,
                approve_designs=_approve_designs,
                approve_plans=_approve_plans,
                no_approve=args.no_approve,
                approve_high_risk=args.approve_high_risk,
                approve_effects=args.approve_effects,
                profile=config.get("profile", "dev_implementation"),
                cli=args.cli,
                cli_builder=args.cli_builder,
                cli_reviewer=args.cli_reviewer,
                model_builder=args.model_builder,
                model_reviewer=args.model_reviewer,
                cli_sanity=args.cli_sanity,
                cli_analyzer=args.cli_analyzer,
                model_analyzer=args.model_analyzer,
                role_efforts=role_efforts,
                codex_yolo=args.codex_yolo,
                log_verbosity=log_verbosity,
                log_diff_mode=log_diff_mode,
                verbose_header=verbose_header,
            )
        else:
            # Minimal orchestrator — analyze-only or design-only (no --through)
            orchestrator = Orchestrator(
                task=args.analyze and "analyze" or "design",
                dry_run=False,
                max_cycles=args.max_cycles,
                max_cycles_locked=max_cycles_flag_provided,
                review_designs=config.get("review_designs", True),
                on_eval_regression=_on_eval_regression,
                approve_opportunities=_approve_opportunities,
                approve_designs=_approve_designs,
                approve_plans=_approve_plans,
                no_approve=args.no_approve,
                approve_high_risk=args.approve_high_risk,
                approve_effects=args.approve_effects,
                profile=config.get("profile", "dev_implementation"),
                cli=args.cli,
                cli_builder=args.cli_builder,
                cli_reviewer=args.cli_reviewer,
                model_builder=args.model_builder,
                model_reviewer=args.model_reviewer,
                cli_analyzer=args.cli_analyzer,
                model_analyzer=args.model_analyzer,
                role_efforts=role_efforts,
                cli_sanity=args.cli_sanity,
                codex_yolo=args.codex_yolo,
                log_verbosity=log_verbosity,
                log_diff_mode=log_diff_mode,
                verbose_header=verbose_header,
            )

        try:
            if args.cycle:
                pipeline, items = resolve_cycle_pipeline(
                    orchestrator,
                    config,
                    no_approve=args.no_approve,
                    issues_file=getattr(args, "issues", None),
                )
            else:
                pipeline, items = build_pipeline_from_args(args, config, orchestrator)

            executor = PipelineExecutor(pipeline, orchestrator, enforce_gates=not args.no_approve)
            sys.exit(executor.run(initial_items=items))
        except (PreflightError, AgentExecutionError) as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"Error running pipeline: {e}", file=sys.stderr)
            sys.exit(1)

    # Early check for missing tasklist when no task is specified (or when --compact is used)
    # This provides a helpful usage message before any setup occurs.
    # Skip when using a remote tasklist provider (e.g. MCP) — no local file required.
    _using_remote_provider = config.get("tasklist_provider", "file") != "file"
    if (not args.task or args.compact) and not _using_remote_provider:
        tasklist_path = Path.cwd() / args.tasklist
        if not tasklist_path.exists():
            print(f"Error: Tasklist file not found: {tasklist_path}", file=sys.stderr)
            print(file=sys.stderr)
            print("To get started, either:", file=sys.stderr)
            print(
                f"  1. Create {args.tasklist} with tasks in markdown checkbox format:",
                file=sys.stderr,
            )
            print("       - [ ] First task to complete", file=sys.stderr)
            print("       - [ ] Second task to complete", file=sys.stderr)
            print(file=sys.stderr)
            print("  2. Specify a task directly:", file=sys.stderr)
            print("       python orchestrate.py --task 'implement feature X'", file=sys.stderr)
            print(file=sys.stderr)
            print("  3. Use a different tasklist file:", file=sys.stderr)
            print("       python orchestrate.py --tasklist path/to/tasks.md", file=sys.stderr)
            sys.exit(1)

    # Worktree control-plane enablement: if --shared-state-dir is set, this process
    # is a worker and must not re-enter the control plane even if config enables it.
    parallel_enabled = bool(args.worktrees)
    if args.shared_state_dir:
        parallel_enabled = False

    _review_designs = config.get("review_designs", True)
    if args.no_approve:
        _approve_opportunities = False
        _approve_designs = False
        _approve_plans = False
    else:
        _approve_opportunities = config.get("approve_opportunities", True)
        _approve_designs = config.get("approve_designs", True)
        _approve_plans = config.get("approve_plans", True)
    _on_eval_regression = (
        args.on_eval_regression
        if args.on_eval_regression is not None
        else config.get("on_eval_regression")
    )

    orchestrator = Orchestrator(
        max_cycles=args.max_cycles,
        required_approvals=args.required_approvals,
        allow_tasklist_fix=args.allow_tasklist_fix,
        max_cycles_locked=max_cycles_flag_provided,
        loc_threshold=args.loc_threshold,
        repo_dir=args.repo_dir,
        task=args.task,
        tasklist=args.tasklist,
        roadmap=args.roadmap,
        max_tasks=args.max_tasks,
        dry_run=args.dry_run,
        research=args.research,
        prompts_dir=prompts_dir,
        compact_threshold=args.compact_threshold,
        continue_run=args.continue_run,
        session_mode=args.session,
        eval_on_commit=args.eval_on_commit,
        auto_rollback=args.auto_rollback,
        on_eval_regression=_on_eval_regression,
        eval_scripts=eval_scripts,
        eval_on_task=args.eval_on_task,
        skip_eval=args.skip_eval,
        review_designs=_review_designs,
        approve_opportunities=_approve_opportunities,
        approve_designs=_approve_designs,
        approve_plans=_approve_plans,
        no_approve=args.no_approve,
        approve_high_risk=args.approve_high_risk,
        approve_effects=args.approve_effects,
        parallel_enabled=parallel_enabled,
        parallel_concurrency=args.concurrency,
        base_branch=args.base_branch,
        base_ref=args.base_ref,
        integration_branch=args.integration_branch,
        merge_strategy=args.merge_strategy,
        worktree_root=args.worktree_root,
        shared_state_dir=args.shared_state_dir,
        worker_verification=args.worker_verification,
        merge_max_retries=args.merge_max_retries,
        worktree_cleanup=args.worktree_cleanup,
        no_tasklist_edits=args.no_tasklist_edits,
        high_risk_concurrency=args.high_risk_concurrency,
        profile=config.get("profile", "dev_implementation"),
        cli=args.cli,
        cli_builder=args.cli_builder,
        cli_reviewer=args.cli_reviewer,
        model_builder=args.model_builder,
        model_reviewer=args.model_reviewer,
        cli_sanity=args.cli_sanity,
        cli_analyzer=args.cli_analyzer,
        model_analyzer=args.model_analyzer,
        role_efforts=role_efforts,
        cli_release_eng=args.cli_release_eng,
        cli_sre=args.cli_sre,
        codex_yolo=args.codex_yolo,
        log_verbosity=log_verbosity,
        log_diff_mode=log_diff_mode,
        verbose_header=verbose_header,
    )
    try:
        # Handle --compact: force compaction and exit
        if args.compact:
            if isinstance(orchestrator._outer_loop_manager.tasklist_provider, TkTasklistProvider):
                raise PreflightError("tk stores individual tickets and does not support --compact.")
            orchestrator.preflight_checks()
            orchestrator.completed_task_count = orchestrator.count_completed_tasks()
            if orchestrator.completed_task_count == 0:
                print("No completed tasks to compact.")
                sys.exit(0)
            success = orchestrator.run_compaction()
            sys.exit(0 if success else 1)

        # Handle --review-diff
        if args.review_diff:
            diff_path = Path(args.review_diff)
            if not diff_path.exists():
                print(f"Error: Diff file not found: {diff_path}", file=sys.stderr)
                sys.exit(1)
            diff_content = read_project_text(diff_path)
            result = orchestrator.run_review_diff(diff_content)
            print(result["output"])
            sys.exit(0 if result["approved"] else 1)

        # Handle --prepare-release
        if args.prepare_release:
            result = orchestrator.run_prepare_release()
            if result.get("dry_run"):
                sys.exit(0)
            if not result.get("tag"):
                error = result.get("error", "Release preparation did not create a tag.")
                print(f"Error: {error}", file=sys.stderr)
                sys.exit(1)
            print(f"Created git tag: {result['tag']}")
            sys.exit(0)

        # Handle --sre
        if args.sre:
            result = orchestrator.run_sre_diagnose()
            print(result["mitigation_plan"])
            sys.exit(0)

        sys.exit(orchestrator.run())
    except (PreflightError, AgentExecutionError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
