"""Tasklist provider for the native Markdown files used by wedow/ticket."""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from millstone.artifact_providers.base import TasklistProviderBase
from millstone.artifact_providers.registry import register_tasklist_provider_class
from millstone.artifacts.models import TasklistItem, TaskStatus
from millstone.artifacts.tasklist import TasklistManager

_TK_STATUS = {
    TaskStatus.todo: "open",
    TaskStatus.in_progress: "in_progress",
    TaskStatus.done: "closed",
}
_STATUS_FROM_TK = {value: key for key, value in _TK_STATUS.items()}
_TICKET_ID = re.compile(r"[a-zA-Z0-9_.-]+")
_FIELD = re.compile(r"(?m)^([a-z][a-z0-9_-]*):[ \t]*(.*)$")
_DESCRIPTION_FIELDS = {
    "design_ref": "design-ref",
    "opportunity_ref": "opportunity-ref",
    "risk": "Risk",
    "tests": "Tests",
    "criteria": "Criteria",
    "context": "Context",
}
_MANAGED_METADATA = re.compile(
    r"^[ \t]*-[ \t]*(?:design[-_]ref|opportunity[-_]ref|risk|tests?|criteria|success|acceptance|context):",
    re.IGNORECASE | re.MULTILINE,
)
_ACCEPTANCE = "## Acceptance Criteria"


def _native_status(status: TaskStatus) -> str:
    if status not in _TK_STATUS:
        raise ValueError("tk derives blocked status from unresolved dependencies")
    return _TK_STATUS[status]


@dataclass
class _Ticket:
    path: Path
    header: str
    fields: dict[str, str]
    title: str
    body: str

    @classmethod
    def read(cls, path: Path) -> _Ticket | None:
        if path.is_symlink():
            raise ValueError(f"tk ticket must be a regular file: {path}")
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        if not content.startswith("---\n"):
            return None  # Other Markdown, such as a README.
        header, delimiter, markdown = content[4:].partition("\n---\n")
        fields = dict(_FIELD.findall(header))
        if "id" not in fields:
            return None
        if not delimiter:
            raise ValueError(f"Missing closing front matter delimiter in {path}")
        if fields["id"] != path.stem or not _TICKET_ID.fullmatch(path.stem):
            raise ValueError(f"Invalid tk ticket ID in {path}")
        title, _, body = markdown.partition("\n")
        if not title.startswith("# ") or not title[2:].strip():
            raise ValueError(f"Missing tk ticket title in {path}")
        if fields.get("status") not in _STATUS_FROM_TK:
            raise ValueError(
                f"Invalid tk ticket status in {path}: expected open, in_progress or closed. Use deps for blocking."
            )
        return cls(path, header, fields, title[2:], body)

    def values(self, key: str) -> set[str]:
        # tk writes dependencies and tags as inline, comma-separated lists.
        return {
            item.strip() for item in self.fields.get(key, "").strip("[]").split(",") if item.strip()
        }

    def render(self, status: str, title: str, body: str) -> str:
        header = re.sub(r"(?m)^status:[^\n]*", f"status: {status}", self.header, count=1)
        return f"---\n{header}\n---\n# {title}\n{body}"


def _updated_body(item: TasklistItem, original: str) -> str:
    # Edit Millstone metadata in the description and the native acceptance section.
    # Preserve the prose, design, and notes that tk users have added independently.
    sections = re.split(r"(?m)(?=^## )", original)
    description = "\n".join(
        line for line in sections[0].splitlines() if not _MANAGED_METADATA.match(line)
    ).strip()
    metadata = [
        f"- {label}: {getattr(item, key)}"
        for key, label in _DESCRIPTION_FIELDS.items()
        if getattr(item, key)
    ]
    parts = [part for part in (description, "\n".join(metadata)) if part]
    acceptance = ""
    if item.acceptance_criteria:
        criteria = "\n".join(f"- {criterion}" for criterion in item.acceptance_criteria)
        acceptance = f"{_ACCEPTANCE}\n\n{criteria}"
    for section in sections[1:]:
        if section.partition("\n")[0].strip() == _ACCEPTANCE:
            if acceptance:
                parts.append(acceptance)
                acceptance = ""
        else:
            parts.append(section.strip())
    if acceptance:
        parts.append(acceptance)
    return "\n" + "\n\n".join(parts) + "\n" if parts else "\n"


def _write_ticket(path: Path, content: str, *, create: bool = False) -> None:
    fd, temp_name = tempfile.mkstemp(dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        if create:
            # Publish the complete file without replacing a ticket of the same ID.
            os.link(temp_path, path)
        else:
            temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


class TkTasklistProvider(TasklistProviderBase):
    """Read and manage the same files the tk CLI sees."""

    def __init__(self, path: Path, *, filters: dict[str, Any] | None = None) -> None:
        self.path = path.resolve()
        filters = filters or {}
        self._labels = set(filters.get("labels") or [])
        self._assignees = set(filters.get("assignees") or [])
        if any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", tag) for tag in self._labels):
            raise ValueError(
                "tk tags must contain only letters, digits, dots, underscores or hyphens"
            )
        if any(not name.strip() or "\r" in name or "\n" in name for name in self._assignees):
            raise ValueError("tk assignees must be nonempty single-line names")
        self._metadata_parser = TasklistManager(repo_dir=self.path, tasklist="unused")

    @classmethod
    def from_config(cls, options: dict[str, Any]) -> TkTasklistProvider:
        repo_dir = Path(options.get("repo_dir") or Path.cwd())
        tickets_dir = options.get("tickets_dir") or os.environ.get("TICKETS_DIR") or ".tickets"
        return cls(repo_dir / tickets_dir, filters=options.get("filter"))

    def for_draft(self, path: Path) -> TkTasklistProvider:
        return TkTasklistProvider(
            path, filters={"labels": self._labels, "assignees": self._assignees}
        )

    def _tickets(self) -> dict[str, _Ticket]:
        tickets = {}
        pending = self.path / ".millstone-publishing"
        if pending.exists():
            raise ValueError("Incomplete tk publication. Resume the approved plan with --continue.")
        for path in self.path.glob("*.md"):
            if ticket := _Ticket.read(path):
                tickets[path.stem] = ticket
        if pending.exists():
            raise ValueError("tk publication in progress. Retry after it finishes.")
        return tickets

    def _matches_filter(self, ticket: _Ticket) -> bool:
        return (not self._labels or bool(self._labels & ticket.values("tags"))) and (
            not self._assignees or ticket.fields.get("assignee") in self._assignees
        )

    def _to_item(self, ticket: _Ticket, closed: set[str]) -> TasklistItem:
        status = _STATUS_FROM_TK[ticket.fields["status"]]
        if status != TaskStatus.done and ticket.values("deps") - closed:
            status = TaskStatus.blocked
        sections = re.split(r"(?m)(?=^## )", ticket.body)
        metadata = self._metadata_parser._parse_task_metadata(ticket.title + "\n" + sections[0])
        acceptance = metadata["acceptance_criteria"]
        for section in sections[1:]:
            heading, _, text = section.partition("\n")
            if heading.strip() == _ACCEPTANCE and text.strip():
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                acceptance = (
                    [line[2:] for line in lines]
                    if all(line.startswith("- ") for line in lines)
                    else [text.strip()]
                )
                break
        return TasklistItem(
            ticket.path.stem,
            ticket.title,
            status,
            design_ref=metadata["design_ref"],
            opportunity_ref=metadata["opportunity_ref"],
            risk=metadata["risk"],
            tests=metadata["tests"],
            criteria=metadata["criteria"],
            context=metadata["context_file"] or metadata["context"],
            acceptance_criteria=acceptance,
            raw=ticket.body.strip() or None,
            dependency_ids=sorted(ticket.values("deps")),
        )

    @staticmethod
    def _closed_ids(tickets: dict[str, _Ticket]) -> set[str]:
        return {
            ticket_id
            for ticket_id, ticket in tickets.items()
            if ticket.fields["status"] == "closed"
        }

    def list_tasks(self) -> list[TasklistItem]:
        tickets = self._tickets()
        closed = self._closed_ids(tickets)

        def sort_key(ticket: _Ticket) -> tuple[int, str]:
            priority = ticket.fields.get("priority", "2")
            return (int(priority) if priority in ("0", "1", "2", "3", "4") else 2, ticket.path.stem)

        return [
            self._to_item(ticket, closed)
            for ticket in sorted(tickets.values(), key=sort_key)
            if self._matches_filter(ticket)
        ]

    def list_ready_tasks(self) -> list[TasklistItem]:
        return [
            task
            for task in self.list_tasks()
            if task.status in (TaskStatus.todo, TaskStatus.in_progress)
        ]

    def get_task(self, task_id: str) -> TasklistItem | None:
        if not _TICKET_ID.fullmatch(task_id):
            return None
        tickets = self._tickets()
        ticket = tickets.get(task_id)
        return self._to_item(ticket, self._closed_ids(tickets)) if ticket else None

    def write_candidate(
        self, key: str, title: str, body: str, priority: int, deps: list[str]
    ) -> None:
        """Serialize a validated planning record with native priority and dependencies."""
        if not _TICKET_ID.fullmatch(key) or any(not _TICKET_ID.fullmatch(d) for d in deps):
            raise ValueError("Invalid tk ID")
        fields = self._metadata_parser._parse_task_metadata(body)
        self.append_tasks(
            [
                TasklistItem(
                    key,
                    title,
                    TaskStatus.todo,
                    raw=body,
                    dependency_ids=deps,
                    tests=fields.get("tests"),
                    risk=fields.get("risk"),
                    criteria=fields.get("criteria"),
                    context=fields.get("context"),
                )
            ],
            priority=priority,
        )

    def append_tasks(self, tasks: list[TasklistItem], *, priority: int = 2) -> None:
        for task in tasks:
            task.validate()
            _native_status(task.status)
        if not tasks:
            return
        self.path.mkdir(parents=True, exist_ok=True)
        created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tags = f"tags: [{', '.join(sorted(self._labels))}]\n" if self._labels else ""
        assignee = f"assignee: {min(self._assignees)}\n" if self._assignees else ""
        pending = {}
        for task in tasks:
            title = " ".join(task.title.splitlines()).strip()
            content = (
                f"---\nid: {task.task_id}\nstatus: {_native_status(task.status)}\n"
                f"deps: [{', '.join(task.dependency_ids)}]\nlinks: []\ncreated: {created}\ntype: task\npriority: {priority}\n"
                f"{assignee}{tags}---\n# {title}\n{_updated_body(task, task.raw or '')}"
            )
            path = self.path / f"{task.task_id}.md"
            if path in pending or path.exists() or path.is_symlink():
                raise FileExistsError(f"tk ticket already exists: {task.task_id}")
            pending[path] = content
        written = []
        try:
            for path, content in pending.items():
                _write_ticket(path, content, create=True)
                written.append(path)
        except OSError:
            for path in written:
                with contextlib.suppress(OSError, UnicodeError):
                    if not path.is_symlink() and path.read_text(encoding="utf-8") == pending[path]:
                        path.unlink()
            raise

    def _require_ticket(self, task_id: str) -> _Ticket:
        if _TICKET_ID.fullmatch(task_id) and (ticket := _Ticket.read(self.path / f"{task_id}.md")):
            return ticket
        raise KeyError(f"tk ticket not found: {task_id!r}")

    def update_task(self, task: TasklistItem) -> None:
        ticket = self._require_ticket(task.task_id)
        title = " ".join(task.title.splitlines()).strip()
        if not title:
            raise ValueError("tk ticket title must not be empty")
        status = (
            ticket.fields["status"]
            if task.status == TaskStatus.blocked
            else _native_status(task.status)
        )
        body = _updated_body(task, ticket.body if task.raw is None else task.raw)
        _write_ticket(ticket.path, ticket.render(status, title, body))

    def update_task_status(self, task_id: str, status: TaskStatus) -> None:
        ticket = self._require_ticket(task_id)
        native = _native_status(status)
        if ticket.fields["status"] != native:
            _write_ticket(ticket.path, ticket.render(native, ticket.title, ticket.body))

    def get_snapshot(self) -> str:
        return json.dumps({"task_ids": sorted(task.task_id for task in self.list_tasks())})

    def restore_snapshot(self, content: str, *, created_task_ids: set[str] | None = None) -> None:
        """Remove newly created tickets in scope without rewinding existing tickets."""
        values = json.loads(content)
        ids = values.get("task_ids") if isinstance(values, dict) else None
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise ValueError("invalid tk tasklist snapshot")
        current = {task.task_id for task in self.list_tasks()}
        added = current - set(ids)
        if created_task_ids is not None:
            added &= created_task_ids
        for task_id in added:
            self._require_ticket(task_id).path.unlink()

    def get_prompt_placeholders(self) -> dict[str, str]:
        location = f"the tk ticket directory `{self.path}`"
        labels = (
            f" Include the tags `{','.join(sorted(self._labels))}` on each new ticket."
            if self._labels
            else ""
        )
        assignee = (
            f" Assign each new ticket to `{min(self._assignees)}`." if self._assignees else ""
        )
        return {
            "TASKLIST_READ_INSTRUCTIONS": (
                f"Read ticket Markdown files in {location}. Use the selected ticket's full ID. "
                "Ready tickets are open or in progress with all dependencies closed, ordered "
                "by priority and then ID."
            ),
            "TASKLIST_COMPLETE_INSTRUCTIONS": (
                "Leave ticket status unchanged during implementation. Millstone closes the selected "
                "ticket after approval."
            ),
            "TASKLIST_APPEND_INSTRUCTIONS": (
                f"Create a separate ticket per task in {location}, for example with `tk create` "
                "using that directory as TICKETS_DIR. Put the required task metadata bullets in "
                f"the ticket description. Use `tk dep` for blocking dependencies.{labels}{assignee}"
            ),
            "TASKLIST_UPDATE_INSTRUCTIONS": (
                f"Edit the specified ticket's Markdown in place in {location}. Preserve its ID "
                "and dependencies."
            ),
        }


register_tasklist_provider_class("tk", TkTasklistProvider)
