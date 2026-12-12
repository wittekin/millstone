"""Run-owned local plan candidates and retryable publication."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from millstone.artifact_providers.file import FileTasklistProvider
from millstone.artifact_providers.tk import TkTasklistProvider, _write_ticket
from millstone.loops.operator_checks import OperatorChecks
from millstone.policy.schemas import parse_review_json
from millstone.runtime.locks import AdvisoryLock
from millstone.utils import replace_project_bytes

LocalQueue = FileTasklistProvider | TkTasklistProvider


def pending_publication(result: dict) -> dict:
    """Keep legacy and pipeline checkpoints on the same publication contract."""
    entry = {
        "type": "tasks",
        "staging_file": result["staging_file"],
        "last_synced_index": 0,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if result.get("approved_task_ids") is not None:
        entry["approved_task_ids"] = result["approved_task_ids"]
    if result.get("draft_digest"):
        entry.update(type="local_tasks", draft_digest=result["draft_digest"])
    return entry


class PlanDraft:
    def __init__(self, root: Path, live: LocalQueue):
        if root.is_symlink():
            raise ValueError("A plan directory cannot be a symbolic link")
        self.root = root
        self.live = live
        self.queue: LocalQueue
        revision = root / "current"
        if revision.exists():
            name = revision.read_text()
            if not re.fullmatch(r"[0-9a-f]{32}", name):
                raise ValueError("Invalid draft revision")
            root = root / name
        if root.is_symlink():
            raise ValueError("A plan revision cannot be a symbolic link")
        self.revision = root
        if isinstance(live, TkTasklistProvider):
            self.queue = live.for_draft(root / "tickets")
        else:
            self.queue = FileTasklistProvider(root / "tasks.md")

    @classmethod
    def create(cls, work_dir: Path, live: LocalQueue) -> PlanDraft:
        draft = cls(work_dir / "plans" / uuid4().hex, live)
        draft.root.mkdir(parents=True)
        if isinstance(live, TkTasklistProvider):
            draft.queue.path.mkdir()
        else:
            draft.queue.path.touch()
        return draft

    @property
    def instructions(self) -> str:
        return """Return the complete proposed plan as one JSON object only. Work read-only.
Millstone writes the candidate files. Return this JSON format:
{"tasks":[{"id":"task-id","title":"Task title","description":"Scope and boundaries",
"status":"open","priority":2,"deps":[],"loc":80,"tests":"Specific test",
"risk":"low","criteria":"Observable result","context":"Relevant paths and contracts"}],
"prerequisites":[{"action":"Required human action","blocks":["task-id"]}],
"post_release":["Manual verification after release"]}
Use unique lowercase task IDs (letters, digits, dash or underscore, at most 40 characters).
Use one line per field. Order dependencies before dependents. Keep IDs stable on revision.
Native tk statuses are open, in_progress and closed. New tasks must be open. Express blocking
only through deps (earlier candidate IDs or existing tk tickets) or prerequisites (actions requiring human confirmation).
Use empty arrays where appropriate. Include every retained task in each response."""

    def checklist(self) -> dict:
        path = self.revision / "operators.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def accept_response(self, response: str) -> None:
        """Validate the whole envelope before switching the current revision."""
        data = parse_review_json(response)
        if not data or not isinstance(data.get("tasks"), list) or not data["tasks"]:
            raise ValueError("Expected a JSON object containing a nonempty tasks array")
        folder = self.root / uuid4().hex
        folder.mkdir()
        candidate = PlanDraft(folder, self.live)
        graph: dict[str, list[str]] = {}
        reserved = {t.task_id for t in self.live.list_tasks()}
        known_deps = reserved.copy() if isinstance(self.live, TkTasklistProvider) else set()
        blocks = []
        for row in data["tasks"]:
            if not isinstance(row, dict):
                raise ValueError("Each proposed task must be an object")
            key = row.get("id")
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[a-z0-9_-]{1,40}", key)
                or key in graph
                or key in reserved
            ):
                raise ValueError(f"Invalid or duplicate task ID {key!r}")
            if row.get("status", "open") != "open":
                raise ValueError(
                    f"{key}: invalid new status {row.get('status')!r}. tk supports open, in_progress and closed. Use open and deps for new tasks."
                )
            for field in ("title", "description", "tests", "risk", "criteria", "context"):
                value = row.get(field)
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or len(value.splitlines()) != 1
                    or value != value.strip()
                ):
                    raise ValueError(f"{key}: expected nonempty single-line {field}")
            priority = row.get("priority", 2)
            if (
                type(priority) is not int
                or priority not in range(5)
                or type(row.get("loc")) is not int
                or row["loc"] <= 0
            ):
                raise ValueError(f"{key}: expected priority 0-4 and positive integer loc")
            deps = row.get("deps", [])
            if not isinstance(deps, list) or any(
                not isinstance(dep, str) or dep not in known_deps for dep in deps
            ):
                raise ValueError(f"{key}: deps must refer to earlier tasks")
            graph[key] = deps
            known_deps.add(key)
            body = (
                f"{row['description']}\n  - Est. LoC: {row['loc']}\n  - Tests: {row['tests']}\n"
                f"  - Risk: {row['risk']}\n  - Criteria: {row['criteria']}\n  - Context: {row['context']}"
            )
            if isinstance(candidate.queue, TkTasklistProvider):
                candidate.queue.write_candidate(key, row["title"], body, priority, deps)
            else:
                blocks.append(f"- [ ] **{row['title']}**: {body}\n  - ID: {key}\n")
        if blocks:
            candidate.queue.path.write_text("\n".join(blocks), encoding="utf-8")
        gates = data.get("prerequisites", [])
        after = data.get("post_release", [])
        if (
            not isinstance(gates, list)
            or not isinstance(after, list)
            or any(not isinstance(a, str) or not a.strip() for a in after)
        ):
            raise ValueError("Expected prerequisites and post_release arrays")
        for gate in gates:
            if (
                not isinstance(gate, dict)
                or not isinstance(gate.get("action"), str)
                or not gate["action"].strip()
                or not isinstance(gate.get("blocks"), list)
                or not gate["blocks"]
                or any(not isinstance(i, str) or i not in graph for i in gate["blocks"])
            ):
                raise ValueError("Each prerequisite must name an action and the IDs it blocks")
        checklist = {"prerequisites": gates, "post_release": after, "dependencies": graph}
        (folder / "operators.json").write_text(json.dumps(checklist, indent=2), encoding="utf-8")
        if {t.task_id for t in candidate.queue.list_tasks()} != set(graph):
            raise ValueError("Candidate task IDs did not round-trip through the provider")
        replace_project_bytes(self.root / "current", folder.name.encode())
        self.revision, self.queue = folder, candidate.queue

    def fingerprint(self) -> str:
        if self.queue.path.is_symlink():
            raise ValueError("Candidate queue must not be a symbolic link")
        paths = (
            [self.queue.path]
            if isinstance(self.queue, FileTasklistProvider)
            else sorted(self.queue.path.glob("*.md"))
        )
        contents = {}
        for path in paths:
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Invalid candidate file: {path}")
            contents[path.name] = sha256(path.read_bytes()).hexdigest()
        return sha256(
            json.dumps([str(self.live.path.resolve()), contents, self.checklist()]).encode()
        ).hexdigest()

    def publish(self, digest: str, ids: list[str]) -> None:
        with AdvisoryLock(self.root.parent / "publish.lock"):
            if self.fingerprint() != digest:
                raise ValueError("Plan content or destination changed after review. Replan.")
            tasks = self.queue.list_tasks()
            if sorted(t.task_id for t in tasks) != sorted(ids) or not ids:
                raise ValueError("Draft does not match approved task IDs")
            receipt = self.root / "published"
            if receipt.exists():
                if receipt.read_text() != digest:
                    raise ValueError("Publication receipt does not match this plan")
                return
            if isinstance(self.live, TkTasklistProvider):
                self._publish_tickets(digest, ids)
            else:
                self._publish_markdown(digest, ids)
            replace_project_bytes(receipt, digest.encode())

    def _publish_tickets(self, digest: str, ids: list[str]) -> None:
        directory = self.live.path
        directory.mkdir(parents=True, exist_ok=True)
        marker = directory / ".millstone-publishing"
        journal = self.root / "publishing"
        token = f"{self.root.name}:{digest}"
        retry = journal.exists() and journal.read_text() == token
        if marker.exists() and marker.read_text() != token:
            raise ValueError("Another tk plan is being published")
        batch = {
            directory / f"{key}.md": (self.queue.path / f"{key}.md").read_bytes() for key in ids
        }
        if len(batch) != len(ids) or self.fingerprint() != digest:
            raise ValueError("Invalid or changed tk batch")
        for target, content in batch.items():
            if target.is_symlink() or (
                target.exists() and (not retry or target.read_bytes() != content)
            ):
                raise ValueError(f"Existing ticket conflicts with approved plan: {target}")
        OperatorChecks(self.root.parent.parent).register(self.live.path, digest, self.checklist())
        if not retry:
            replace_project_bytes(journal, token.encode())
        if not marker.exists():
            _write_ticket(marker, token, create=True)
        for target, content in batch.items():
            if not target.exists():
                _write_ticket(target, content.decode("utf-8"), create=True)
            if target.is_symlink() or target.read_bytes() != content:
                raise ValueError(f"Ticket changed during publication: {target}")
        marker.unlink()

    def _publish_markdown(self, digest: str, ids: list[str]) -> None:
        path = self.live.path
        original = path.read_bytes() if path.exists() else b""
        addition = self.queue.path.read_bytes()
        if self.fingerprint() != digest:
            raise ValueError("Draft changed during publication")
        journal = self.root / "publishing"
        existing = {task.task_id: task for task in self.live.list_tasks()}
        if set(ids).intersection(existing):
            if (
                journal.exists()
                and journal.read_text() == digest
                and all(
                    task.task_id in existing and existing[task.task_id].raw == task.raw
                    for task in self.queue.list_tasks()
                )
            ):
                return
            raise ValueError("Approved task ID already exists in the backlog")
        OperatorChecks(self.root.parent.parent).register(path, digest, self.checklist())
        replace_project_bytes(journal, digest.encode())
        if (path.read_bytes() if path.exists() else b"") != original:
            raise ValueError("Backlog changed during publication. Retry.")
        replace_project_bytes(path, original + (b"\n\n" if original else b"") + addition)
