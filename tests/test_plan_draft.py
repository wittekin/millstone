import json
import subprocess
import sys
from pathlib import Path

import pytest

from millstone.artifact_providers.file import FileTasklistProvider
from millstone.artifact_providers.tk import TkTasklistProvider
from millstone.loops import plan_draft
from millstone.loops.plan_draft import PlanDraft


def ticket(path: Path, key: str, deps: str = "", status: str = "open"):
    path.mkdir(exist_ok=True)
    (path / f"{key}.md").write_text(
        f"---\nid: {key}\nstatus: {status}\ndeps: [{deps}]\npriority: 1\ntags: [pilot]\n---\n# {key}\n",
        encoding="utf-8",
    )


def test_interrupted_publication(tmp_path, monkeypatch):
    live = TkTasklistProvider(tmp_path / "custom", filters={"labels": ["pilot"]})
    ticket(live.path, "old")
    draft = PlanDraft.create(tmp_path, live)
    ids = [f"new-{i}" for i in range(25)]
    for key in ids:
        ticket(draft.queue.path, key, "" if key == ids[0] else ids[0])
    digest = draft.fingerprint()
    assert [t.task_id for t in live.list_tasks()] == ["old"]
    write = plan_draft._write_ticket

    def interrupted(path, *args, **kwargs):
        if path.stem == ids[7]:
            raise OSError("interrupted")
        write(path, *args, **kwargs)

    monkeypatch.setattr(plan_draft, "_write_ticket", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        draft.publish(digest, ids)
    with pytest.raises(ValueError, match="Incomplete"):
        live.list_ready_tasks()
    monkeypatch.setattr(plan_draft, "_write_ticket", write)
    ticket(live.path, "late")
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,sys; from pathlib import Path; from millstone.loops.plan_draft import PlanDraft,TkTasklistProvider; "
            "PlanDraft(Path(sys.argv[1]),TkTasklistProvider(Path(sys.argv[2]),filters={'labels':['pilot']})).publish(sys.argv[3],json.loads(sys.argv[4]))",
            str(draft.root),
            str(live.path),
            digest,
            json.dumps(ids),
        ],
        check=True,
    )
    PlanDraft(draft.root, live).publish(digest, ids)
    assert {t.task_id for t in live.list_tasks()} == {*ids, "late", "old"}
    assert {t.task_id for t in live.list_ready_tasks()} == {ids[0], "late", "old"}


def test_tk_conflict_or_draft_change_prevents_any_writes(tmp_path):
    live = TkTasklistProvider(tmp_path / "custom")
    draft = PlanDraft.create(tmp_path, live)
    for key in ["a", "b"]:
        ticket(draft.queue.path, key)
    digest = draft.fingerprint()
    ticket(live.path, "b", status="closed")
    with pytest.raises(ValueError, match="conflicts"):
        draft.publish(digest, ["a", "b"])
    ticket(draft.queue.path, "a", status="closed")
    with pytest.raises(ValueError, match="changed"):
        draft.publish(digest, ["a", "b"])
    assert not (live.path / "a.md").exists()
    assert "closed" in (live.path / "b.md").read_text()


def test_markdown_preserves_reordered_backlog_and_retries(tmp_path):
    live = FileTasklistProvider(tmp_path / "backlog.md")
    live.path.write_bytes(b"- [ ] Old\n")
    draft = PlanDraft.create(tmp_path, live)
    draft.queue.path.write_bytes(b"- [ ] New\n  - ID: fresh\n")
    digest = draft.fingerprint()
    late = b"- [ ] Late\r\n- [ ] Old\r\n"
    live.path.write_bytes(late)
    for _ in range(2):
        draft.publish(digest, ["fresh"])
    assert live.path.read_bytes().startswith(late)
    assert [t.title for t in live.list_tasks()] == ["Late", "Old", "New"]
