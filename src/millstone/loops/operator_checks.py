"""Explicit human prerequisites, independent of plan and code review approval."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from millstone.utils import replace_project_bytes


class OperatorChecks:
    def __init__(self, work_dir: Path):
        self.path = work_dir / "prerequisites"

    def register(self, destination: Path, digest: str, checklist: dict) -> None:
        dependencies = checklist.get("dependencies", {})
        for gate in checklist.get("prerequisites", []):
            blocked = set(gate["blocks"])
            # The planner contract requires prerequisite tasks first.
            for key, deps in dependencies.items():
                if blocked.intersection(deps):
                    blocked.add(key)
            record = {
                "destination": str(destination.resolve()),
                "plan": digest,
                "action": gate["action"],
                "blocks": sorted(blocked),
            }
            data = json.dumps(record, sort_keys=True).encode()
            token = sha256(data).hexdigest()[:16]
            replace_project_bytes(self.path / f"{token}.json", data)

    def pending(self, destination: Path) -> dict[str, dict]:
        result = {}
        for path in self.path.glob("*.json"):
            if (self.path / f"{path.stem}.confirmed").exists():
                continue
            data = path.read_bytes()
            if sha256(data).hexdigest()[:16] != path.stem:
                raise ValueError(f"Operator prerequisite changed: {path}")
            record = json.loads(data)
            if record["destination"] == str(destination.resolve()):
                result[path.stem] = record
        return result

    def confirm(self, token: str) -> str:
        if not re.fullmatch("[0-9a-f]{16}", token):
            raise ValueError("Invalid prerequisite ID")
        path = self.path / f"{token}.json"
        if not path.is_file():
            raise ValueError(f"Unknown prerequisite: {token}")
        data = path.read_bytes()
        if sha256(data).hexdigest()[:16] != token:
            raise ValueError("Operator prerequisite changed")
        stamp = datetime.now(timezone.utc).isoformat()
        replace_project_bytes(self.path / f"{token}.confirmed", stamp.encode())
        return json.loads(data)["action"]
