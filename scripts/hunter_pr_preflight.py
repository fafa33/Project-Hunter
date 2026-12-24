from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

NORMAL_MODE = "normal"
TESTS_FIRST_RED_MODE = "tests-first-red"
AGGREGATE_MODE = "aggregate"
PREFLIGHT_MODES = (NORMAL_MODE, TESTS_FIRST_RED_MODE, AGGREGATE_MODE)
PYTEST_TEST_FAILURE_EXIT = 1

REPORT_DIR = Path(".hunter") / "preflight-reports"

NORMAL_QUALITY_GATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Architecture Index Guard", ("python", "scripts/hunter_architecture_index_preflight.py")),
    ("Artifact Guard", ("python", "scripts/hunter_artifact_preflight.py")),
    ("Defect Prevention Guard", ("python", "scripts/hunter_defect_prevention_preflight.py")),
    ("Ruff", ("ruff", "check", ".")),
    ("Black", ("black", "--check", "--diff", ".")),
    ("Mypy", ("mypy",)),
    ("Pytest", ("pytest",)),
)

TESTS_FIRST_HYGIENE_GATES: tuple[tuple[str, tuple[str, ...]], ...] = NORMAL_QUALITY_GATES[:-1]
PYTEST_GATE = NORMAL_QUALITY_GATES[-1]

# Default gate dependencies for aggregate mode.
# Independent static/linting gates run regardless of each other.
# Pytest depends on basic structural and defect prevention guards passing.
DEFAULT_GATE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "Pytest": ("Architecture Index Guard", "Artifact Guard", "Defect Prevention Guard"),
}

PUSH_SAFETY_GATES: tuple[tuple[str, tuple[str, ...]], ...] = TESTS_FIRST_HYGIENE_GATES
QUALITY_GATES = NORMAL_QUALITY_GATES


EARLY_TEST_PATHS_ENV = "HUNTER_EARLY_TEST_PATHS"
SHADOW_REPORT_ENV = "HUNTER_INCREMENTAL_SHADOW_REPORT"
_shadow_report: Path | None = None
_shadow_phases: dict[str, dict[str, tuple[str, float]]] = {}
_shadow_collection: tuple[str, ...] | None = None
_shadow_invalid = False
_SHADOW_MAX_UNITS = 25000
_SHADOW_MAX_NODE = 2048
_SHADOW_MAX_ID_BYTES = 2_000_000
_shadow_id_bytes = 0


def _observe_shadow_collection(ids: Any) -> None:
    global _shadow_collection, _shadow_invalid
    if _shadow_report is None or _shadow_invalid:
        return
    try:
        if len(ids) > _SHADOW_MAX_UNITS or any(
            not isinstance(node, str) or not node or len(node) > _SHADOW_MAX_NODE for node in ids
        ):
            raise ValueError("collection bounds")
        names = tuple(ids)
        if sum(len(node.encode("utf-8")) for node in names) > _SHADOW_MAX_ID_BYTES or len(set(names)) != len(names):
            raise ValueError("collection identity")
        if _shadow_collection is not None and _shadow_collection != names:
            raise ValueError("worker collections differ")
        _shadow_collection = names
    except Exception:
        _shadow_invalid = True


class _ShadowXdistCollection:
    def pytest_xdist_node_collection_finished(self, node: Any, ids: Any) -> None:
        _observe_shadow_collection(ids)


def pytest_runtest_logreport(report: Any) -> None:
    """Observe the native controller's existing reports; never decide a test."""
    global _shadow_invalid, _shadow_id_bytes
    if _shadow_report is None or _shadow_invalid:
        return
    try:
        node, phase, outcome = report.nodeid, report.when, report.outcome
        if (
            not isinstance(node, str)
            or not node
            or len(node) > _SHADOW_MAX_NODE
            or phase not in ("setup", "call", "teardown")
            or outcome not in ("passed", "failed", "skipped")
        ):
            raise ValueError("invalid unit report")
        duration = float(report.duration)
        if not math.isfinite(duration) or duration < 0 or duration > 1800:
            raise ValueError("invalid unit duration")
        if node not in _shadow_phases:
            _shadow_id_bytes += len(node.encode("utf-8"))
            if len(_shadow_phases) >= _SHADOW_MAX_UNITS or _shadow_id_bytes > _SHADOW_MAX_ID_BYTES:
                raise ValueError("observation limit")
        phases = _shadow_phases.setdefault(node, {})
        if phase in phases:
            raise ValueError("duplicate phase")
        if getattr(report, "wasxfail", None):
            outcome = "xfail"
        phases[phase] = (outcome, duration)
    except Exception:
        _shadow_invalid = True


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    if _shadow_report is None:
        return
    try:
        units = {}
        for node, phases in sorted(_shadow_phases.items()):
            outcomes = [value[0] for value in phases.values()]
            if set(phases) == {"setup", "call", "teardown"} and all(value == "passed" for value in outcomes):
                outcome = "passed"
            elif "failed" in outcomes:
                outcome = "failed"
            else:
                outcome = "unknown"
            units[node] = {"outcome": outcome, "seconds": sum(value[1] for value in phases.values())}
        collection = list(_shadow_collection or ())
        complete = not _shadow_invalid and _shadow_collection is not None and set(collection) == set(units)
        report = {
            "authoritative": False,
            "execution": "full",
            "exitstatus": int(exitstatus),
            "units": units,
            "collection": collection,
            "collection_complete": complete,
        }
        payload = json.dumps(report, sort_keys=True, allow_nan=False).encode()
        if len(payload) > 8_000_000:
            raise ValueError("observation bytes exceeded")
        with _shadow_report.open("xb") as handle:
            handle.write(payload)
    except Exception:
        print("[Hunter Incremental Shadow] observation unavailable; existing full verdict unchanged", flush=True)


def pytest_configure(config: Any) -> None:
    global _shadow_report, _shadow_collection, _shadow_invalid, _shadow_id_bytes
    raw = os.environ.get(EARLY_TEST_PATHS_ENV)
    shadow = os.environ.get(SHADOW_REPORT_ENV)
    if not raw and not shadow:
        return
    _shadow_phases.clear()
    _shadow_collection = None
    _shadow_invalid = False
    _shadow_id_bytes = 0
    _shadow_report = Path(shadow) if shadow and not hasattr(config, "workerinput") else None
    paths = json.loads(raw or "[]")
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError("invalid trusted early-test ordering")
    config._hunter_early_paths = frozenset(paths)
    if (
        _shadow_report is not None
        and getattr(config.option, "numprocesses", None)
        and config.pluginmanager.hasplugin("xdist")
    ):
        try:
            config.pluginmanager.register(_ShadowXdistCollection(), "hunter-shadow-xdist-observer")
        except Exception:
            _shadow_invalid = True
    # xdist's controller must retain the declaration until workers start.
    # A worker or serial pytest process must not export it into nested test
    # subprocesses. Options have already been parsed for this session.
    if hasattr(config, "workerinput") or not getattr(config.option, "numprocesses", None):
        os.environ.pop(EARLY_TEST_PATHS_ENV, None)
        os.environ.pop(SHADOW_REPORT_ENV, None)
        plugins = [name for name in os.environ.get("PYTEST_PLUGINS", "").split(",") if name and name != __name__]
        if plugins:
            os.environ["PYTEST_PLUGINS"] = ",".join(plugins)
        else:
            os.environ.pop("PYTEST_PLUGINS", None)
        own_path = str(Path(__file__).parent)
        roots = [path for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path and path != own_path]
        if roots:
            os.environ["PYTHONPATH"] = os.pathsep.join(roots)
        else:
            os.environ.pop("PYTHONPATH", None)
        if os.environ.get("PYTEST_ADDOPTS", "").endswith(" --no-loadscope-reorder"):
            os.environ["PYTEST_ADDOPTS"] = os.environ["PYTEST_ADDOPTS"].removesuffix(" --no-loadscope-reorder")


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    """Stable partition only; this hook never adds, drops or deselects a test."""
    priority = getattr(config, "_hunter_early_paths", frozenset())
    items.sort(key=lambda item: item.nodeid.split("::", 1)[0] not in priority)
    if _shadow_report is not None and not getattr(config.option, "numprocesses", None):
        global _shadow_invalid
        try:
            if len(items) > _SHADOW_MAX_UNITS:
                _shadow_invalid = True
            else:
                _observe_shadow_collection([item.nodeid for item in items])
        except Exception:
            _shadow_invalid = True


@contextmanager
def prioritized_pytest_environment(environment: Mapping[str, str], paths: Sequence[str]) -> Iterator[dict[str, str]]:
    """One existing Pytest gate, with a trusted, isolated ordering-only hook.

    Copy only this stdlib module to a unique temporary import directory: never
    prepend the entire trusted source tree to candidate pytest imports. xdist
    workers load the same hook and retain their existing file-level isolation.
    """
    env = dict(environment)
    if not paths and not env.get(SHADOW_REPORT_ENV):
        yield env
        return
    with tempfile.TemporaryDirectory(prefix="hunter-early-order-") as directory:
        module = "hunter_early_order_" + uuid.uuid4().hex
        (Path(directory) / f"{module}.py").write_bytes(Path(__file__).read_bytes())
        env[EARLY_TEST_PATHS_ENV] = json.dumps(sorted(set(paths)))
        env["PYTEST_PLUGINS"] = ",".join(filter(None, (env.get("PYTEST_PLUGINS"), module)))
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (directory, env.get("PYTHONPATH"))))
        # Pinned xdist 3.8's native loadfile scheduler normally re-sorts by
        # file size. Preserve collection priority without a custom scheduler.
        addopts = env.get("PYTEST_ADDOPTS", "")
        if paths and "--dist loadfile" in addopts:
            env["PYTEST_ADDOPTS"] = addopts + " --no-loadscope-reorder"
        yield env


def candidate_priority_paths(trusted_root: Path, candidate_root: Path) -> tuple[str, ...]:
    """Compute priorities from exact trusted-base/candidate Git objects.

    Inability to derive a priority is advisory only: run the unchanged full
    gate rather than skipping any validation. No fetching or proof reuse.
    """
    if not (candidate_root / ".git").exists():
        return ()
    try:
        import hunter_ci_impact as impact

        # Do not let a Git hook's repository env alter the diff.
        git_env = impact.repository_independent_environment()
        base = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=trusted_root, env=git_env, text=True).strip()
        head = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=candidate_root, env=git_env, text=True).strip()
        if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
            return ()
        raw = subprocess.check_output(
            ("git", "diff", "--name-only", "-z", base, head, "--"), cwd=candidate_root, env=git_env
        )
        changed = tuple(os.fsdecode(path) for path in raw.split(b"\0") if path)
        available = {
            path.relative_to(candidate_root).as_posix() for path in (candidate_root / "tests").rglob("test_*.py")
        }
        from hunter.evidence_intelligence.engineering_context_authority import dependency_impact

        closure = dependency_impact(candidate_root, changed)
        _legacy_full, legacy_files, _reason = impact.select_tests(list(changed), available)
        candidates = set(legacy_files) | available.intersection(closure.affected_paths)
        obligations, error = impact.load_obligations(candidate_root)
        if error:
            print(f"[Hunter Early Order] unavailable: {error}; full pytest retained", flush=True)
            return ()
        selected = impact.applicable_obligations(obligations, changed, affected_paths=closure.affected_paths)
        files = {
            selector.split("::", 1)[0]
            for item in selected
            for selector in (*item["selectors"], *item.get("consumer_selectors", ()))
        }
        paths = tuple(sorted(set(candidates) | files))
        print(f"[Hunter Early Order] HEAD {head} Base {base}: {len(paths)} related files; one full suite", flush=True)
        return paths
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"[Hunter Early Order] {type(error).__name__}; full pytest retained", flush=True)
        return ()


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[1]


def validate_and_resolve_report_path(requested_path: Path | str, root: Path) -> Path:
    """Validate and resolve report output path strictly inside APPROVED_REPORT_DIR.

    Rejects:
    - Absolute paths outside the approved report root
    - Directory traversal ('..')
    - Symlink components or symlink targets
    - Directories or non-regular file targets
    - Overwriting protected repository files or .git metadata
    """
    approved_root = (root / REPORT_DIR).resolve()
    req = Path(requested_path)

    if ".." in req.parts:
        raise ValueError(f"Report path {requested_path!r} contains forbidden '..' traversal")
    if req.is_absolute():
        raw = req
    elif req.parts and req.parts[0] == ".hunter":
        raw = root / req
    else:
        raw = root / REPORT_DIR / req

    if not raw.resolve().is_relative_to(approved_root):
        raise ValueError(f"Report path {requested_path!r} resolves outside approved report root {approved_root}")

    # Inspect the original path, before resolve() can erase symlink components.
    current = Path(raw.anchor)
    for component in raw.parts[1:]:
        current = current / component
        if current.is_symlink():
            raise ValueError(f"Report path {requested_path!r} contains symlink component at {current}")

    candidate = raw.resolve()
    try:
        candidate.relative_to(approved_root)
    except ValueError as exc:
        raise ValueError(
            f"Report path {requested_path!r} resolves outside approved report root {approved_root}"
        ) from exc
    if candidate.exists() and not candidate.is_file():
        raise ValueError(f"Report path {requested_path!r} is not a regular file")

    return candidate


def safe_write_report(report_data: dict[str, Any], resolved_path: Path) -> None:
    """Write report data safely using O_NOFOLLOW / O_TRUNC secure file operations."""
    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(report_data, indent=2) + "\n").encode("utf-8")
    # Walk parents using directory descriptors, refusing symlinks at every hop.
    # The final open is relative to the pinned parent descriptor, so a parent
    # rename/substitution cannot redirect the write to an attacker-controlled tree.
    components = resolved_path.absolute().parts[1:]
    opened: list[int] = []
    try:
        directory = os.open(resolved_path.anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        opened.append(directory)
        for component in components[:-1]:
            directory = os.open(
                component,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory,
            )
            opened.append(directory)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(components[-1], flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError(f"Report target is not a regular file: {resolved_path}")
            handle.write(payload)
    except OSError as exc:
        raise RuntimeError(f"Failed to securely write report to {resolved_path}: {exc}") from exc
    finally:
        for descriptor in reversed(opened):
            os.close(descriptor)


def run_quality_gates(gates: Sequence[tuple[str, Sequence[str]]] = QUALITY_GATES) -> int:
    """Run deterministic quality gates in order, failing fast."""
    lane_start = time.monotonic()
    for name, command in gates:
        gate_start = time.monotonic()
        printable = " ".join(command)
        print(f"[Hunter Pre-PR] {name}: {printable}", flush=True)
        completed = subprocess.run(tuple(command), check=False)
        elapsed = time.monotonic() - gate_start
        print(f"[Hunter Pre-PR] TIMING: {name} {elapsed:.2f}s", flush=True)
        if completed.returncode != 0:
            print(f"[Hunter Pre-PR] TIMING: lane {time.monotonic() - lane_start:.2f}s", flush=True)
            print(f"[Hunter Pre-PR] FAIL: {name} exited {completed.returncode}", flush=True)
            return completed.returncode
        print(f"[Hunter Pre-PR] PASS: {name}", flush=True)
    print(f"[Hunter Pre-PR] TIMING: lane {time.monotonic() - lane_start:.2f}s", flush=True)
    return 0


def _extract_relevant_file_paths(text: str, root: Path) -> list[str]:
    """Extract relevant repository file paths in linear time with bounded input size and token length.

    Avoids super-linear regex backtracking and unsafe symlink traversal.
    """
    paths: set[str] = set()
    bounded_text = text[:1_000_000]
    root_resolved = root.resolve()

    delimiters = r"[\s:,\"\''\(\)\[\]<>=;]+"
    tokens = re.split(delimiters, bounded_text)

    allowed_chars = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./-")

    for token in tokens:
        if not token or len(token) > 256 or "." not in token:
            continue
        if ".." in token or token.startswith("/") or token.startswith("\\"):
            continue
        if not set(token).issubset(allowed_chars):
            continue

        try:
            p = Path(token)
            full = root / p
            if full.is_file() and not full.is_symlink() and not full.parent.is_symlink():
                resolved = full.resolve()
                if resolved.is_relative_to(root_resolved):
                    paths.add(p.as_posix())
        except Exception:
            pass

    return sorted(paths)


def _run_bounded_posix_gate(command: Sequence[str], timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    """Own the gate's process group so its workers cannot survive a timeout."""
    with subprocess.Popen(
        tuple(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        return subprocess.CompletedProcess(tuple(command), process.wait(), stdout, stderr)


def _execute_gate(name: str, command: Sequence[str], timeout_seconds: float | None, root: Path) -> dict[str, Any]:
    """Execute one gate and return its deterministic result record."""
    printable = " ".join(command)
    print(f"[Hunter Pre-PR] {name}: {printable}", flush=True)
    gate_start = time.monotonic()
    try:
        if timeout_seconds is not None and os.name == "posix":
            completed = _run_bounded_posix_gate(command, timeout_seconds)
        else:
            try:
                completed = subprocess.run(
                    tuple(command),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_seconds,
                )
            except TypeError:
                completed = subprocess.run(tuple(command), check=False)

        elapsed = time.monotonic() - gate_start
        print(f"[Hunter Pre-PR] TIMING: {name} {elapsed:.2f}s", flush=True)

        stdout_str = getattr(completed, "stdout", "") or ""
        stderr_str = getattr(completed, "stderr", "") or ""
        returncode = getattr(completed, "returncode", 1)

        if stdout_str:
            print(stdout_str.rstrip(), flush=True)
        if stderr_str:
            print(stderr_str.rstrip(), flush=True)

        combined_text = stdout_str + "\n" + stderr_str
        relevant_files = _extract_relevant_file_paths(combined_text, root)

        if returncode == 0:
            print(f"[Hunter Pre-PR] PASS: {name}", flush=True)
            return {
                "name": name,
                "command": list(command),
                "outcome": "passed",
                "exit_code": 0,
                "duration": round(elapsed, 2),
                "error_details": "",
                "relevant_file_paths": relevant_files,
            }
        print(f"[Hunter Pre-PR] FAIL: {name} exited {returncode}", flush=True)
        err_detail = stderr_str.strip() or stdout_str.strip() or f"Exited {returncode}"
        return {
            "name": name,
            "command": list(command),
            "outcome": "failed",
            "exit_code": returncode,
            "duration": round(elapsed, 2),
            "error_details": err_detail,
            "relevant_file_paths": relevant_files,
        }
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - gate_start
        print(f"[Hunter Pre-PR] TIMING: {name} {elapsed:.2f}s (TIMEOUT)", flush=True)
        print(f"[Hunter Pre-PR] FAIL: {name} timed out after {timeout_seconds}s", flush=True)
        return {
            "name": name,
            "command": list(command),
            "outcome": "failed",
            "exit_code": 124,
            "duration": round(elapsed, 2),
            "error_details": f"Gate timed out after {timeout_seconds}s",
            "relevant_file_paths": [],
        }
    except Exception as exc:
        elapsed = time.monotonic() - gate_start
        print(f"[Hunter Pre-PR] FAIL: {name} interrupted or failed ({exc})", flush=True)
        return {
            "name": name,
            "command": list(command),
            "outcome": "failed",
            "exit_code": 1,
            "duration": round(elapsed, 2),
            "error_details": f"Execution error: {exc}",
            "relevant_file_paths": [],
        }


def _blocked_gate(name: str, command: Sequence[str], blocking_deps: Sequence[str]) -> dict[str, Any]:
    print(f"[Hunter Pre-PR] BLOCKED: {name} (depends on {', '.join(blocking_deps)})", flush=True)
    return {
        "name": name,
        "command": list(command),
        "outcome": "blocked",
        "exit_code": None,
        "duration": 0.0,
        "error_details": f"Blocked by failed or blocked dependent gate(s): {', '.join(blocking_deps)}",
        "relevant_file_paths": [],
    }


def run_aggregate_gates(
    gates: Sequence[tuple[str, Sequence[str]]] = QUALITY_GATES,
    dependencies: Mapping[str, Sequence[str]] | None = None,
    report_path: Path | str | None = None,
    timeout_seconds: float | None = None,
    parallel_workers: int = 1,
) -> tuple[int, dict[str, Any]]:
    """Run quality gates in dependency-aware aggregate mode.

    Independent gates can run concurrently; gates with declared dependencies
    start only after those dependencies pass. The report is always ordered like
    ``gates``, so execution scheduling never changes evidence ordering. The
    default of one worker preserves the historical strictly sequential lane.
    """
    if dependencies is None:
        dependencies = DEFAULT_GATE_DEPENDENCIES

    root = _repository_root()
    lane_start = time.monotonic()
    ordered = list(gates)
    results_by_name: dict[str, dict[str, Any]] = {}
    resolved: set[str] = set()
    failed_or_blocked_gate_names: set[str] = set()
    pending = list(ordered)
    workers = max(1, int(parallel_workers))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        while pending:
            ready: list[tuple[str, Sequence[str]]] = []
            waiting: list[tuple[str, Sequence[str]]] = []
            for name, command in pending:
                gate_deps = dependencies.get(name, ())
                blocking_deps = [dep for dep in gate_deps if dep in failed_or_blocked_gate_names]
                if blocking_deps:
                    results_by_name[name] = _blocked_gate(name, command, blocking_deps)
                    failed_or_blocked_gate_names.add(name)
                    resolved.add(name)
                elif all(dep in resolved for dep in gate_deps):
                    ready.append((name, command))
                else:
                    waiting.append((name, command))
            if not ready:
                # An unknown or cyclic dependency can never resolve; fail closed
                # instead of silently dropping a declared gate.
                for name, command in waiting:
                    results_by_name[name] = _blocked_gate(name, command, tuple(dependencies.get(name, ())))
                    failed_or_blocked_gate_names.add(name)
                    resolved.add(name)
                pending = []
                continue
            futures = {
                pool.submit(_execute_gate, name, command, timeout_seconds, root): name for name, command in ready
            }
            for future in as_completed(futures):
                result = future.result()
                results_by_name[result["name"]] = result
                resolved.add(result["name"])
                if result["outcome"] != "passed":
                    failed_or_blocked_gate_names.add(result["name"])
            pending = waiting

    results = [results_by_name[name] for name, _command in ordered]

    total_duration = round(time.monotonic() - lane_start, 2)
    overall_passed = all(r["outcome"] == "passed" for r in results)

    head_sha = None
    try:
        completed_sha = subprocess.run(
            ("git", "rev-parse", "HEAD"),
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed_sha.returncode == 0:
            head_sha = completed_sha.stdout.strip()
    except Exception:
        pass

    report = {
        "schema": "hunter.preflight-report/1",
        "mode": AGGREGATE_MODE,
        "overall_outcome": "passed" if overall_passed else "failed",
        "total_duration": total_duration,
        "head_sha": head_sha,
        "gates": results,
    }

    print(f"[Hunter Pre-PR] TIMING: lane {total_duration:.2f}s", flush=True)
    print("=" * 60, flush=True)
    print("HUNTER PREFLIGHT CONSOLIDATED FAILURE SUMMARY", flush=True)
    print("=" * 60, flush=True)
    for r in results:
        status_str = r["outcome"].upper()
        dur_str = f"{r['duration']:.2f}s"
        print(f"  - {r['name']:<30} [{status_str:<7}] ({dur_str})", flush=True)
        if r["outcome"] != "passed" and r["error_details"]:
            first_line = r["error_details"].splitlines()[0]
            print(f"      Details: {first_line[:100]}", flush=True)
    print("=" * 60, flush=True)

    if report_path is not None:
        resolved_dest = validate_and_resolve_report_path(report_path, root)
        safe_write_report(report, resolved_dest)
        print(f"[Hunter Pre-PR] REPORT WRITTEN: {resolved_dest}", flush=True)

    first_failed = next((r["exit_code"] for r in results if r["outcome"] == "failed" and r["exit_code"] is not None), 1)
    exit_code = 0 if overall_passed else first_failed
    return exit_code, report


def _reuse_blocker() -> str | None:
    """Why a recorded receipt may not stand in for this run, or ``None``."""
    import hunter_validation_receipt as receipts

    return receipts.reuse_blocker(_repository_root())


def _record_receipt() -> None:
    """Record that this exact identity passed the full lane."""
    import hunter_validation_receipt as receipts

    root = _repository_root()
    try:
        receipts.record(root, head_sha=receipts.resolve_head_sha(root), produced_by="local-preflight")
    except (receipts.ValidationEvidenceUnavailable, OSError) as exc:
        print(f"[Hunter Pre-PR] NOTE: full-lane receipt was not recorded ({exc})", flush=True)
        return
    print("[Hunter Pre-PR] RECORDED: full-lane receipt for this exact content identity", flush=True)


def run_preflight(
    *,
    mode: str = NORMAL_MODE,
    reuse_receipt: bool = False,
    record_receipt: bool = False,
    report_path: Path | str | None = None,
) -> int:
    """Run one explicit pre-PR mode without weakening the normal gate."""
    root = _repository_root()

    if mode == NORMAL_MODE:
        if reuse_receipt:
            blocker = _reuse_blocker()
            if blocker is None:
                print(
                    "[Hunter Pre-PR] REUSE: a recorded receipt already covers this exact content, "
                    "validation definition and toolchain; the full lane is not re-run.",
                    flush=True,
                )
                return 0
            print(f"[Hunter Pre-PR] NO-REUSE: {blocker}", flush=True)
        result = run_quality_gates(NORMAL_QUALITY_GATES)
        if result == 0:
            print("[Hunter Pre-PR] PASS: all deterministic repository-local gates", flush=True)
            if record_receipt:
                _record_receipt()
        return result

    if mode == AGGREGATE_MODE:
        if reuse_receipt:
            blocker = _reuse_blocker()
            if blocker is None:
                print(
                    "[Hunter Pre-PR] REUSE: a recorded receipt already covers this exact content, "
                    "validation definition and toolchain; the full lane is not re-run.",
                    flush=True,
                )
                if report_path is not None:
                    import hunter_validation_receipt as receipts

                    receipt, _err = receipts.load(receipts.receipt_path(root))
                    if receipt is not None:
                        report_data = {
                            "schema": "hunter.preflight-report/1",
                            "mode": AGGREGATE_MODE,
                            "overall_outcome": "passed",
                            "total_duration": 0.0,
                            "head_sha": receipt.head_sha,
                            "content_identity": receipt.content_identity,
                            "definition_identity": receipt.definition_identity,
                            "toolchain_identity": receipt.toolchain_identity,
                            "contract_identity": getattr(receipt, "contract_identity", ""),
                            "receipt_reference": {
                                "produced_at": receipt.produced_at.isoformat(),
                                "produced_by": receipt.produced_by,
                                "lane": receipt.lane,
                            },
                            "gates": [
                                {
                                    "name": name,
                                    "command": list(command),
                                    "outcome": "reused",
                                    "exit_code": 0,
                                    "duration": 0.0,
                                    "error_details": "Reused from valid validation receipt",
                                    "relevant_file_paths": [],
                                }
                                for name, command in NORMAL_QUALITY_GATES
                            ],
                        }
                        resolved_dest = validate_and_resolve_report_path(report_path, root)
                        safe_write_report(report_data, resolved_dest)
                        print(f"[Hunter Pre-PR] REPORT WRITTEN (REUSED): {resolved_dest}", flush=True)
                return 0
            print(f"[Hunter Pre-PR] NO-REUSE: {blocker}", flush=True)
        exit_code, _report = run_aggregate_gates(NORMAL_QUALITY_GATES, report_path=report_path)
        if exit_code == 0:
            print("[Hunter Pre-PR] PASS: all deterministic repository-local gates (aggregate mode)", flush=True)
            if record_receipt:
                _record_receipt()
        return exit_code

    if mode == TESTS_FIRST_RED_MODE:
        red_lane_start = time.monotonic()
        hygiene_result = run_quality_gates(TESTS_FIRST_HYGIENE_GATES)
        if hygiene_result != 0:
            return hygiene_result

        name, command = PYTEST_GATE
        printable = " ".join(command)
        print(f"[Hunter Pre-PR] {name} (expected RED): {printable}", flush=True)
        pytest_start = time.monotonic()
        completed = subprocess.run(tuple(command), check=False)
        print(f"[Hunter Pre-PR] TIMING: Pytest (expected RED) {time.monotonic() - pytest_start:.2f}s", flush=True)
        print(f"[Hunter Pre-PR] TIMING: tests-first-red lane {time.monotonic() - red_lane_start:.2f}s", flush=True)
        if completed.returncode == 0:
            print(
                "[Hunter Pre-PR] FAIL: tests-first-red was declared but Pytest is green; "
                "remove the RED declaration and use normal mode.",
                flush=True,
            )
            return 2
        if completed.returncode != PYTEST_TEST_FAILURE_EXIT:
            print(
                f"[Hunter Pre-PR] FAIL: Pytest exited {completed.returncode}; only exit 1 "
                "(tests failed) is a valid declared RED state.",
                flush=True,
            )
            return completed.returncode

        print(
            "[Hunter Pre-PR] EXPECTED RED: Pytest exited 1; architecture index guard, artifact guard, "
            "defect prevention guard, Ruff, Black, and Mypy are clean.",
            flush=True,
        )
        print("[Hunter Pre-PR] PASS: tests-first RED hygiene contract", flush=True)
        return 0

    raise ValueError(f"Unsupported preflight mode: {mode}")


def _gates_for_listing(mode: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if mode in (NORMAL_MODE, AGGREGATE_MODE):
        return NORMAL_QUALITY_GATES
    if mode == TESTS_FIRST_RED_MODE:
        return TESTS_FIRST_HYGIENE_GATES + (("Pytest (expected RED)", PYTEST_GATE[1]),)
    raise ValueError(f"Unsupported preflight mode: {mode}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the exact repository-local deterministic quality and artifact gates "
            "shared by feature-branch preflight and GitHub CI."
        )
    )
    parser.add_argument(
        "--mode",
        choices=PREFLIGHT_MODES,
        default=NORMAL_MODE,
        help=(
            "normal requires Architecture Index Guard/Artifact Guard/Defect Prevention Guard/"
            "Ruff/Black/Mypy/Pytest green (fails fast); aggregate executes all independent gates "
            "and produces a consolidated report; tests-first-red requires hygiene gates green "
            "and Pytest exit 1."
        ),
    )
    parser.add_argument(
        "--aggregate",
        action="store_true",
        help="Run preflight in aggregate execution mode (shorthand for --mode aggregate).",
    )
    parser.add_argument(
        "--report-file",
        type=Path,
        metavar="PATH",
        help="Path to save the JSON validation report to in aggregate mode.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print the ordered gate commands for the selected mode without executing them.",
    )
    parser.add_argument(
        "--record-receipt",
        action="store_true",
        help=(
            "After a passing run, record a receipt binding this proof to the exact content, "
            "validation-definition and toolchain identity it was produced under."
        ),
    )
    parser.add_argument(
        "--reuse-receipt",
        action="store_true",
        help=(
            "Skip the run when a recorded receipt already covers this exact identity. "
            "Anything that does not match exactly re-runs the full lane."
        ),
    )
    args = parser.parse_args()

    mode = AGGREGATE_MODE if args.aggregate else args.mode

    if args.list:
        for name, command in _gates_for_listing(mode):
            print(f"{name}: {' '.join(command)}")
        return 0

    try:
        return run_preflight(
            mode=mode,
            reuse_receipt=args.reuse_receipt,
            record_receipt=args.record_receipt,
            report_path=args.report_file,
        )
    except (ValueError, RuntimeError) as err:
        print(f"[Hunter Pre-PR] ERROR: {err}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
