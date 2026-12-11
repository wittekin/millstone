# JSON Schema definitions used for structured CLI agent responses.
"""
Structured Output Schemas for Agent Communication

Defines JSON schemas for typed responses from CLI agents.
Providers pass them via --json-schema (Claude Code and Antigravity), --output-schema (Codex),
or inject them into the prompt (Gemini CLI).

Usage:
    from millstone.policy.schemas import REVIEW_DECISION_SCHEMA, get_schema_json

    # Get schema as JSON string for CLI flag
    schema_json = get_schema_json("review_decision")

    # Parse and validate response
    decision = parse_review_decision(agent_output)
"""

import json
import re
from dataclasses import dataclass
from enum import Enum


class ReviewStatus(str, Enum):
    """Review decision status."""

    APPROVED = "APPROVED"
    REQUEST_CHANGES = "REQUEST_CHANGES"
    TASK_IMPOSSIBLE = "TASK_IMPOSSIBLE"


class FindingSeverity(str, Enum):
    """Review finding severity level."""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    NIT = "nit"


class SanityStatus(str, Enum):
    """Sanity check status."""

    OK = "OK"
    HALT = "HALT"


class DesignReviewVerdict(str, Enum):
    """Design review verdict."""

    APPROVED = "APPROVED"
    NEEDS_REVISION = "NEEDS_REVISION"


# =============================================================================
# JSON Schemas
# =============================================================================
# These are JSON Schema definitions passed to CLI agents to enforce structure.
#
# Structured Output Requirements (OpenAI-compatible):
# 1. ALL objects must have "additionalProperties": false
# 2. ALL objects with "properties" must have "required" listing EVERY property key
# 3. No if/then/else conditionals
# See: https://platform.openai.com/docs/guides/structured-outputs

REVIEW_DECISION_SCHEMA = {
    # Note: Avoid JSON Schema conditionals (if/then/else) - not supported by all providers
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["APPROVED", "REQUEST_CHANGES", "TASK_IMPOSSIBLE"],
            "description": "The review decision",
        },
        "review": {"type": "string", "description": "Full review content (free-form text)"},
        "summary": {"type": "string", "description": "Brief summary of the review"},
        "findings": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "List of issues that must be addressed (include when REQUEST_CHANGES)",
        },
        "findings_by_severity": {
            "type": ["object", "null"],
            "properties": {
                "critical": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Critical issues that block merge",
                },
                "high": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "High priority issues",
                },
                "medium": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Medium priority issues",
                },
                "low": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Low priority issues",
                },
                "nit": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Nitpicks and style suggestions",
                },
            },
            "required": ["critical", "high", "medium", "low", "nit"],
            "additionalProperties": False,
            "description": "Findings grouped by severity level",
        },
        "impossible_condition": {
            "type": ["string", "null"],
            "description": "Exact constraint or contradiction that makes the selected task impossible",
        },
        "tasklist_fix_recommendation": {
            "type": ["string", "null"],
            "description": "Smallest tasklist change that would make the selected task satisfiable",
        },
    },
    "required": [
        "status",
        "review",
        "summary",
        "findings",
        "findings_by_severity",
        "impossible_condition",
        "tasklist_fix_recommendation",
    ],
    "additionalProperties": False,
}

SANITY_CHECK_SCHEMA = {
    # Note: Avoid JSON Schema conditionals (if/then/else) - not supported by all providers
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["OK", "HALT"],
            "description": "OK means no advisory concern. HALT adds an advisory flag.",
        },
        "reason": {
            "type": "string",
            "description": "Empty for OK. For HALT, describe the concern and its evidence.",
        },
    },
    "required": ["status", "reason"],
    "additionalProperties": False,
}

BUILDER_COMPLETION_SCHEMA = {
    # Note: Avoid JSON Schema conditionals (if/then/else) - not supported by all providers
    "type": "object",
    "properties": {
        "completed": {"type": "boolean", "description": "Whether the task was completed"},
        "summary": {"type": "string", "description": "Brief summary of what was done"},
        "files_changed": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of files that were modified",
        },
    },
    "required": ["completed", "summary", "files_changed"],
    "additionalProperties": False,
}

DESIGN_REVIEW_SCHEMA = {
    # Note: Avoid JSON Schema conditionals (if/then/else) - not supported by all providers
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["APPROVED", "NEEDS_REVISION"],
            "description": "The review verdict",
        },
        "strengths": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of design strengths",
        },
        "issues": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of issues that must be addressed",
        },
        "questions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Clarifying questions for the author",
        },
    },
    "required": ["verdict", "strengths", "issues", "questions"],
    "additionalProperties": False,
}

# Registry of all schemas
SCHEMAS = {
    "review_decision": REVIEW_DECISION_SCHEMA,
    "sanity_check": SANITY_CHECK_SCHEMA,
    "builder_completion": BUILDER_COMPLETION_SCHEMA,
    "design_review": DESIGN_REVIEW_SCHEMA,
}

TASK_REPAIR_PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Updated selected-task title"},
        "design_ref": {"type": ["string", "null"], "description": "Updated design reference"},
        "opportunity_ref": {
            "type": ["string", "null"],
            "description": "Updated opportunity reference",
        },
        "risk": {"type": ["string", "null"], "description": "Updated task risk level"},
        "tests": {"type": ["string", "null"], "description": "Updated test expectations"},
        "criteria": {
            "type": ["string", "null"],
            "description": "Updated single-line success or acceptance note",
        },
        "context": {"type": ["string", "null"], "description": "Updated task context"},
        "acceptance_criteria": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Updated acceptance-criteria list for the selected task",
        },
        "summary": {
            "type": "string",
            "description": "Short summary of the repaired task scope",
        },
    },
    "required": [
        "title",
        "design_ref",
        "opportunity_ref",
        "risk",
        "tests",
        "criteria",
        "context",
        "acceptance_criteria",
        "summary",
    ],
    "additionalProperties": False,
}

SCHEMAS["task_repair_proposal"] = TASK_REPAIR_PROPOSAL_SCHEMA


# =============================================================================
# Schema Utilities
# =============================================================================


def get_schema_json(schema_name: str) -> str:
    """Get a schema as a JSON string for CLI flags.

    Args:
        schema_name: One of "review_decision", "sanity_check", "builder_completion",
            "design_review"

    Returns:
        JSON string representation of the schema.

    Raises:
        ValueError: If schema_name is not recognized.
    """
    if schema_name not in SCHEMAS:
        available = ", ".join(SCHEMAS.keys())
        raise ValueError(f"Unknown schema: {schema_name}. Available: {available}")
    return json.dumps(SCHEMAS[schema_name], separators=(",", ":"))


def get_schema_path(schema_name: str, work_dir: str) -> str:
    """Write schema to a file and return the path.

    Some CLIs (like Codex) require a file path rather than inline JSON.
    This writes the schema to the work directory and returns the path.

    Args:
        schema_name: One of "review_decision", "sanity_check", "builder_completion",
            "design_review"
        work_dir: Path to .millstone work directory

    Returns:
        Path to the schema file.
    """
    from pathlib import Path

    schema_dir = Path(work_dir) / "schemas"
    schema_dir.mkdir(exist_ok=True)

    schema_file = schema_dir / f"{schema_name}.json"
    schema_file.write_text(json.dumps(SCHEMAS[schema_name], indent=2))

    return str(schema_file)


# =============================================================================
# Response Dataclasses
# =============================================================================


@dataclass
class ReviewDecision:
    """Parsed review decision from agent."""

    status: ReviewStatus
    review: str | None = None
    findings: list[str] | None = None
    findings_by_severity: dict[str, list[str]] | None = None
    summary: str | None = None
    impossible_condition: str | None = None
    tasklist_fix_recommendation: str | None = None

    @property
    def is_approved(self) -> bool:
        return self.status == ReviewStatus.APPROVED

    @property
    def findings_count(self) -> int:
        """Total count of all findings."""
        count = 0
        if self.findings:
            count += len(self.findings)
        if self.findings_by_severity:
            for severity_findings in self.findings_by_severity.values():
                count += len(severity_findings)
        return count

    def get_severity_counts(self) -> dict[str, int]:
        """Get count of findings by severity level."""
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "nit": 0}
        if self.findings_by_severity:
            for severity, findings in self.findings_by_severity.items():
                if severity in counts:
                    counts[severity] = len(findings)
        return counts


@dataclass
class SanityResult:
    """Parsed sanity check result from agent."""

    status: SanityStatus
    reason: str | None = None

    @property
    def should_halt(self) -> bool:
        return self.status == SanityStatus.HALT


@dataclass
class BuilderCompletion:
    """Parsed builder completion signal from agent."""

    completed: bool
    summary: str
    files_changed: list[str] | None = None


@dataclass
class DesignReviewResult:
    """Parsed design review result from agent."""

    verdict: DesignReviewVerdict
    strengths: list[str]
    issues: list[str]
    questions: list[str] | None = None

    @property
    def is_approved(self) -> bool:
        return self.verdict == DesignReviewVerdict.APPROVED


@dataclass
class TaskRepairProposal:
    """Structured repaired-task proposal emitted by the builder."""

    title: str
    design_ref: str | None = None
    opportunity_ref: str | None = None
    risk: str | None = None
    tests: str | None = None
    criteria: str | None = None
    context: str | None = None
    acceptance_criteria: list[str] | None = None
    summary: str | None = None


# =============================================================================
# Parsing Functions
# =============================================================================


def _unique_review_keys(pairs: list[tuple[str, object]]) -> dict:
    data: dict = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"Duplicate review field: {key}")
        data[key] = value
    return data


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def parse_review_json(output: str | None) -> dict | None:
    """Read a single JSON review object, optionally in one Markdown code block."""
    if not output:
        return None

    payload = output.strip()
    if not payload.startswith("{"):
        # Some providers wrap structured responses in a Markdown block and prose.
        # Do not select one verdict out of multiple blocks or an embedded example.
        match = re.fullmatch(
            r"[^{}`]*```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```[^{}`]*",
            payload,
            re.DOTALL | re.IGNORECASE,
        )
        if match is None:
            return None
        payload = match.group(1)

    try:
        data = json.loads(
            payload, object_pairs_hook=_unique_review_keys, parse_constant=_reject_json_constant
        )
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def is_string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def parse_review_decision(output: str) -> ReviewDecision | None:
    """Parse an explicit decision and validate any supplied review details."""
    data = parse_review_json(output)
    if data is None or data.get("status") not in tuple(ReviewStatus):
        return None
    if not isinstance(data.get("review"), str) or not isinstance(data.get("summary"), str):
        return None

    findings = data.get("findings")
    if findings is not None and not is_string_list(findings):
        return None
    grouped = data.get("findings_by_severity")
    if grouped is not None and (
        not isinstance(grouped, dict)
        or any(
            severity not in tuple(FindingSeverity) or not is_string_list(items)
            for severity, items in grouped.items()
        )
    ):
        return None
    impossible_condition = data.get("impossible_condition")
    recommendation = data.get("tasklist_fix_recommendation")
    if any(
        value is not None and not isinstance(value, str)
        for value in (impossible_condition, recommendation)
    ):
        return None

    return ReviewDecision(
        status=ReviewStatus(data["status"]),
        review=data["review"],
        summary=data["summary"],
        findings=findings,
        findings_by_severity=grouped,
        impossible_condition=impossible_condition,
        tasklist_fix_recommendation=recommendation,
    )


def parse_task_repair_proposal(output: str) -> TaskRepairProposal | None:
    """Parse a structured repaired-task proposal from agent output."""
    import re

    code_block_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", output, re.DOTALL)
    candidates: list[str] = []
    if code_block_match:
        candidates.append(code_block_match.group(1))

    depth = 0
    start = -1
    for i, char in enumerate(output):
        if char == "{":
            if depth == 0:
                start = i
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                candidates.append(output[start : i + 1])
                start = -1

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if "title" not in data or "acceptance_criteria" not in data:
            continue
        try:
            return TaskRepairProposal(
                title=data["title"],
                design_ref=data.get("design_ref"),
                opportunity_ref=data.get("opportunity_ref"),
                risk=data.get("risk"),
                tests=data.get("tests"),
                criteria=data.get("criteria"),
                context=data.get("context"),
                acceptance_criteria=data.get("acceptance_criteria"),
                summary=data.get("summary"),
            )
        except (KeyError, TypeError, ValueError):
            continue
    return None


def parse_sanity_result(output: str) -> SanityResult | None:
    """Parse sanity check result from agent output.

    Args:
        output: Raw agent output string

    Returns:
        SanityResult if parsed successfully, None otherwise.
    """
    import re

    # Try to extract JSON
    json_match = re.search(r'\{[^{}]*"status"\s*:\s*"(OK|HALT)"[^{}]*\}', output, re.DOTALL)
    if json_match:
        try:
            data = json.loads(json_match.group(0))
            return SanityResult(
                status=SanityStatus(data["status"]),
                reason=data.get("reason"),
            )
        except (json.JSONDecodeError, KeyError, ValueError):
            pass

    # Fallback: Check for HALT signals
    if re.search(r'"status"\s*:\s*"HALT"', output, re.IGNORECASE):
        reason_match = re.search(r'"reason"\s*:\s*"([^"]+)"', output)
        return SanityResult(
            status=SanityStatus.HALT, reason=reason_match.group(1) if reason_match else None
        )

    # Default to OK if no halt signal found
    return SanityResult(status=SanityStatus.OK)


def parse_builder_completion(output: str) -> BuilderCompletion | None:
    """Parse builder completion signal from agent output.

    Args:
        output: Raw agent output string

    Returns:
        BuilderCompletion if parsed successfully, None otherwise.
    """
    import re

    # Try to extract JSON
    json_match = re.search(
        r'\{[^{}]*"completed"\s*:\s*(true|false)[^{}]*\}', output, re.DOTALL | re.IGNORECASE
    )
    if json_match:
        try:
            data = json.loads(json_match.group(0))
            return BuilderCompletion(
                completed=data["completed"],
                summary=data.get("summary", ""),
                files_changed=data.get("files_changed"),
            )
        except (json.JSONDecodeError, KeyError, ValueError):
            pass

    return None


def parse_design_review(output: str | None) -> DesignReviewResult | None:
    """Parse a design verdict with strengths and issues."""
    data = parse_review_json(output)
    if data is None or data.get("verdict") not in tuple(DesignReviewVerdict):
        return None
    if not is_string_list(data.get("strengths")) or not is_string_list(data.get("issues")):
        return None
    questions = data.get("questions")
    if questions is not None and not is_string_list(questions):
        return None
    return DesignReviewResult(
        verdict=DesignReviewVerdict(data["verdict"]),
        strengths=data["strengths"],
        issues=data["issues"],
        questions=questions,
    )
