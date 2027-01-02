"""Shared inert native preventive CLI test support."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _candidate_python(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a fresh child in this checkout, not the trusted parent's editable install."""
    source = (ROOT / "src").resolve()
    origin = (
        "import importlib.util as _candidate_import, pathlib as _candidate_path; "
        "assert _candidate_path.Path(_candidate_import.find_spec('hunter').origin).resolve() "
        f"== _candidate_path.Path({str(source / 'hunter' / '__init__.py')!r}); "
    )
    return subprocess.run(
        [sys.executable, "-c", origin + script, *args],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        check=False,
    )


def _committed_candidate_repo(tmp_path: Path) -> Path:
    """Snapshot committed content plus current candidate edits into a clean repo.

    Preventive evidence binds only to a clean tree. The exact candidate bytes
    are copied from the real worktree, then committed in an isolated repo so the
    CLI exercises the same content without mutating the governed checkout.
    """
    destination = tmp_path / "candidate"
    destination.mkdir()
    archive = subprocess.run(("git", "archive", "HEAD"), cwd=ROOT, capture_output=True, check=True).stdout
    subprocess.run(("tar", "-x", "-C", str(destination)), input=archive, check=True)
    tracked_changes = subprocess.run(
        ("git", "diff", "--name-only"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    untracked = subprocess.run(
        ("git", "ls-files", "--others", "--exclude-standard"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    changed = [*tracked_changes, *untracked]
    for relative in changed:
        target = destination / relative
        source = ROOT / relative
        if not source.exists():
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    subprocess.run(("git", "init", "-q"), cwd=destination, check=True)
    subprocess.run(("git", "add", "-A"), cwd=destination, check=True)
    subprocess.run(
        (
            "git",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=test",
            "commit",
            "-qm",
            "candidate",
        ),
        cwd=destination,
        check=True,
    )
    return destination


def _family(
    identifier: str,
    path: str = "src/hunter/",
    *,
    invariant: str | None = None,
    lifecycle: str = "regression-tested",
    equivalence_class: str | None = None,
) -> dict[str, object]:
    prevention: dict[str, object] = {"mechanism": "test", "boundary": "review"}
    if equivalence_class is not None:
        prevention["equivalence_class"] = equivalence_class
    return {
        "id": identifier,
        "title": f"title-{identifier}",
        "invariant": invariant or f"invariant-{identifier}",
        "applicability": {"changed_paths": [path], "rationale": "test"},
        "prevention": prevention,
        "regression_evidence": ["tests/test_example.py::test_example"],
        "lifecycle": lifecycle,
        "sources": ["test"],
    }
