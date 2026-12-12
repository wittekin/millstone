"""Headless Antigravity CLI provider."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from millstone.agent_providers.base import CLIProvider, CLIResult
from millstone.policy.schemas import get_schema_json
from millstone.utils import parse_json_object


class AntigravityProvider(CLIProvider):
    name = "Antigravity CLI"
    command = "agy"
    install_instructions = "Install and sign in: https://antigravity.google/docs/cli/"

    def _find_executable(self) -> str | None:
        configured = super()._find_executable() or shutil.which(self.command)
        if configured:
            return configured
        if sys.platform == "win32" and (local_app_data := os.environ.get("LOCALAPPDATA")):
            installed = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        else:
            installed = Path.home() / ".local" / "bin" / self.command
        return str(installed) if installed.is_file() else None

    def version_command(self) -> list[str]:
        return [self.command, "--version"]

    def build_command(
        self,
        prompt: str,
        *,
        resume: str | None = None,
        model: str | None = None,
        output_schema: str | None = None,
        schema_work_dir: str | None = None,
        read_only: bool = False,
        effort: str | None = None,
    ) -> list[str]:
        command = [self.command, "--input-format", "stream-json", "--output-format", "stream-json"]
        if effort is not None:
            command.extend(["--effort", effort])
        if read_only:
            command.extend(["--mode", "plan", "--sandbox"])
        if resume:
            command.extend(["--conversation", resume])
        if model:
            command.extend(["--model", model])
        if output_schema:
            command.extend(["--json-schema", get_schema_json(output_schema)])
        return command

    def run(
        self,
        prompt: str,
        *,
        resume: str | None = None,
        model: str | None = None,
        cwd: str | None = None,
        output_schema: str | None = None,
        schema_work_dir: str | None = None,
        read_only: bool = False,
        effort: str | None = None,
    ) -> CLIResult:
        command = self.build_command(
            prompt,
            resume=resume,
            model=model,
            output_schema=output_schema,
            schema_work_dir=schema_work_dir,
            read_only=read_only,
            effort=effort,
        )
        if read_only:
            prompt = (
                "Use the supplied plan context. The shell is unavailable. If source inspection is necessary, use only native file viewing tools. Return the requested JSON directly.\n"
                + prompt
            )
        message = {"event": "user", "message": {"content": prompt}}
        process = subprocess.run(
            self._launch_command(command),
            input=json.dumps(message) + "\n",
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
        )
        result = {}
        for line in reversed(process.stdout.splitlines()):
            event = parse_json_object(line)
            if event.get("event") == "result" and isinstance(event.get("result"), dict):
                result = event["result"]
                break

        if process.returncode or result.get("status") != "SUCCESS":
            error = result.get("error") or "Antigravity did not return a successful result"
            stderr = "\n".join(part for part in (str(error), process.stderr) if part)
            return CLIResult(stderr, process.returncode or 1, "", stderr)

        structured = result.get("structured_output")
        response = result.get("response")
        stdout = response if isinstance(response, str) else ""
        if structured is not None:
            stdout = json.dumps(structured)
        output = "\n".join(part for part in (process.stdout, process.stderr) if part)
        session_id = result.get("conversation_id")
        return CLIResult(
            output, 0, stdout, process.stderr, session_id if isinstance(session_id, str) else None
        )
