"""Issue #575: the trusted workflow must create ingress inputs inside RUNNER_TEMP.

This executes the actual ``Refresh lightweight governance status`` shell step from
``hunter-governance-reconcile.yml``. The only substitutions are GitHub expression
values; the real resolver ingress, the real shell consumer loop and real
``mktemp`` semantics (with ``TMPDIR`` unset) remain in the executed path.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import test_issue_agent_resolution_reconcile as rr

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "hunter-governance-reconcile.yml"
STEP_NAME = "Refresh lightweight governance status"
INGRESS = ROOT / "scripts" / "hunter_resolution_reconcile_ingress.py"


def test_traversal_and_symlink_inputs_still_fail_closed(tmp_path: pathlib.Path) -> None:
    runner_temp = tmp_path / "runner-temp"
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    for directory in (runner_temp, workspace, outside):
        directory.mkdir()
    monkeypatch_env = {
        **os.environ,
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_WORKSPACE": str(workspace),
        "PYTHONPATH": str(ROOT / "scripts"),
    }
    evidence = rr._evidence(pr_numbers=[789])
    payload, digest = rr._archive(evidence)
    rr._write(workspace / "event.json", rr._event())
    rr._write(workspace / "jobs.json", rr._jobs())
    rr._write(workspace / "artifacts.json", rr._artifacts(digest=digest))
    (workspace / "artifact.zip").write_bytes(payload)
    rr._write(outside / "event.json", rr._event())
    (runner_temp / "linked-event.json").symlink_to(outside / "event.json")

    argv = [
        sys.executable,
        str(INGRESS),
        "--event",
        str(runner_temp / "linked-event.json"),
        "--jobs",
        str(workspace / "jobs.json"),
        "--artifacts",
        str(workspace / "artifacts.json"),
        "--evidence-zip",
        str(workspace / "artifact.zip"),
        "--repository",
        rr.REPOSITORY,
        "--for-shell",
    ]
    linked = subprocess.run(argv, capture_output=True, text=True, check=False, env=monkeypatch_env)
    assert linked.returncode == 2
    assert "trusted workflow input boundary" in linked.stderr

    argv[argv.index(str(runner_temp / "linked-event.json"))] = str(workspace / ".." / outside.name / "event.json")
    traversal = subprocess.run(argv, capture_output=True, text=True, check=False, env=monkeypatch_env)
    assert traversal.returncode == 2
    assert "trusted workflow input boundary" in traversal.stderr
