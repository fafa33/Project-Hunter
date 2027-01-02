"""Deterministic identity and receipts for expensive repository validation.

Issue #415: one immutable candidate was paying for the same full repository
Pytest suite up to four times -- an agent's manual run, the pre-push hook, the
hosted branch preflight, and pull-request CI -- so a single unchanged head cost
half an hour of identical work before anyone could review it. Removing that
duplication safely needs one question answered the same way everywhere: is an
existing proof actually a proof *of the work in front of me*?

This module answers it, and only it. A proof is reusable when three identities
agree:

``content``
    The exact tree being validated, named by its Git tree object. Content
    addressing is what makes "the same candidate" a fact rather than a label,
    so a changed HEAD, a foreign head, or an integration tree that differs from
    the validated candidate tree can never collide with a proof it did not earn.

``definition``
    What the full lane actually *does*: the gate chain plus the files that
    define it. A validation definition change invalidates every prior proof
    even when the code under test is untouched.

``toolchain``
    The versions that executed it. A tree pins its toolchain, but a runner can
    still install something else, so the executing versions are measured rather
    than assumed.

A receipt is never a trust anchor. Every identity it carries is recomputed by
the verifier from content the verifier already holds, so a receipt can only
ever *narrow* reuse: one that agrees with nothing is refused, and one that
agrees is authorizing nothing the verifier did not independently establish.
Absent, malformed, stale, failed and mismatched receipts all fail closed onto
running the full lane.
"""

from __future__ import annotations

import base64
import hashlib
import json
import lzma
import os
import platform
import re
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import metadata
from pathlib import Path
from typing import Any

RECEIPT_SCHEMA = "hunter.validation-receipt/1"
# Shadow reports are telemetry, never a full receipt or admission claim.
INCREMENTAL_SHADOW_SCHEMA = "hunter.incremental-validation-shadow/1"


def incremental_shadow_receipt_digest(document: Mapping[str, Any]) -> str:
    """Content digest for a non-authoritative shadow observation only."""
    payload = {key: value for key, value in document.items() if key != "receipt_digest"}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


#: The only lane a receipt may stand for. The push-safety lane is cheap and is
#: never reused: its whole purpose is to run again on the exact head being
#: published.
FULL_LANE = "full"
LANES = frozenset({FULL_LANE})

PASSED = "passed"
FAILED = "failed"
RESULTS = frozenset({PASSED, FAILED})

#: A receipt is bound to immutable identity, so age is not what makes it wrong.
#: The bound exists because the environment around an identity does drift, and
#: an old proof is the one most likely to have been produced by something this
#: verifier can no longer observe. Fail closed rather than trust indefinitely.
DEFAULT_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

RECEIPT_DIR = Path(".hunter") / "validation-receipts"
RECEIPT_NAME = "full.json"

#: Files whose content decides what the full validation lane means. A change to
#: any of them changes the definition identity and retires every prior proof.
#: The gate chain itself is folded in separately, so a gate list edited without
#: touching a file here still invalidates reuse.
DEFINITION_PATHS: tuple[str, ...] = (
    ".github/workflows/ci.yml",
    ".github/workflows/hunter-pre-pr-preflight.yml",
    ".github/workflows/hunter-trusted-preflight-upgrade.yml",
    "docs/CODE_WRITE_POLICY.json",
    "docs/VALIDATION_STAGE_CONTRACT.json",
    "pyproject.toml",
    "requirements/ci-constraints.txt",
    "requirements/trusted-preflight-lock.txt",
    "scripts/hunter_architecture_index_preflight.py",
    "scripts/hunter_artifact_preflight.py",
    "scripts/hunter_ci_impact.py",
    "scripts/hunter_codeql_bridge.py",
    "scripts/hunter_connector_write_ingress.py",
    "scripts/hunter_controller_admission.py",
    "scripts/hunter_defect_prevention_preflight.py",
    "scripts/hunter_github_contract.py",
    "scripts/hunter_github_transport.py",
    "scripts/hunter_governance_cutover_preflight.py",
    "scripts/hunter_governance_review_v2.py",
    "scripts/hunter_governance_revision.py",
    "scripts/hunter_merge_readiness.py",
    "scripts/hunter_merge_readiness_v2.py",
    "scripts/hunter_pr_preflight.py",
    "scripts/hunter_pre_ready_review.py",
    "scripts/hunter_preflight_reuse_decision.py",
    "scripts/hunter_readiness_handoff.py",
    "scripts/hunter_resolution_reconcile_ingress.py",
    "scripts/hunter_review_orchestrator.py",
    "scripts/hunter_reviewer_collector.py",
    "scripts/hunter_validation_receipt.py",
    "scripts/hunter_validation_reuse.py",
    "scripts/hunter_workflow_state.py",
    "scripts/hunter_writer_provenance.py",
    "src/hunter/task_scope.py",
    "tests/conftest.py",
)


# Shared proof boundary: a narrow set of actual workflow and guard inputs.
# A candidate's pre-push hook is independently protected, not proof-producing.
DEFINITION_PREFIXES = ("build_backend/", "requirements/", ".github/actions/")
TOOL_CONFIG_BASENAMES = frozenset(
    {
        "pyproject.toml",
        "pytest.ini",
        ".pytest.ini",
        "pytest.toml",
        ".pytest.toml",
        "tox.ini",
        "setup.cfg",
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        ".mypy.ini",
        "black.toml",
        ".black.toml",
    }
)


def is_definition_path(relative: str) -> bool:
    return (
        relative in DEFINITION_PATHS
        or relative.startswith(DEFINITION_PREFIXES)
        or Path(relative).name == "conftest.py"
        or Path(relative).name in TOOL_CONFIG_BASENAMES
    )


#: Distributions that actually execute the gates. Everything else the lane
#: imports is pinned transitively by requirements/ci-constraints.txt, which is
#: already part of the definition identity.
TOOLCHAIN_DISTRIBUTIONS: tuple[str, ...] = ("black", "mypy", "pytest", "ruff")

_PYTHON_VERSION_RE = re.compile(r"^\s*python-version:\s*[\"']?([0-9]+(?:\.[0-9]+)*)[\"']?\s*$", re.MULTILINE)
_PIN_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)\s*==\s*([^\s#]+)\s*$")
_TREE_SHA_RE = re.compile(r"\A[0-9a-f]{40}\Z")

#: Workflows that install the toolchain the full lane runs under. Both must pin
#: the same interpreter, otherwise "the pinned toolchain" is not a single thing
#: and no reuse decision can be made from it.
_TOOLCHAIN_PIN_WORKFLOWS: tuple[str, ...] = (
    ".github/workflows/ci.yml",
    ".github/workflows/hunter-pre-pr-preflight.yml",
)


class ValidationEvidenceUnavailable(RuntimeError):
    """Identity evidence could not be established, so nothing may be reused."""


def _digest(parts: Iterable[str]) -> str:
    hasher = hashlib.sha256()
    for part in parts:
        hasher.update(part.encode("utf-8"))
        hasher.update(b"\x00")
    return f"sha256:{hasher.hexdigest()}"


def _run_git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "git command failed"
        raise ValidationEvidenceUnavailable(detail)
    return completed.stdout.strip()


def is_object_sha(value: str) -> bool:
    """Whether ``value`` is a fully resolved 40-hex Git object name."""
    return bool(_TREE_SHA_RE.match(value or ""))


def tree_identity(tree_sha: str) -> str:
    """Name a Git tree object as a content identity."""
    if not _TREE_SHA_RE.match(tree_sha):
        raise ValidationEvidenceUnavailable(f"not a resolved tree object: {tree_sha!r}")
    return f"tree:{tree_sha}"


def commit_tree_identity(root: Path, commit: str) -> str:
    """The content identity of an arbitrary commit, for cross-checking a head."""
    return tree_identity(_run_git(root, "rev-parse", f"{commit}^{{tree}}"))


def resolve_head_sha(root: Path) -> str:
    """The exact commit whose tree a receipt is being bound to."""
    return _run_git(root, "rev-parse", "HEAD")


def content_identity(root: Path) -> str:
    """The content identity of the checked-out tree.

    A dirty tree is refused rather than approximated: the committed tree is the
    only thing a receipt can be bound to, and validating a worktree that no
    commit describes would produce a proof no later verifier could reconstruct.
    """
    if _run_git(root, "status", "--porcelain=v1", "--untracked-files=normal"):
        raise ValidationEvidenceUnavailable("working tree is not clean, so no content identity exists")
    return commit_tree_identity(root, "HEAD")


def definition_identity(root: Path) -> str:
    """Identity of what the full lane does, over its declared definition files."""
    import hunter_pr_preflight as preflight

    parts: list[str] = [RECEIPT_SCHEMA, FULL_LANE]
    for name, command in preflight.NORMAL_QUALITY_GATES:
        parts.append(f"gate:{name}:{' '.join(command)}")
    tracked = _run_git(root, "ls-files", "-z").split("\x00")
    dynamic_paths = {relative for relative in tracked if relative and is_definition_path(relative)}
    for relative in sorted(set(DEFINITION_PATHS) | dynamic_paths):
        path = root / relative
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise ValidationEvidenceUnavailable(
                f"validation definition file is unreadable: {relative} ({exc})"
            ) from exc
        parts.append(f"file:{relative}:{hashlib.sha256(payload).hexdigest()}")
    return _digest(parts)


def local_preventive_definition_compatible(root: Path, source: str, head: str, source_definition: str) -> bool:
    """Prove compatibility of local test-body execution, not Hosted acceptance.

    The original whole-lane definition is independently rederived exactly and
    remains signed. Product and hosted-control inputs are not the global
    *local test-body executor*: their real per-package consumers remain inputs
    to DPM's independently verified source/manifest and affected-scope proof.
    Commands, toolchain, pytest configuration, collection, case attribution,
    checkpoint signing and execution code remain strict. A planning-only
    change may select different obligations, never waive current coverage.
    """
    import ast

    import hunter_pr_preflight as preflight

    if not is_object_sha(source) or not is_object_sha(head):
        return False

    def git_bytes(*args: str) -> bytes:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1")
        return subprocess.check_output(("git", "--no-replace-objects", *args), cwd=root, env=env)

    def entries(commit: str) -> dict[str, tuple[str, str]]:
        result = {}
        for row in git_bytes("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not row:
                continue
            meta, name = row.split(b"\t", 1)
            path = os.fsdecode(name)
            if is_definition_path(path):
                mode, kind, oid = meta.decode("ascii").split(" ")
                if mode not in {"100644", "100755"} or kind != "blob" or not is_object_sha(oid):
                    raise ValueError("unavailable immutable definition blob")
                result[path] = (mode, oid)
        return result

    # Positive responsibility boundary: existing planning entry points may
    # select packages, but the native executor and every execution-reachable
    # helper are independently retained. No list of historical planning-helper
    # names, signatures, or patch fingerprints confers execution equivalence.
    selection_only = {
        "_local_preventive_delta",
        "_local_preventive_manifests",
        "_local_functional_package_delta",
        "registry_contract_obligations",
        "exact_coverage_inventory",
        "_coverage_observation",
        "_local_pre_push_obligations",
        "_push_stage_focus",
        "changed_python_symbols",
    }
    native_execution = {
        "_execute_selectors",
        "_execute_selector_batch",
        "_execute_selector",
        "_collect_selected_batches",
        "preventive_environment",
    }
    editable = {
        "scripts/hunter_ci_impact.py",
        "scripts/hunter_validation_receipt.py",
        "scripts/hunter_validation_reuse.py",
        "scripts/hunter_workflow_state.py",
        "scripts/hunter_pre_ready_review.py",
    }
    # These are actual product/Hosted contract inputs. They retain their full
    # definition identity and must revalidate their real package consumers;
    # neither their presence nor retirement rewrites unrelated test execution.
    # No local executor, toolchain pin, pytest/configuration, signer or
    # validation-stage contract belongs to this category.
    domain_inputs = {
        ".github/workflows/hunter-trusted-preflight-upgrade.yml",
        "docs/CODE_WRITE_POLICY.json",
        "scripts/hunter_github_contract.py",
        "scripts/hunter_governance_review_v2.py",
        "scripts/hunter_merge_readiness_v2.py",
        "scripts/hunter_readiness_handoff.py",
        "scripts/hunter_defect_prevention_preflight.py",
        "scripts/hunter_review_orchestrator.py",
        "scripts/hunter_reviewer_collector.py",
    }

    def execution_structure(path: str, payload: bytes, revision: str) -> tuple[str, set[str]]:
        tree = ast.parse(payload)
        additions: set[str] = set()

        def fingerprint(node: ast.AST) -> str:
            return hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()

        # Exact additive pre-plan guards in the existing receipt producer.
        # These can only refuse execution or add authenticated plan metadata.
        # All other producer statements, including actual JUnit extraction
        # and status/durable signing, must compare exactly.
        additive_guards = {
            "execute_obligations": {
                "bf7e6d53892ae3760b3d89029dd88c23f23a5c10e2ec7ad2ee5cbe54b8b11868",
                "a8de471ca25adb6ae24a71dd723d5099fbc781f01c4a2bd1c9c1c83e473c9b28",
                "61b0e0a3578d550df0b8feceb51146b7401bcafb41fd0e292913dd7432582a79",
                "47afa37a5b14a188bb0575a40d8d58388e2bc69578ec35cb709e915684b5559f",
            },
            "__init__": {
                "0ab172af7effa1d109872d43108cbf6438d6e7c27ab0b2da46f67d9e6ec16330",
                "dac94d4d01a459ffc238212aa44b6b120a815bb92a0d2c4f60c75182ec52cea2",
                "d21a5ab7beb7ba12c20e0ba770e27e175d3c84eb054ed37e8c920e4d696d6ce5",
            },
            "_execute_selectors": {
                "93a73ed5608f94d6d3db16f0b884d23307cc9d3db6b29e50ed5e3e4b774bb3c4",
                "e48d58213fe8ed224749cb3a097877e12fe9cc1dfafb2d0a42493baa7b54a831",
            },
            "remember": {
                "e2ce6285cfb8ef9b9ef82b7371ae19f9ff114530ed231e7c2ca581390b10a86a",
                "4a76aacd4c87aebcde62c3fe49686c0b785d00f39804bed9893170cb67a665d8",
                "6c7ae1f0764611e0f91eed00c396d1ba7c7b1379b62cd75f81ac425577477ce3",
            },
            "seal": {
                "4a76aacd4c87aebcde62c3fe49686c0b785d00f39804bed9893170cb67a665d8",
                "ed6b42b8919ba7386a14d6c01eb539c818675b960a944676c9476bfb834cc8aa",
                "6842cbec9898a4fa89959748bc96f394e1902cdb7f778ccdfc37c76e37e58354",
                "e17dcbb772c300e567ebd5dc4f4b9d08ebc594d86afe20a71f35e31aa39acb28",
            },
        }

        def normalize_additions(node: ast.FunctionDef) -> None:
            allowed = additive_guards.get(node.name, set())
            if allowed:
                bodies = [node.body]
                if node.name in {"remember", "seal"}:
                    bodies.extend(stmt.body for stmt in node.body if isinstance(stmt, ast.Try))
                for body in bodies:
                    filtered = []
                    for stmt in body:
                        digest = fingerprint(stmt)
                        if digest in allowed:
                            additions.add(node.name + ":" + digest)
                            # The exact authenticated-observation extension
                            # preserves the previously approved native
                            # post-collection routing when no observation exists.
                            if node.name == "execute_obligations" and digest in {
                                "a8de471ca25adb6ae24a71dd723d5099fbc781f01c4a2bd1c9c1c83e473c9b28",
                                "61b0e0a3578d550df0b8feceb51146b7401bcafb41fd0e292913dd7432582a79",
                                "47afa37a5b14a188bb0575a40d8d58388e2bc69578ec35cb709e915684b5559f",
                            }:
                                additions.add(
                                    node.name + ":bf7e6d53892ae3760b3d89029dd88c23f23a5c10e2ec7ad2ee5cbe54b8b11868"
                                )
                                if digest in {
                                    "61b0e0a3578d550df0b8feceb51146b7401bcafb41fd0e292913dd7432582a79",
                                    "47afa37a5b14a188bb0575a40d8d58388e2bc69578ec35cb709e915684b5559f",
                                }:
                                    additions.add(
                                        node.name + ":a8de471ca25adb6ae24a71dd723d5099fbc781f01c4a2bd1c9c1c83e473c9b28"
                                    )
                                if digest == "47afa37a5b14a188bb0575a40d8d58388e2bc69578ec35cb709e915684b5559f":
                                    additions.add(
                                        node.name + ":61b0e0a3578d550df0b8feceb51146b7401bcafb41fd0e292913dd7432582a79"
                                    )
                        elif (
                            node.name == "seal"
                            and isinstance(stmt, ast.AnnAssign)
                            and digest == "6856ec6b29b748ba5e0e850d52490a909d5ca5e949f6526c38c3f46ae1a491eb"
                            and stmt.value is not None
                        ):
                            filtered.append(ast.Assign(targets=[stmt.target], value=stmt.value))
                        else:
                            filtered.append(stmt)
                    body[:] = filtered
            if node.name == "execute_obligations":
                for call in ast.walk(node):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == "_local_preventive_delta"
                    ):
                        for keyword in tuple(call.keywords):
                            if (
                                keyword.arg == "definition_gate"
                                and ast.unparse(keyword.value) == "incremental.definition_compatible_source"
                            ):
                                additions.add("authenticated-definition-gate")
                                call.keywords.remove(keyword)
                            elif keyword.arg == "trusted_base" and ast.unparse(keyword.value) == "incremental.base":
                                # Only the existing authenticated run's exact
                                # Base can be forwarded to the planning delta.
                                additions.add("authenticated-forward-base")
                                call.keywords.remove(keyword)

        postponed = any(
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
            for node in tree.body
        )

        def separate_full_proof(entry: str, callers: set[str]) -> None:
            """Retain the native contract; derive only the independent full-proof surface."""
            declarations: dict[str, ast.stmt] = {}
            for statement in tree.body:
                name = None
                if isinstance(statement, ast.FunctionDef):
                    name = statement.name
                elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
                    name = statement.target.id
                elif (
                    isinstance(statement, ast.Assign)
                    and len(statement.targets) == 1
                    and isinstance(statement.targets[0], ast.Name)
                ):
                    name = statement.targets[0].id
                if name is not None:
                    if name in declarations:
                        raise ValueError("ambiguous full-proof declaration")
                    declarations[name] = statement
            if not isinstance(declarations.get(entry), ast.FunctionDef):
                return

            def references(node: ast.AST) -> set[str]:
                # Resolve lexical scope: an inner helper named "record" is
                # not a call to the module-level full-lane recorder.
                import symtable

                table = symtable.symtable(ast.unparse(node), path, "exec")
                pending = [table]
                names: set[str] = set()
                while pending:
                    scope = pending.pop()
                    names.update(
                        symbol.get_name()
                        for symbol in scope.get_symbols()
                        if symbol.is_global() and symbol.is_referenced()
                    )
                    pending.extend(scope.get_children())
                return names & declarations.keys()

            edges = {name: references(node) for name, node in declarations.items()}

            def closure(roots: set[str]) -> set[str]:
                seen = set(roots)
                pending = list(roots)
                while pending:
                    for child in edges[pending.pop()] - seen:
                        seen.add(child)
                        pending.append(child)
                return seen

            reachable = closure({entry})
            native_roots = {name for name in declarations if "preventive" in name.lower()}
            for statement in tree.body:
                if isinstance(statement, ast.ClassDef) and statement.name in {"LocalPreventiveRun", "PreventiveSigner"}:
                    native_roots.update(references(statement))
            if entry in closure(native_roots):
                raise ValueError("native execution reaches the full-proof contract")
            protected: set[str] = set()
            for statement in tree.body:
                name = next((name for name, node in declarations.items() if node is statement), None)
                if name in reachable:
                    continue
                consumed = references(statement) & reachable
                if entry in consumed and name not in callers:
                    raise ValueError("native execution consumes the full-proof contract")
                protected.update(consumed - {entry})
            independent = reachable - closure(protected)
            if entry not in independent:
                raise ValueError("full-proof contract is shared with native execution")

            # Removing a declaration from the local projection must not hide
            # import-time effects, dynamic global access or shared mutation.
            for name in independent:
                node = declarations[name]
                if isinstance(node, ast.FunctionDef):
                    if node.decorator_list:
                        raise ValueError("full-proof decorator is executable")
                    for default in (*node.args.defaults, *node.args.kw_defaults):
                        if default is not None:
                            ast.literal_eval(default)
                    if not postponed and (
                        node.returns is not None
                        or any(arg.annotation is not None for arg in ast.walk(node.args) if isinstance(arg, ast.arg))
                    ):
                        raise ValueError("full-proof annotation is executable")
                    for item in ast.walk(node):
                        if isinstance(item, (ast.Global, ast.Nonlocal)):
                            raise ValueError("full-proof function mutates shared state")
                        if (
                            isinstance(item, ast.Call)
                            and isinstance(item.func, ast.Name)
                            and item.func.id
                            in {
                                "globals",
                                "locals",
                                "eval",
                                "exec",
                                "setattr",
                                "delattr",
                            }
                        ):
                            raise ValueError("full-proof function accesses opaque state")
                        if isinstance(item, (ast.Attribute, ast.Subscript)) and isinstance(
                            item.ctx, (ast.Store, ast.Del)
                        ):
                            owner = item.value
                            while isinstance(owner, (ast.Attribute, ast.Subscript)):
                                owner = owner.value
                            if isinstance(owner, ast.Name) and owner.id in declarations:
                                raise ValueError("full-proof function mutates a shared declaration")
                elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    value = node.value
                    if (
                        isinstance(value, ast.Call)
                        and len(value.args) == 1
                        and not value.keywords
                        and (ast.unparse(value.func) in {"re.compile", "frozenset"})
                    ):
                        literal = ast.literal_eval(value.args[0])
                        if ast.unparse(value.func) == "re.compile" and not isinstance(literal, str):
                            raise ValueError("unproven regular expression declaration")
                        if ast.unparse(value.func) == "frozenset" and not isinstance(literal, (set, tuple)):
                            raise ValueError("unproven immutable full-proof declaration")
                    else:
                        ast.literal_eval(value)
                    if isinstance(node, ast.AnnAssign) and not postponed:
                        raise ValueError("full-proof constant annotation is executable")
                else:
                    raise ValueError("unproven full-proof declaration")
            # Keep the actual public contract signature and every shared
            # declaration; full proof still uses exact unprojected bytes.
            boundary = declarations[entry]
            assert isinstance(boundary, ast.FunctionDef)
            boundary.body = [ast.Pass()]
            removed = {id(declarations[name]) for name in independent - {entry}}
            tree.body = [node for node in tree.body if id(node) not in removed]

        def normalize(body: list[ast.stmt], allowed: set[str], introduced: set[str]) -> list[ast.stmt]:
            result = []
            seen = set()
            for node in body:
                if isinstance(node, ast.FunctionDef):
                    normalize_additions(node)
                    if path == "scripts/hunter_ci_impact.py" and node.name == "_execute_selectors":
                        # Only the exact old package-stop tail and its
                        # replacement shared-checkpoint stop are equivalent
                        # for earlier successful bodies. Every other
                        # statement, runner and attribution remains strict.
                        for stmt in node.body:
                            if isinstance(stmt, ast.For) and isinstance(stmt.target, ast.Tuple):
                                if stmt.body and fingerprint(stmt.body[-1]) in {
                                    "5fa1122cff100dff80f32a5207ad9011dda8074ab0ca35a3ec061fc4b3a2f338",
                                    "3c6fbdc5ca7ffe0d197dc68f91331002ceb6d6b183a5024f6f80e483ac9cf6cf",
                                }:
                                    stmt.body[-1] = ast.Pass()
                    if path == "scripts/hunter_ci_impact.py" and node.name == "execute_obligations":
                        # Exact reviewed aggregation revisions after the
                        # existing additive observation normalization. Both
                        # retain unchanged test-body executor, final blocked
                        # verdict, coverage and signing; only independent
                        # execution continuation/collection routing differs.
                        if fingerprint(node) in {
                            "a096cca56d92cf1b4aa5797eb1b47877ef7d51934ca91077f91107e75adbf597",
                            "a239e6eb8cde75d8d11456aaf6508009cdeb925277f7b6adf1805816d2557822",
                        }:
                            node.body = [ast.Pass()]
                if isinstance(node, ast.FunctionDef) and node.name in allowed | introduced:
                    if node.name in seen or node.decorator_list:
                        raise ValueError("ambiguous or executable definition metadata")
                    seen.add(node.name)
                    if node.name in introduced:
                        defaults = list(zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True))
                        if (
                            not postponed
                            or node.args.defaults
                            or any(
                                value is not None
                                and not (
                                    node.name == "_functional_module_source"
                                    and arg.arg in {"literal_commands", "literal_constants"}
                                    and isinstance(value, ast.Constant)
                                    and value.value is None
                                )
                                for arg, value in defaults
                            )
                        ):
                            raise ValueError("introduced helper has unproven initialization")
                        additions.add("helper:" + node.name)
                        continue
                    if node.name == "_local_preventive_delta" and node.args.kwonlyargs:
                        if node.args.kwonlyargs[-1].arg == "trusted_base":
                            default = node.args.kw_defaults[-1]
                            if not postponed or not isinstance(default, ast.Constant) or default.value is not None:
                                raise ValueError("unproven forward Base default")
                            additions.add("optional-forward-base")
                            node.args.kwonlyargs.pop()
                            node.args.kw_defaults.pop()
                        if node.args.kwonlyargs and node.args.kwonlyargs[-1].arg == "definition_gate":
                            default = node.args.kw_defaults[-1]
                            if not postponed or not isinstance(default, ast.Constant) or default.value is not None:
                                raise ValueError("unproven definition gate default")
                            additions.add("optional-definition-gate")
                            node.args.kwonlyargs.pop()
                            node.args.kw_defaults.pop()
                    node.body = [ast.Pass()]
                result.append(node)
            return result

        if path == "scripts/hunter_ci_impact.py":
            # The existing coverage-plan contract imports this one pure
            # verifier; no arbitrary additions to executor imports are ignored.
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module == "hunter_workflow_state":
                    node.names = [alias for alias in node.names if alias.name != "verified_selector_transitions"]
            # Exact observation-only repair: independent coverage inventory
            # remains pre-execution, while optional reason truncation no
            # longer poisons its budget. The native collection, case
            # execution, status, signatures and durable checkpoint controls
            # outside these reviewed AST revisions still compare exactly.
            coverage_repairs = {
                "_incomplete_selection_record": {
                    "50f0e0edd2d310c0fc2e70d64c1c5492f528dbe6868b9d37b3af1cf29b4de863",
                    "171265f31792b3b32110eb0704d6720e439451389a7629f13536a0eca9c97d3e",
                },
                "_finalize_evidence": {
                    "93117998f00c197dc5ee4e7c4b627a498c70bcc0fe36ddc4be72a825f8352a8b",
                    "4c2cfa6f01ea92b799a688f3ca81f204e270bcd8b06decd125b166658a729550",
                },
                "enforce_preventive_obligations": {
                    "8d31976ff59071a5fc206fe3f62ed0158cb043ad75a4a6106e1270a1f4c568bb",
                    "614126d8eb5e9ffe85f2952f2287f37655e31af9a4f0ec588a601ce1dc230ad5",
                    "722900fddf85e95298beaeeea39b6ed36cb7898c0dc35f99da4c292be5f7d9e0",
                    "0e05c75febb3125d572fc700a24a2f6a462dd831f8eba2626e36207594f9e565",
                },
            }
            tree.body = [
                node
                for node in tree.body
                if not (
                    isinstance(node, ast.FunctionDef)
                    and node.name == "_incomplete_selection_reasons"
                    and fingerprint(node) == "777f2f77791aefe48643db689eb3a7c91f461b46199fefdfc21ff6a1783c1d7b"
                )
            ]
            for node in tree.body:
                if isinstance(node, ast.FunctionDef):
                    if fingerprint(node) in coverage_repairs.get(node.name, set()):
                        node.body = [ast.Pass()]
                        if (
                            node.name == "enforce_preventive_obligations"
                            and node.args.kwonlyargs[-1].arg == "include_local_stage_contracts"
                        ):
                            node.args.kwonlyargs.pop()
                            node.args.kw_defaults.pop()
                    elif node.name == "execute_obligations":
                        for member in node.body:
                            if (
                                isinstance(member, ast.FunctionDef)
                                and member.name == "finish"
                                and fingerprint(member)
                                in {
                                    "f3db6f518585d48cd0f23e6122310e4257c41957797622c772226b6a839617dc",
                                    "b3ef84217f754ea4673d3e208b4c5406386456a8154743f40923dda343b41a2c",
                                }
                            ):
                                member.body = [ast.Pass()]
            # The exact two observation-only implementations intern the same
            # cause bytes before/after resolution. Native execution, plan
            # admission, and all unknown/expanded/wire/ratio bounds outside
            # these reviewed methods still compare exactly.
            cause_interning_revisions = {
                "register": {
                    "1ed043aebcd037092987f30cb320cc061d598ad3096f3b04831046e222ab43bb",
                    "7425c6e602f1dad3a4bb9b73af7a07c6bde95e1ece8cebd88a71498b3e50662c",
                },
                "attach": {
                    "043eea86e6ef5b19d7b36271ec05ab2cb3f34252c83d1c4087e8dd0246c03401",
                    "bb7f48c71210aec19a3923352e6a4b9b32b6ac911718ed725c5861354db58714",
                },
            }
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name == "SelectionTrace":
                    for member in node.body:
                        if isinstance(member, ast.FunctionDef) and fingerprint(member) in cause_interning_revisions.get(
                            member.name, set()
                        ):
                            member.body = [ast.Pass()]
            # Exact shell-transport canonicalization applies to the actual
            # pytest environment, independently bound by the environment
            # identity. A prior mismatched effective context is not admitted
            # merely because the implementation has compatible definitions.
            for node in tree.body:
                if (
                    isinstance(node, ast.FunctionDef)
                    and node.name == "preventive_environment"
                    and fingerprint(node)
                    in {
                        "b4cdbb6d78ef86472f76232e37252e0d98ee489bcd3812f0a59e8a3c609c23e3",
                        "8e856cc29e64fc327d28c020922c84a75d2c198f6cd336d154c71f7fa95e03f0",
                    }
                ):
                    node.body = [ast.Pass()]
            # Exact historical parser repair, not a general permission to
            # alter JUnit evidence production. Every reused case is checked
            # again against the current exact native collection; arbitrary
            # future parser edits fail the definition migration comparison.
            identity_repairs = {
                # Exact failure-identifier reporting only; body invocation,
                # attribution, success predicates and signed cases are unchanged.
                "_execute_selector_batch": {
                    "b5a8174fade922c9384f8c89c74648971f2be69183841d2650d218f29d065ad0",
                    "68ed4a945baf0e66d2e896f5f3defbac37236b2c80537f2823801ff4f034ad4a",
                },
                "_environment_deferred_focus": {
                    "7cf95db31c4c94abf7aaa4dfc27378bcefecaa67405d4c7806ef1d58f5a68417",
                    "85ec3e8f4eb3b0d2d6c564e86769614eaf00b9cb5c72303b2272f91293bc64b8",
                    # Exact protected image receipt pair migration: supplemental
                    # route only; local/Hosted execution proof remains unproven.
                    "0af1487ca65b20e4d2c2dd34c3069c5f19740a51ce29a73b0ec2fce0326489f5",
                    "bb862df0b835f465cc41700d8b4de9d1d78b6367cd0d41fabfe322f582604d70",
                },
                "_junit_case_identity": {
                    "e659a03e3f692e34b8eb7f06a1493a4109adc71279f1c5c145c0c426f976b434",
                    "57230e69902a49e3c9026f41f5648871240063e70aa1696c95f26b6b9cd19a74",
                },
                "_junit_selector_identity": {
                    "af76349d697fd59b7a2aecedc76d0b3574410ed25bac0fe4476dba646ca3ed01",
                    "709f8be8538b08a57316d7d739a35fc4f2f042dc07f39aeb78f8ee24e59f826e",
                },
            }
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == "_environment_deferred_focus":
                    # Sonar's noncapturing grouping of the same lookahead is
                    # syntactic only. Canonicalize just the exact literal pair;
                    # every other AST node must still match an existing proof.
                    for literal in ast.walk(node):
                        if (
                            isinstance(literal, ast.Constant)
                            and literal.value
                            == b"^### Local image build receipt \\([0-9]{4}-[0-9]{2}-[0-9]{2}\\)\\r?\\n(.*?)(?=(?:^#{1,3} |\\Z))"
                        ):
                            literal.value = b"^### Local image build receipt \\([0-9]{4}-[0-9]{2}-[0-9]{2}\\)\\r?\\n(.*?)(?=^#{1,3} |\\Z)"
                if isinstance(node, ast.FunctionDef) and fingerprint(node) in identity_repairs.get(node.name, set()):
                    node.body = [ast.Pass()]
                    if node.name == "_environment_deferred_focus":
                        if node.args.args[-1].arg == "independent":
                            node.args.args.pop()
                            node.args.defaults.pop()
            # Planning helper revisions are classified below by the single
            # reachability/effects contract. Helpers shared with execution
            # remain in the exact AST comparison; no name or fingerprint
            # confers a separate planning-only admission.
            tree.body = [
                node
                for node in tree.body
                if not (
                    isinstance(node, ast.Assign)
                    and fingerprint(node)
                    in {
                        "2788a632e8ca0e4007b244e5cad8562c667955227fc0b974e7e05216a9dd39d8",
                        "412436f5f7a982efdd50baa7a6b9f277fa5e2fcdfb30af90dea4ab7b3b54a29a",
                        "de2123056f67c71cb88c3094ebcc1738e01617f9b0d3101b15489ff6f02ed01a",
                    }
                )
            ]
            # The removed pinned Valuation profile was observation-only.
            # Exact historical and generic-only Shadow selectors cannot run
            # test bodies, grant reuse or change the signed local executor.
            tree.body = [
                node
                for node in tree.body
                if fingerprint(node)
                not in {
                    "cc854422fb0e0628a437dcffc8a04f7948aaa7b012c74546f2eeb8d0ecdf8a5c",
                    "90bb82365a42010c9ebff288005f353af062f7d66b3a256010182b3f60373467",
                    "2d42737cedfe791fb19dbebd30699601ff84717ce87f2c3a59b5fe2c7a669e09",
                    "8c7ec362727042350aa1f5180125810e220553f06bceb349803a5c267e518429",
                }
            ]
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == "incremental_shadow_inputs":
                    if fingerprint(node) not in {
                        "a7e9e480c6a8e39d69028c0d76b0c9bfbb7950d9b1f98deeb88cfac4bb587e71",
                        "73286b917308d0b73b332fed62a2d439352179a149dcc557fb162b874a0ba3df",
                    }:
                        raise ValueError("unproven retired observation profile migration")
                    node.body = [ast.Pass()]
            # Keep the existing execution/continuation normalization, then
            # derive the planning surface from the actual local call graph.
            # Import-time statements and every unclassified declaration stay
            # in the execution identity. A helper shared with the executor is
            # never excluded merely because the planner also calls it.
            tree.body = normalize(tree.body, set(), set())
            functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
            if len(functions) != sum(isinstance(n, ast.FunctionDef) for n in tree.body):
                raise ValueError("ambiguous local execution declaration")

            def references(node: ast.AST) -> set[str]:
                return {
                    item.id
                    for item in ast.walk(node)
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load) and item.id in functions
                }

            edges = {name: references(node) for name, node in functions.items()}

            def closure(roots: set[str]) -> set[str]:
                seen = set(roots) & functions.keys()
                pending = list(seen)
                while pending:
                    for child in edges[pending.pop()] - seen:
                        seen.add(child)
                        pending.append(child)
                return seen

            planning = closure(selection_only)
            protected = closure(native_execution)
            # Unclassified functions can call the entry points to obtain a
            # plan; direct access to private shared helpers, however, makes
            # those helpers part of the retained contract.
            for name in functions.keys() - planning:
                protected.update(closure((edges[name] & planning) - selection_only))
            for statement in tree.body:
                if isinstance(statement, ast.FunctionDef):
                    protected.update(references(statement.args))
                    if statement.returns is not None:
                        protected.update(references(statement.returns))
                    for decorator in statement.decorator_list:
                        protected.update(references(decorator))
                elif not (
                    isinstance(statement, ast.If)
                    and ast.unparse(statement.test) == "__name__ == '__main__'"
                    and not statement.orelse
                ):
                    protected.update(references(statement))
            protected.update(closure(protected))
            candidates = planning - protected
            # Calling a native body runner from purported planning code is an
            # execution dependency, not an admissible selection revision.
            coupled = {name for name in candidates if closure({name}) & native_execution}
            candidates -= coupled
            # Every candidate must have non-executable declaration metadata.
            # Keep a canonical record of externally effective operations:
            # selection changes cannot add a subprocess, mutable global,
            # signer, receipt write, or dynamic dispatch unnoticed.
            effects: list[tuple[str, str]] = []
            module_bindings = {
                alias.asname or alias.name.split(".", 1)[0]
                for statement in tree.body
                if isinstance(statement, (ast.Import, ast.ImportFrom))
                for alias in statement.names
            }
            module_bindings.update(
                n.id
                for statement in tree.body
                if isinstance(statement, (ast.Assign, ast.AnnAssign))
                for n in ast.walk(statement)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            )
            for name in sorted(candidates):
                node = functions[name]
                if node.decorator_list:
                    raise ValueError("planning declaration runs a decorator")
                for default in (*node.args.defaults, *node.args.kw_defaults):
                    if default is not None:
                        ast.literal_eval(default)
                if not postponed and (
                    node.returns is not None
                    or any(arg.annotation is not None for arg in ast.walk(node.args) if isinstance(arg, ast.arg))
                ):
                    raise ValueError("planning declaration has executable annotations")
                for item in ast.walk(node):
                    if isinstance(item, (ast.Global, ast.Nonlocal)):
                        effects.append((name, ast.dump(item, include_attributes=False)))
                    elif isinstance(item, (ast.Attribute, ast.Subscript)) and isinstance(
                        item.ctx, (ast.Store, ast.Del)
                    ):
                        owner = item.value
                        while isinstance(owner, (ast.Attribute, ast.Subscript)):
                            owner = owner.value
                        if isinstance(owner, ast.Name) and (owner.id in module_bindings or owner.id in functions):
                            effects.append((name, ast.dump(item, include_attributes=False)))
                    elif isinstance(item, ast.Call):
                        operation = item.func
                        label = getattr(operation, "attr", getattr(operation, "id", ""))
                        if (
                            label
                            in {
                                "eval",
                                "exec",
                                "globals",
                                "locals",
                                "setattr",
                                "delattr",
                                "open",
                                "write_text",
                                "write_bytes",
                                "unlink",
                                "rename",
                                "mkdir",
                                "freeze_plan",
                                "remember",
                                "remember_reuse",
                                "seal",
                                "sign",
                            }
                            or isinstance(operation, ast.Attribute)
                            and isinstance(operation.value, ast.Name)
                            and operation.value.id in {"subprocess", "os", "shutil"}
                        ):
                            effects.append((name, ast.dump(item, include_attributes=False)))
            tree.body = [
                node for node in tree.body if not isinstance(node, ast.FunctionDef) or node.name not in candidates
            ]
            if effects:
                tree.body.append(ast.Expr(value=ast.Constant(value=json.dumps(sorted(effects)))))
        elif path == "scripts/hunter_workflow_state.py":
            # Existing registry coverage planning is not a test-body
            # execution mechanism. Only closed pure imports/new helper names
            # and optional source-readers can differ.
            allowed_imports = {"ast", "hashlib", "re"}
            tree.body = [
                node
                for node in tree.body
                if not (
                    isinstance(node, ast.Import)
                    and len(node.names) == 1
                    and node.names[0].name in allowed_imports
                    and node.names[0].asname is None
                )
                and not (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "collections.abc"
                    and [(alias.name, alias.asname) for alias in node.names] == [("Callable", None), ("Mapping", None)]
                )
            ]
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == "coverage_requirement_inventory":
                    if [arg.arg for arg in node.args.kwonlyargs] == ["read_previous", "read_current"]:
                        if not postponed or any(
                            not isinstance(default, ast.Constant) or default.value is not None
                            for default in node.args.kw_defaults
                        ):
                            raise ValueError("unproven registry inventory reader default")
                        node.args.kwonlyargs = []
                        node.args.kw_defaults = []
            tree.body = normalize(
                tree.body,
                {"coverage_requirement_inventory"},
                {"verified_selector_transitions", "_transitioned_selectors"},
            )
        elif path == "scripts/hunter_pre_ready_review.py":
            # The existing immutable constant may move into the shared
            # handoff module; independently read its exact value at this
            # revision instead of normalizing a candidate-supplied path.
            value = ".hunter/pre-ready-hostile-review.json"
            filtered = []
            for node in tree.body:
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "REVIEW_RELATIVE_PATH"
                    and isinstance(node.value, ast.Constant)
                    and node.value.value == value
                ):
                    continue
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "hunter_readiness_handoff"
                    and [(alias.name, alias.asname) for alias in node.names]
                    in ([("REVIEW_RELATIVE_PATH", "REVIEW_RELATIVE_PATH")], [("REVIEW_RELATIVE_PATH", None)])
                ):
                    owner = ast.parse(git_bytes("cat-file", "blob", f"{revision}:scripts/hunter_readiness_handoff.py"))
                    assignments = [
                        stmt
                        for stmt in owner.body
                        if isinstance(stmt, ast.Assign)
                        and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)
                        and stmt.targets[0].id == "REVIEW_RELATIVE_PATH"
                    ]
                    if (
                        len(assignments) != 1
                        or not isinstance(assignments[0].value, ast.Constant)
                        or assignments[0].value.value != value
                    ):
                        raise ValueError("shared immutable review path drift")
                    continue
                filtered.append(node)
            tree.body = filtered
        elif path == "scripts/hunter_validation_receipt.py":
            separate_full_proof("live_contract_identity", {"current_identity"})
            # Exact environment migration: identical old OS/byte evidence
            # remains usable, metadata drift rehashes bytes and now also needs
            # a signed stable-terminal semantic witness. No broader local
            # execution/verification change is admitted here.
            environment_repairs = {
                "_preventive_environment_inventory": {
                    "2263dfc75760539bf0d0c7c964bb7654ac6d8b23c61088f4e1ed561146d4cc28",
                    "7981c6ad410f25ed9b8b28336432421748fce31b29d80144e153aca8e160ac8b",
                },
                "preventive_environment_snapshot": {
                    "008d6b96ea15ca4107187138f359bb3d153ada752f85c3592b22b57b804aa9c6",
                    "fcb57482858f3000499778478e846f8b27868e39f385452dd01cb09de6af2c02",
                },
            }
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and fingerprint(node) in environment_repairs.get(node.name, set()):
                    node.body = [ast.Pass()]
                    if node.name == "_preventive_environment_inventory":
                        # Only the two exact versions may normalize the
                        # return annotation extended with semantic context.
                        node.returns = None
            # Exact lossless transport migration; the prior signed logical
            # evidence, verifier identity, bounds and atomic writes remain.
            storage_repairs = {
                "load_preventive_checkpoint": {
                    "a0a150a5474f760ff15a97b50f11ef55457b4366a7c0fc2c9c66cb52ef3f56d4",
                    "bb8b01c407d5bfd835464021813083851f4d7c4839ba4307d01d4321f88114ae",
                    "c5244e3e7519c4c69e15819636123fc99c51005ad0c12e7ae527fce68e364e18",
                },
                "store_preventive_checkpoint": {
                    "91be0530f7870fe61d9e5a8ba3acb629a189c50ea51f83dd7babe243a8e61446",
                    "73d639e4cc3fd18b0ecea55552af03ca3b2550351f0f9b195786b2cef93299b9",
                    "89c0fa2c36858133c851c6f47638da6d820bc38b0fa503a7bad1d12dc18d6432",
                    "aa67feebc1415f82401f460d0f20c7229bbf0156d469df28e0a27d80482b5272",
                    "432de7846fcd4c55e9d04348ada18d0f12ad427fd23a751819d10d4a93a94c9c",
                },
            }
            storage_additions = {
                "PreventiveCheckpointWriter": {
                    "18d14b48146ea71f326715bb0df2c9d4a4019595b8da379ebc4bf4a0b020ddf0",
                },
                "_preventive_decode_envelope": {
                    "ff9416be282a4782599c8c3e6be589d81a844d0d5d42c0460bdb6e990100ce4c",
                },
                "_preventive_get_object": {
                    "696a3571c5569a0db564d95f29e7abde5d681ccac323ca8010d46ee3b31a9a0d",
                },
                "_preventive_object_path": {
                    "3059ad6ed6c7de313bb435d87eb9ebccfc09246710ad15eb3dc803641557b397",
                },
                "_preventive_page_tree": {
                    "6dc0710e02aff64b3119f5433a1e3753940b8b4f2b58847c8dfcaee362268b59",
                },
                "_preventive_put_object": {
                    "c82247a4012efd48401b008ca8c0d16e44c84bd0112e176ec1e9d35101f31a12",
                },
                "_preventive_read_bounded": {
                    "00d30aae2fb955853a16111467890781e8d7a114b5b8cdbc4b5dc1b87283e8e9",
                },
                "_preventive_restore_envelope": {
                    "19f9028d6c04915d4df741035d440e044c10b87b377da264385afd063c4d8c38",
                    "5ed5a4cf9ab6c4f3fb66567a1f3c06c339cde161d66e053c32611a6cabbf5a5b",
                },
                "_preventive_restore_tree": {
                    "49d1a48c2832a3a3d41fd94186bbc64119579336237a8e1dc289c5f381375a97",
                    "ac65b04df15321661cd28b7e32651d9254222b7bf42f2a3f65080d4800be19e0",
                },
                "authenticated_preventive_observation": {
                    "cbece80986b52c97fd0cb9f0669f3192813cbeee362d80f55aae86184b1bdc85",
                },
                "open_preventive_checkpoint": {
                    "eb70d6c1dcc46c0da44caf65d0bff1e7a28cfcfa669c24308a41049ea5f2b44d",
                },
                "recover_preventive_checkpoint": {
                    "45a4c20308fd968cfbbed4d9a085ca569a80cbd2e055844802ef40e4c00c7138",
                },
            }
            tree.body = [
                node
                for node in tree.body
                if not (
                    isinstance(node, (ast.FunctionDef, ast.ClassDef))
                    and fingerprint(node) in storage_additions.get(node.name, set())
                )
            ]
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and fingerprint(node) in storage_repairs.get(node.name, set()):
                    node.body = [ast.Pass()]
                    if node.name == "store_preventive_checkpoint":
                        # Only the exact admitted transport versions may
                        # normalize the optional writer-session parameters.
                        old_signature = ast.parse(
                            "def f(root: Path, document: dict[str, Any], signer: PreventiveSigner) -> bool: pass"
                        ).body[0]
                        assert isinstance(old_signature, ast.FunctionDef)
                        node.args = old_signature.args
            tree.body = normalize(
                tree.body,
                set(),
                {
                    "local_preventive_definition_compatible",
                    "_preventive_map_large_arrays",
                    "_pack_preventive_document",
                    "_unpack_preventive_document",
                },
            )
        elif path == "scripts/hunter_validation_reuse.py":
            separate_full_proof("compute_tested_tree_digest", {"find_previous_proven_head", "verify_equivalence"})
            # Exactly reviewed session/dirty-record and Base-lineage revisions.
            # Immutable unit fields, signatures, independently verified source
            # plans and ancestry remain strict; arbitrary revisions refuse.
            checkpoint_transport = {
                "__init__": {
                    "71b24892259e166bbc3421052efe3cb836aa5a1a94b6b86c9defc5561eaf0f7b",
                    "b0856ce1c95166763e153d9174fc2aad81362ae09493ff80e2e0b34e8ac9c72d",
                    "7d40b8b1e24f4e60938bb76a1a3620102294e124e6cf84c67e1c6d67d43d8331",
                },
                "_source_valid": {
                    "11e16617e2ea39081878ec00eff69298907f564ad2cdd01aa06dbbcd49b92edb",
                    "25523d39b2443c3e3d7cfd5df98f04dcab67eca3f6b0b39c25ddda05a89c8892",
                },
                "remember": {
                    "0be34ef58bf85a35bf89e832c5026f1c7c369ecaebb3ed1bf059b6d36a038966",
                    "30fcbe778d23df0f36a8a67abf43e3ae811c1de911f36c7bb3c37a83ce5dbdb5",
                },
                "remember_reuse": {
                    "0a31fafbc880630cc63a5c7dec37fdac6b22b91e44b18c70ffd41049e1eb0e9a",
                    "de94b1a3a07026881d03b550b10eefdace0cffa7a96c7b7af9ee5950c957414f",
                },
                "seal": {
                    "6aa63716616ebb2492dd7b2e1d3280a80f052442173d0e52be8c5d2a8c882184",
                    "a8f07be29866f5070d22a0d4bc42e6026123fd39823e397a03ed592ccdd610b1",
                    "dbec59a96233b0a6af2579ba0b8598d5a540887ba97730b6d9910175f2b966fc",
                },
            }
            for node in tree.body:
                if isinstance(node, ast.ClassDef) and node.name == "LocalPreventiveRun":
                    node.body = [
                        member
                        for member in node.body
                        if not (
                            isinstance(member, ast.FunctionDef)
                            and member.name == "_adjust_plan_reference"
                            and fingerprint(member)
                            == "88f4ab438decffc01475a0a99f81dc637b322db71c5d1f858d6720247a4a4ed1"
                        )
                    ]
                    for member in node.body:
                        if isinstance(member, ast.FunctionDef) and fingerprint(member) in checkpoint_transport.get(
                            member.name, set()
                        ):
                            member.body = [ast.Pass()]
                    node.body = normalize(
                        node.body,
                        {"reuse"},
                        {
                            "definition_compatible_source",
                            "freeze_plan",
                            "_planned_manifest",
                            "_source_plan_valid",
                            "_plan_inputs",
                        },
                    )
        return ast.dump(tree, include_attributes=False), additions

    try:
        # The source definition is independently reconstructed, never simply
        # accepted from the package or guessed from an unchanged current HEAD.
        old, new = entries(source), entries(head)
        if old.keys() != new.keys() or not set(DEFINITION_PATHS) <= old.keys():
            return False
        parts = [RECEIPT_SCHEMA, FULL_LANE]
        for name, command in preflight.NORMAL_QUALITY_GATES:
            parts.append(f"gate:{name}:{' '.join(command)}")
        for path, (old_mode, old_oid) in sorted(old.items()):
            new_mode, new_oid = new[path]
            if new_mode != old_mode:
                return False
            payload = (root / path).read_bytes()
            if hashlib.sha1(f"blob {len(payload)}\0".encode() + payload, usedforsecurity=False).hexdigest() != new_oid:
                return False
            source_payload = payload if old_oid == new_oid else git_bytes("cat-file", "blob", f"{source}:{path}")
            # The exact documented #532 local stage consolidation changes
            # planning responsibility, not test-body execution. No arbitrary
            # validation-stage document changes may claim local compatibility.
            stage_consolidation = path == "docs/VALIDATION_STAGE_CONTRACT.json" and (
                hashlib.sha256(source_payload).hexdigest(),
                hashlib.sha256(payload).hexdigest(),
            ) in {
                (
                    "89338d9a810fd955f7e5ea47fbfe953e88ab5f99524a18586231e8d207277b1a",
                    "91e2f38a956572af062198c33884672c404cb7b2c513e5da963e152f82d9a4e0",
                ),
                # Exact owner-approved stage ownership narrowing: existing body execution and Hosted authority unchanged.
                (
                    "89338d9a810fd955f7e5ea47fbfe953e88ab5f99524a18586231e8d207277b1a",
                    "f9378ce52e891ca68d2a14fc1ef3227737c313034329eb36e20bd32e3cbc5784",
                ),
                (
                    "91e2f38a956572af062198c33884672c404cb7b2c513e5da963e152f82d9a4e0",
                    "f9378ce52e891ca68d2a14fc1ef3227737c313034329eb36e20bd32e3cbc5784",
                ),
                (
                    "0ff516c310a87659a6e90ae2085502bf06c4b49b85817143d7468f875dd651cc",
                    "f9378ce52e891ca68d2a14fc1ef3227737c313034329eb36e20bd32e3cbc5784",
                ),
                # The human Merge prohibition is clarified explicitly. The
                # current per-package plan still sees the raw document delta.
                (
                    "89338d9a810fd955f7e5ea47fbfe953e88ab5f99524a18586231e8d207277b1a",
                    "0ff516c310a87659a6e90ae2085502bf06c4b49b85817143d7468f875dd651cc",
                ),
                (
                    "91e2f38a956572af062198c33884672c404cb7b2c513e5da963e152f82d9a4e0",
                    "0ff516c310a87659a6e90ae2085502bf06c4b49b85817143d7468f875dd651cc",
                ),
            }
            if old_oid != new_oid and path not in domain_inputs and not stage_consolidation:
                if path not in editable:
                    return False
                before_structure, before_additions = execution_structure(path, source_payload, source)
                after_structure, after_additions = execution_structure(path, payload, head)
                if before_structure != after_structure or not before_additions <= after_additions:
                    return False
            parts.append(f"file:{path}:{hashlib.sha256(source_payload).hexdigest()}")
        return _digest(parts) == source_definition
    except (OSError, ValueError, UnicodeError, SyntaxError, subprocess.SubprocessError, ValidationEvidenceUnavailable):
        return False


def normalize_ruleset(ruleset_detail: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a GitHub Ruleset object keeping only security-relevant fields."""
    return {
        "id": ruleset_detail.get("id"),
        "name": str(ruleset_detail.get("name") or "").strip(),
        "enforcement": str(ruleset_detail.get("enforcement") or "").strip(),
        "target": str(ruleset_detail.get("target") or "").strip(),
        "conditions": ruleset_detail.get("conditions"),
        "rules": ruleset_detail.get("rules"),
        "bypass_actors": ruleset_detail.get("bypass_actors"),
    }


#: An owner/repo pair named by a GitHub https or ssh remote URL.
_REMOTE_OWNER_REPO = re.compile(r"github\.com[:/](?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:/)?\Z")


def repository_from_remotes(root: Path | None = None) -> str | None:
    """The canonical/base repository this clone belongs to, or ``None``.

    Hosted Candidate Admission reads the governing Issue from the base repository
    of the pull request. In a fork workflow that is the ``upstream`` remote, never
    the contributor's ``origin`` fork, so ``upstream`` is preferred when present;
    ``origin`` remains the canonical repository in a direct clone, where no fork
    exists. Preferring ``origin`` blindly was the PR #443 divergence: it read a
    fork's Issue mirror (or nothing) and reported readiness the hosted gate never
    granted.
    """
    for remote in ("upstream", "origin"):
        try:
            url = _run_git(root or Path.cwd(), "config", "--get", f"remote.{remote}.url")
        except RuntimeError:
            continue
        match = _REMOTE_OWNER_REPO.search(url)
        if match is not None:
            return match.group("repo")
    return None


def github_access_token() -> str | None:
    """A GitHub API token: the explicit environment or the ``gh`` CLI's own."""
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        return token
    try:
        completed = subprocess.run(("gh", "auth", "token"), check=False, capture_output=True, text=True)
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def live_contract_identity(
    root: Path,
    repository: str | None = None,
    token: str | None = None,
    *,
    require_live: bool = False,
) -> str:
    """Compute the deterministic HGCC-1 contract identity combining local policies and live GitHub Rulesets.

    Uses the existing read-only HGCC observer and governed REST transport.
    Fails closed if live contract observation is required/configured but unavailable or unverifiable.
    """
    parts: list[str] = [RECEIPT_SCHEMA, "hgcc1-contract"]

    for relative in ("docs/CODE_WRITE_POLICY.json", "docs/VALIDATION_STAGE_CONTRACT.json"):
        path = root / relative
        try:
            payload = path.read_bytes()
            parts.append(f"file:{relative}:{hashlib.sha256(payload).hexdigest()}")
        except OSError as exc:
            raise ValidationEvidenceUnavailable(f"contract file unreadable: {relative} ({exc})") from exc

    repo = repository or repository_from_remotes(root)
    tok = token or github_access_token()

    if repo and tok:
        try:
            from hunter_github_contract import observe_contract
            from hunter_github_transport import request_rest_json

            def authenticated_get(path: str) -> Any:
                return request_rest_json(
                    url=f"https://api.github.com/{path}",
                    method="GET",
                    headers={},
                    data=None,
                    token=tok,
                    what="GET repository API request",
                )

            contract = observe_contract(repo, get=authenticated_get, require_current_details=True)
            active_rulesets = [
                normalize_ruleset({**detail, "enforcement": "active"})
                for detail in contract["rulesets"]
                if detail.get("target") in ("branch", "pull_request")
            ]
            active_rulesets.sort(key=lambda r: int(r.get("id") or 0))
            ruleset_bytes = json.dumps(active_rulesets, sort_keys=True, separators=(",", ":")).encode("utf-8")
            parts.append(f"live_rulesets:{repo}:{hashlib.sha256(ruleset_bytes).hexdigest()}")
        except Exception as exc:
            raise ValidationEvidenceUnavailable(
                f"live HGCC-1 contract observation is unavailable or unverifiable ({exc})"
            ) from exc
    elif require_live:
        raise ValidationEvidenceUnavailable(
            "live HGCC-1 contract observation is required but repository or GitHub token is unavailable"
        )

    return _digest(parts)


def measured_toolchain() -> dict[str, str]:
    """The versions actually installed in this interpreter."""
    resolved = {"python": ".".join(str(part) for part in sys.version_info[:3])}
    for name in TOOLCHAIN_DISTRIBUTIONS:
        try:
            resolved[name] = metadata.version(name)
        except metadata.PackageNotFoundError as exc:
            raise ValidationEvidenceUnavailable(f"validation toolchain distribution is missing: {name}") from exc
    return resolved


def pinned_toolchain(root: Path) -> dict[str, str]:
    """The versions the tree pins for the full lane."""
    interpreters: set[str] = set()
    for relative in _TOOLCHAIN_PIN_WORKFLOWS:
        path = root / relative
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValidationEvidenceUnavailable(f"toolchain pin file is unreadable: {relative} ({exc})") from exc
        found = _PYTHON_VERSION_RE.findall(content)
        if not found:
            raise ValidationEvidenceUnavailable(f"{relative} pins no interpreter version")
        interpreters.update(found)
    if len(interpreters) != 1:
        raise ValidationEvidenceUnavailable(
            f"validation workflows disagree on the pinned interpreter: {sorted(interpreters)}"
        )

    constraints = root / "requirements" / "ci-constraints.txt"
    try:
        lines = constraints.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ValidationEvidenceUnavailable(f"toolchain constraints are unreadable ({exc})") from exc

    pins: dict[str, str] = {}
    for line in lines:
        match = _PIN_RE.match(line)
        if match is None:
            continue
        pins[match.group(1).strip().lower().replace("_", "-")] = match.group(2).strip()

    resolved = {"python": interpreters.pop()}
    for name in TOOLCHAIN_DISTRIBUTIONS:
        pinned = pins.get(name)
        if pinned is None:
            raise ValidationEvidenceUnavailable(f"requirements/ci-constraints.txt pins no version for {name}")
        resolved[name] = pinned
    return resolved


def toolchain_identity(toolchain: Mapping[str, str]) -> str:
    return _digest(f"{name}=={version}" for name, version in sorted(toolchain.items()))


@dataclass(frozen=True)
class ValidationIdentity:
    """What a proof must be a proof *of* to be reusable."""

    content: str
    definition: str
    toolchain: str
    contract: str = ""


def current_identity(
    root: Path,
    repository: str | None = None,
    token: str | None = None,
    *,
    require_live: bool = False,
) -> ValidationIdentity:
    return ValidationIdentity(
        content=content_identity(root),
        definition=definition_identity(root),
        toolchain=toolchain_identity(measured_toolchain()),
        contract=live_contract_identity(root, repository, token, require_live=require_live),
    )


def _text(document: Mapping[str, object], key: str) -> tuple[str, str]:
    value = document.get(key)
    if not isinstance(value, str) or not value.strip():
        return "", f"{key} must be a non-empty string"
    return value.strip(), ""


@dataclass(frozen=True)
class ValidationReceipt:
    """A recorded claim that one lane ran, over one identity, with one result."""

    lane: str
    result: str
    head_sha: str
    content_identity: str
    definition_identity: str
    toolchain_identity: str
    produced_at: datetime
    produced_by: str
    contract_identity: str = ""

    @classmethod
    def from_document(cls, document: object) -> tuple[ValidationReceipt | None, str]:
        """Parse a receipt, refusing anything that is not exactly one."""
        if not isinstance(document, Mapping):
            return None, "receipt must be a JSON object"
        schema = document.get("schema")
        if schema != RECEIPT_SCHEMA:
            return None, f"unsupported receipt schema {schema!r}"

        values: dict[str, str] = {}
        for key in (
            "lane",
            "result",
            "head_sha",
            "content_identity",
            "definition_identity",
            "toolchain_identity",
            "produced_at",
            "produced_by",
        ):
            value, problem = _text(document, key)
            if problem:
                return None, problem
            values[key] = value

        contract_id = str(document.get("contract_identity") or "").strip()

        if values["lane"] not in LANES:
            return None, f"unsupported receipt lane {values['lane']!r}"
        if values["result"] not in RESULTS:
            return None, f"unsupported receipt result {values['result']!r}"
        try:
            produced_at = datetime.fromisoformat(values["produced_at"].replace("Z", "+00:00"))
        except ValueError:
            return None, f"produced_at is not an ISO-8601 instant: {values['produced_at']!r}"
        if produced_at.tzinfo is None:
            return None, "produced_at must carry an explicit timezone"

        return (
            cls(
                lane=values["lane"],
                result=values["result"],
                head_sha=values["head_sha"],
                content_identity=values["content_identity"],
                definition_identity=values["definition_identity"],
                toolchain_identity=values["toolchain_identity"],
                produced_at=produced_at.astimezone(UTC),
                produced_by=values["produced_by"],
                contract_identity=contract_id,
            ),
            "",
        )

    def to_document(self) -> dict[str, str]:
        doc = {
            "schema": RECEIPT_SCHEMA,
            "lane": self.lane,
            "result": self.result,
            "head_sha": self.head_sha,
            "content_identity": self.content_identity,
            "definition_identity": self.definition_identity,
            "toolchain_identity": self.toolchain_identity,
            "produced_at": self.produced_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "produced_by": self.produced_by,
        }
        if self.contract_identity:
            doc["contract_identity"] = self.contract_identity
        return doc


def verify(
    receipt: ValidationReceipt,
    expected: ValidationIdentity,
    *,
    head_sha: str,
    now: datetime | None = None,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
) -> str | None:
    """Return why ``receipt`` may not be reused, or ``None`` when it may."""
    if receipt.lane != FULL_LANE:
        return f"receipt is for the {receipt.lane!r} lane, not the full repository lane"
    if receipt.result != PASSED:
        return f"receipt records result {receipt.result!r}, which is not a proof"
    if receipt.content_identity != expected.content:
        return f"receipt content identity {receipt.content_identity} is not {expected.content}"
    if receipt.head_sha != head_sha:
        return f"receipt head {receipt.head_sha} is foreign to {head_sha}"
    if receipt.definition_identity != expected.definition:
        return "validation definition changed since the receipt was produced"
    if receipt.toolchain_identity != expected.toolchain:
        return "validation toolchain changed since the receipt was produced"
    if expected.contract and receipt.contract_identity != expected.contract:
        return "live HGCC-1 contract changed since the receipt was produced"

    moment = now if now is not None else datetime.now(UTC)
    age = moment - receipt.produced_at
    if age < timedelta(0):
        return "receipt was produced in the future"
    if age > timedelta(seconds=max_age_seconds):
        return f"receipt is stale ({int(age.total_seconds())}s older than the {max_age_seconds}s bound)"
    return None


def receipt_path(root: Path) -> Path:
    return root / RECEIPT_DIR / RECEIPT_NAME


def load(path: Path) -> tuple[ValidationReceipt | None, str]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "no receipt has been recorded for this repository"
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"receipt is unreadable ({type(exc).__name__}: {exc})"
    return ValidationReceipt.from_document(document)


def store(receipt: ValidationReceipt, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt.to_document(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def record(
    root: Path,
    *,
    head_sha: str,
    produced_by: str,
    result: str = PASSED,
    repository: str | None = None,
    token: str | None = None,
) -> ValidationReceipt:
    """Record the outcome of a full-lane run over the current identity."""
    identity = current_identity(root, repository=repository, token=token)
    receipt = ValidationReceipt(
        lane=FULL_LANE,
        result=result,
        head_sha=head_sha,
        content_identity=identity.content,
        definition_identity=identity.definition,
        toolchain_identity=identity.toolchain,
        produced_at=datetime.now(UTC),
        produced_by=produced_by,
        contract_identity=identity.contract,
    )
    store(receipt, receipt_path(root))
    return receipt


def reuse_blocker(
    root: Path,
    *,
    head_sha: str | None = None,
    now: datetime | None = None,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    repository: str | None = None,
    token: str | None = None,
    require_live_contract: bool = False,
) -> str | None:
    """Why the recorded local receipt may not stand in for a full-lane run."""
    try:
        expected = current_identity(root, repository=repository, token=token, require_live=require_live_contract)
        bound_head = head_sha if head_sha is not None else resolve_head_sha(root)
    except ValidationEvidenceUnavailable as exc:
        return f"validation identity is unavailable ({exc})"
    receipt, problem = load(receipt_path(root))
    if receipt is None:
        return problem
    return verify(receipt, expected, head_sha=bound_head, now=now, max_age_seconds=max_age_seconds)


# Local preventive checkpoints are authenticated execution evidence, never a
# ValidationReceipt or an acceptable Hosted proof. Reuse does not add a lane
# to LANES or change the full-repository verifier.
PREVENTIVE_CHECKPOINT_SCHEMA = "hunter.preventive-checkpoint/1"
PREVENTIVE_CHECKPOINT_NAME = "preventive.json"
_PREVENTIVE_NAMESPACE = "hunter-preventive-receipt"
_PREVENTIVE_WIRE_LIMIT = 256_000
_PREVENTIVE_RAW_LIMIT = 4_000_000
_PREVENTIVE_XZ_MAGIC = b"\xfd7zXZ\x00"
_PREVENTIVE_XZ_MEMORY_LIMIT = 16 * 1024 * 1024


def _preventive_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def preventive_unit_digest(manifest: Mapping[str, Any]) -> str:
    return hashlib.sha256(_preventive_bytes(manifest)).hexdigest()


def _preventive_file_stamp(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _preventive_environment_inventory(
    env: Mapping[str, str], root: Path | None
) -> tuple[str, dict[Path, tuple[int, ...]], bool, str]:
    """Inventory the actual import roots once; never trust a package RECORD hash.

    Non-privileged file writes/replacements change inode or ctime even when
    size and mtime are restored. This is a local trusted-filesystem witness,
    not a defence against a compromised OS or owner signing identity.
    """
    import shutil
    import stat
    import sysconfig

    if env.get("PYTHONHOME"):
        raise ValidationEvidenceUnavailable("unqualified Python home")
    local = {root.resolve() / "src", root.resolve() / "scripts"} if root is not None else set()
    if env.get("PYTHONPATH") and any(Path(path).resolve() not in local for path in env["PYTHONPATH"].split(os.pathsep)):
        raise ValidationEvidenceUnavailable("unqualified Python import overlay")
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    libraries = {Path(sysconfig.get_path(name)).resolve() for name in ("purelib", "platlib")}
    dirs = {stdlib, *libraries}
    names: dict[str, Any] = {}
    files: dict[Path, tuple[int, ...]] = {}

    def record(path: Path, resolved: Path, stamp: tuple[int, ...]) -> None:
        if not stat.S_ISREG(stamp[2]):
            raise ValidationEvidenceUnavailable("nonregular environment input")
        names[str(path)] = (str(resolved), *stamp)
        files[resolved] = stamp

    def add(path: Path) -> None:
        resolved = path.resolve(strict=True)
        record(path, resolved, _preventive_file_stamp(resolved))

    def scan(directory: Path) -> None:
        # The roots are already canonical and directory symlinks are refused.
        # DirEntry provides one inexpensive identity read per regular file;
        # resolving every parent chain again would duplicate thousands of stats.
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if directory == stdlib and entry.name == "site-packages" and path.resolve() not in libraries:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    scan(path)
                elif entry.is_symlink():
                    if path.is_dir():
                        raise ValidationEvidenceUnavailable("unqualified environment directory symlink")
                    add(path)
                else:
                    info = entry.stat(follow_symlinks=False)
                    record(
                        path,
                        path,
                        (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
                    )

    # Real sys.path overlays, including missing zip candidates that could
    # later appear, must be either the attested checkout or Python runtime.
    for entry in sys.path:
        if not entry:
            continue
        path = Path(entry).resolve()
        if (
            path in local
            or (root is not None and path == root.resolve())
            or any(path.is_relative_to(directory) for directory in dirs)
        ):
            continue
        if path.parent == stdlib.parent and path.name.startswith("python") and path.suffix == ".zip":
            if path.is_file():
                add(path)
            else:
                names[str(path)] = "missing"
            continue
        raise ValidationEvidenceUnavailable("unknown Python search path")
    for directory in sorted(dirs):
        scan(directory)
    executable = Path(sys.executable).resolve()
    add(executable)
    libpython = Path(str(sysconfig.get_config_var("LIBDIR") or "")) / str(sysconfig.get_config_var("LDLIBRARY") or "")
    if libpython.is_file():
        add(libpython)
    git = shutil.which("git", path=env.get("PATH"))
    if git is None:
        raise ValidationEvidenceUnavailable("Git executable unavailable")
    add(Path(git))
    # Local fixture Git operations may inherit real global/system Git
    # configuration. Authenticate its effective values without recording them.
    git_rows = []
    git_safe = True
    for scope in ("--global", "--system"):
        values = subprocess.run(
            (git, "config", scope, "--null", "--show-origin", "--list"),
            env=dict(env),
            capture_output=True,
            check=False,
            timeout=5,
        )
        keys = subprocess.run(
            (git, "config", scope, "--name-only", "--list"), env=dict(env), capture_output=True, check=False, timeout=5
        )

        def absent_config(result: subprocess.CompletedProcess[bytes]) -> bool:
            return result.returncode == 128 and b"No such file or directory" in result.stderr

        if (values.returncode not in {0, 1} and not absent_config(values)) or (
            keys.returncode not in {0, 1} and not absent_config(keys)
        ):
            git_safe = False
        key_names = keys.stdout.decode(errors="replace").casefold().splitlines()
        if any(name.startswith(("include.", "includeif.", "core.hookspath", "init.templatedir")) for name in key_names):
            git_safe = False
        git_rows.append((scope, values.returncode, hashlib.sha256(values.stdout).hexdigest()))
    git_exec = subprocess.check_output((git, "--exec-path"), env=dict(env), timeout=5, text=True).strip()
    if git_exec:
        template = Path(git_exec).resolve().parents[1] / "share" / "git-core" / "templates"
        if template.is_dir():
            scan(template)
        else:
            names[str(template)] = "missing"
    context = {
        "env": sorted(env.items()),
        "python": sys.version,
        "platform": [platform.system(), platform.release(), platform.machine()],
        "git_configuration": git_rows,
        "git_safe": git_safe,
    }
    # Keep the original complete OS witness for fast revalidation and
    # mutation detection. The semantic inventory keeps each actual import
    # name, resolved target, mode and length; inode/device/mtime/ctime alone
    # do not change a fully reauthenticated execution context.
    stamp = preventive_unit_digest({**context, "file_inventory": sorted(names.items())})
    semantic_names = [
        (name, (value[0], value[3], value[4]) if isinstance(value, tuple) else value)
        for name, value in sorted(names.items())
    ]
    semantic = preventive_unit_digest({**context, "file_inventory": semantic_names})
    return stamp, files, git_safe, semantic


def preventive_environment_snapshot(
    env: Mapping[str, str], root: Path | None = None, previous: Mapping[str, Any] | None = None
) -> dict[str, str]:
    """Bind exact semantic context and bytes, with a separate OS witness.

    Only an independently authenticated package may supply previous. Metadata
    drift triggers complete byte reauthentication, not automatic equality.
    Across drift, retain an identity only if the previous execution sealed a
    stable terminal OS witness and the separately signed semantic context and
    full bytes match. An interrupted or legacy run can bridge only at the
    exact same OS witness. A new execution never inherits terminal stability.
    """
    stamp, files, git_safe, semantic = _preventive_environment_inventory(env, root)
    prior_bytes = previous.get("bytes") if previous else None
    prior_stat = previous.get("stat") if previous else None
    prior_semantic = previous.get("semantic") if previous else None
    prior_origin = previous.get("origin_stat", prior_stat) if previous else None

    def digest_valid(value: Any) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    prior_valid = bool(
        previous
        and digest_valid(prior_bytes)
        and digest_valid(prior_stat)
        and digest_valid(prior_origin)
        and (prior_semantic is None or digest_valid(prior_semantic))
        and (prior_semantic is not None or prior_origin == prior_stat)
        and previous.get("identity") == preventive_unit_digest({"stat": prior_origin, "bytes": prior_bytes})
    )
    exact_prior = bool(prior_valid and prior_stat == stamp and (prior_semantic is None or prior_semantic == semantic))
    if exact_prior:
        assert isinstance(prior_bytes, str)
        content = prior_bytes
    else:
        rows = []
        for path, before in sorted(files.items()):
            if _preventive_file_stamp(path) != before:
                raise ValidationEvidenceUnavailable("environment changed before fingerprint")
            with path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if _preventive_file_stamp(path) != before:
                raise ValidationEvidenceUnavailable("environment changed during fingerprint")
            rows.append((str(path), digest))
        content = preventive_unit_digest({"files": rows})

    # Keep the original identity anchor only across a proved equivalence.
    # An unsealed prior may have changed mid-execution; equal bytes after an
    # interruption/legacy metadata change are not an execution witness.
    stable_equivalence = bool(
        prior_valid
        and previous
        and previous.get("terminal_stable") == "yes"
        and prior_semantic == semantic
        and prior_bytes == content
    )
    origin = prior_origin if exact_prior or stable_equivalence else stamp
    assert isinstance(origin, str)
    return {
        "stat": stamp,
        "semantic": semantic,
        "bytes": content,
        "origin_stat": origin,
        "identity": preventive_unit_digest({"stat": origin, "bytes": content}),
        "git_safe": "yes" if git_safe else "no",
        "terminal_stable": "no",
    }


def preventive_environment_identity(env: Mapping[str, str], root: Path | None = None) -> str:
    """Compatibility entry: compute a fully fresh environment evidence identity."""
    return preventive_environment_snapshot(env, root)["identity"]


@dataclass(frozen=True)
class PreventiveSigner:
    """Use only the existing local Git SSH signing identity, not a new credential."""

    key: Path
    signers: Path
    principal: str

    def sign(self, data: bytes) -> bytes:
        return subprocess.check_output(
            ("/usr/bin/ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", _PREVENTIVE_NAMESPACE),
            input=data,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )

    def verify(self, data: bytes, signature: bytes) -> bool:
        with tempfile.TemporaryDirectory(prefix="hunter-preventive-signature-") as directory:
            sig = Path(directory) / "receipt.sig"
            sig.write_bytes(signature)
            completed = subprocess.run(
                (
                    "/usr/bin/ssh-keygen",
                    "-Y",
                    "verify",
                    "-f",
                    str(self.signers),
                    "-I",
                    self.principal,
                    "-n",
                    _PREVENTIVE_NAMESPACE,
                    "-s",
                    str(sig),
                ),
                input=data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        return completed.returncode == 0


def _run_preventive_git(root: Path, *args: str, global_config: Path | None = None) -> str:
    """The local signing/evidence query is independent of hook Git overlays."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(global_config or Path(os.devnull)),
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
    )
    if global_config is not None:
        env["HOME"] = str(global_config.parent)
    result = subprocess.run(
        ("git", "--no-replace-objects", *args),
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise ValidationEvidenceUnavailable("local preventive Git identity unavailable")
    return result.stdout.strip()


def preventive_content_identity(root: Path) -> str:
    if _run_preventive_git(root, "status", "--porcelain=v1", "--untracked-files=normal"):
        raise ValidationEvidenceUnavailable("working tree is not clean")
    return tree_identity(_run_preventive_git(root, "rev-parse", "HEAD^{tree}"))


def preventive_signer(root: Path, head: str) -> PreventiveSigner | None:
    # Hosted and unsigned/synthetic checkouts cannot mint local reusable proof.
    if os.environ.get("GITHUB_ACTIONS") or not is_object_sha(head):
        return None
    try:
        # Owner-controlled global config only. Candidate repository config,
        # ambient GIT_CONFIG_* and system config cannot choose a signer.
        # OS account identity, not caller-controlled HOME.
        import pwd

        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        global_config = (home / ".gitconfig").resolve(strict=True)
        if global_config.is_relative_to(root.resolve()) or not global_config.is_file():
            return None

        def value(key: str, *, path: bool = False) -> str:
            return _run_preventive_git(
                root,
                "config",
                "--global",
                "--no-includes",
                *(("--path",) if path else ()),
                "--get",
                key,
                global_config=global_config,
            )

        if value("gpg.format") != "ssh":
            return None
        key = Path(value("user.signingkey", path=True)).expanduser().resolve(strict=True)
        signers = Path(value("gpg.ssh.allowedSignersFile", path=True)).expanduser().resolve(strict=True)
        if (
            not key.is_file()
            or not signers.is_file()
            or any(path.is_relative_to(root.resolve()) for path in (key, signers))
        ):
            return None
        options = (
            "-c",
            "gpg.format=ssh",
            "-c",
            "gpg.ssh.program=/usr/bin/ssh-keygen",
            "-c",
            f"gpg.ssh.allowedSignersFile={signers}",
        )
        _run_preventive_git(root, *options, "verify-commit", head)
        principal = _run_preventive_git(root, *options, "show", "-s", "--format=%GS", head)
        if not principal or "\n" in principal:
            return None
        return PreventiveSigner(key, signers, principal)
    except (ImportError, KeyError, OSError, ValueError, ValidationEvidenceUnavailable, subprocess.SubprocessError):
        return None


def preventive_checkpoint_path(root: Path) -> Path:
    return receipt_path(root).parent / PREVENTIVE_CHECKPOINT_NAME


def _checkpoint_path_safe(path: Path) -> bool:
    return not any(p.is_symlink() for p in (path, path.parent, path.parent.parent))


def _preventive_map_large_arrays(document: dict[str, Any], section_mapper: Any) -> dict[str, Any]:
    """Map only the fixed receipt arrays, without a recursive reference codec."""
    result = dict(document)

    def fields(row: dict[str, Any], names: tuple[str, ...], transform: Any) -> dict[str, Any]:
        mapped = dict(row)
        for name in names:
            if name in row:
                mapped[name] = transform(row[name])
        return mapped

    def plan(row: dict[str, Any]) -> dict[str, Any]:
        transform = section_mapper(row)
        mapped = fields(row, ("input_table", "order"), transform)
        if "packages" in row:
            mapped["packages"] = {
                key: fields(value, ("argv", "tests", "functional_contracts", "input_indices"), transform)
                for key, value in sorted(row["packages"].items())
            }
        return mapped

    if "current" in document:
        result["current"] = dict(document["current"])
        if "plan" in document["current"]:
            result["current"]["plan"] = plan(document["current"]["plan"])
    if "plans" in document:
        result["plans"] = {key: plan(value) for key, value in sorted(document["plans"].items())}
    mapped_units = {}
    for key, row in sorted(document["units"].items()):
        transform = section_mapper(row)
        mapped = fields(row, ("cases",), transform)
        if "manifest" in row:
            mapped["manifest"] = fields(row["manifest"], ("argv", "collection"), transform)
        mapped_units[key] = mapped
    result["units"] = mapped_units
    return result


def _pack_preventive_document(document: dict[str, Any]) -> bytes:
    """Lossless interning across independently signed source-plan generations.

    The same original plan/unit hashes are recovered; only repeated exact
    arrays are stored once. No logical proof/knowledge or security cap is lost.
    """
    pool: list[list[Any]] = []
    by_bytes: dict[bytes, int] = {}
    by_identity: dict[int, int] = {}

    def section(row: dict[str, Any]) -> Any:
        if not isinstance(row, dict) or len(_preventive_bytes(row)) > _PREVENTIVE_RAW_LIMIT:
            raise ValueError("individual checkpoint section exceeds bound")

        def intern(value: Any) -> int:
            if not isinstance(value, list):
                raise ValueError("checkpoint array expected")
            if id(value) not in by_identity:
                data = _preventive_bytes(value)
                if data not in by_bytes:
                    by_bytes[data] = len(pool)
                    pool.append(value)
                by_identity[id(value)] = by_bytes[data]
            return by_identity[id(value)]

        return intern

    packed = _preventive_map_large_arrays(document, section)
    return _preventive_bytes({"schema": "hunter.preventive-checkpoint-packed/1", "document": packed, "pool": pool})


def _unpack_preventive_document(packed: dict[str, Any]) -> dict[str, Any]:
    """Restore signed single-level references with bounded per-section expansion.

    Authenticate the canonical packed bytes before calling this function.
    Array entries are ordinary JSON, never nested reference expressions, and
    shared arrays are not copied/exponentially expanded during restoration.
    """
    if (
        set(packed) != {"schema", "document", "pool"}
        or not isinstance(packed["document"], dict)
        or not isinstance(packed["pool"], list)
        or not all(isinstance(v, list) for v in packed["pool"])
    ):
        raise ValueError("invalid packed checkpoint")
    pool = packed["pool"]
    sizes = [len(_preventive_bytes(v)) for v in pool]
    used: set[int] = set()

    def section(row: dict[str, Any]) -> Any:
        if not isinstance(row, dict):
            raise ValueError("invalid packed checkpoint section")
        extent = len(_preventive_bytes(row))

        def restore(index: Any) -> list[Any]:
            nonlocal extent
            if type(index) is not int or not 0 <= index < len(pool):
                raise ValueError("packed checkpoint reference out of bounds")
            extent += sizes[index] - len(str(index))
            if extent > _PREVENTIVE_RAW_LIMIT:
                raise ValueError("individual checkpoint section expansion exceeds bound")
            used.add(index)
            return pool[index]

        return restore

    document = _preventive_map_large_arrays(packed["document"], section)
    if len(used) != len(pool):
        raise ValueError("unused packed checkpoint entries")
    return document


def _preventive_read_bounded(path: Path) -> bytes:
    """Read one regular object with the existing security limit, never a link."""
    import stat

    if not _checkpoint_path_safe(path):
        raise ValueError("unsafe checkpoint object")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        item = os.fstat(handle.fileno())
        if not stat.S_ISREG(item.st_mode) or item.st_size > _PREVENTIVE_WIRE_LIMIT:
            raise ValueError("invalid bounded checkpoint object")
        data = handle.read(_PREVENTIVE_WIRE_LIMIT + 1)
    if len(data) > _PREVENTIVE_WIRE_LIMIT:
        raise ValueError("checkpoint object exceeds wire bound")
    return data


def _preventive_object_path(path: Path, digest: str) -> Path:
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("invalid checkpoint object digest")
    directory = path.parent / "preventive.objects"
    target = directory / digest
    if not _checkpoint_path_safe(path.parent) or not _checkpoint_path_safe(target):
        raise ValueError("unsafe checkpoint object directory")
    return target


def _preventive_get_object(path: Path, digest: str) -> bytes:
    data = _preventive_read_bounded(_preventive_object_path(path, digest))
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("checkpoint object digest mismatch")
    return data


def _preventive_put_object(path: Path, data: bytes, stored: set[str]) -> str:
    """Write immutable exact bytes; existing objects must match before reuse."""
    if len(data) > _PREVENTIVE_WIRE_LIMIT:
        raise ValueError("checkpoint object exceeds wire bound")
    digest = hashlib.sha256(data).hexdigest()
    if digest in stored:
        return digest
    target = _preventive_object_path(path, digest)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _checkpoint_path_safe(target):
        raise ValueError("unsafe checkpoint object directory")
    try:
        if _preventive_read_bounded(target) != data:
            raise ValueError("checkpoint object changed")
    except FileNotFoundError:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # A concurrent creation cannot replace an immutable object.
                os.link(temporary, target)
            except FileExistsError:
                if _preventive_read_bounded(target) != data:
                    raise ValueError("checkpoint object changed") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    stored.add(digest)
    return digest


def _preventive_page_tree(path: Path, value: Any, stored: set[str]) -> str:
    """Content-addressed canonical pages; growth adds pages, not a larger cap."""
    limit = min(_PREVENTIVE_WIRE_LIMIT, _PREVENTIVE_RAW_LIMIT)
    data = _preventive_bytes(["v", value])
    if len(data) <= limit:
        return _preventive_put_object(path, data, stored)
    if isinstance(value, dict) and value:
        keys = sorted(value)
        if len(keys) == 1:
            key = keys[0]
            node = ["e", key, _preventive_page_tree(path, value[key], stored)]
        else:
            midpoint = len(keys) // 2
            node = [
                "d",
                _preventive_page_tree(path, {key: value[key] for key in keys[:midpoint]}, stored),
                _preventive_page_tree(path, {key: value[key] for key in keys[midpoint:]}, stored),
            ]
    elif isinstance(value, (list, tuple)) and value:
        if len(value) == 1:
            node = ["i", _preventive_page_tree(path, value[0], stored)]
        else:
            midpoint = len(value) // 2
            node = [
                "l",
                _preventive_page_tree(path, value[:midpoint], stored),
                _preventive_page_tree(path, value[midpoint:], stored),
            ]
    else:
        raise ValueError("individual checkpoint value exceeds security bound")
    page = _preventive_bytes(node)
    if len(page) > limit:
        raise ValueError("checkpoint page index exceeds security bound")
    return _preventive_put_object(path, page, stored)


def _preventive_restore_tree(
    path: Path,
    digest: str,
    active: set[str],
    index: dict[str, list[Any]] | None = None,
    verified: set[str] | None = None,
    prefix: str | None = None,
) -> Any:
    """Authenticate each bounded page by its signed-root hash chain."""
    if digest in active:
        raise ValueError("cyclic checkpoint object")
    active.add(digest)
    try:
        raw = _preventive_get_object(path, digest)
        if len(raw) > _PREVENTIVE_RAW_LIMIT:
            raise ValueError("checkpoint page exceeds raw bound")
        row = json.loads(raw)
        if not isinstance(row, list) or not row or _preventive_bytes(row) != raw:
            raise ValueError("noncanonical checkpoint page")
        if verified is not None:
            verified.add(digest)

        def restore(child: str, expected: str | None = None) -> Any:
            return _preventive_restore_tree(path, child, active, index, verified, expected)

        if row[0] in ("m", "b"):
            if (
                len(row) != 3
                or not isinstance(row[1], str)
                or re.fullmatch(r"[0-9a-f]{0,64}", row[1]) is None
                or row[1] != (prefix or "")
                or not isinstance(row[2], list)
                or not all(isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str) for pair in row[2])
                or [pair[0] for pair in row[2]] != sorted({pair[0] for pair in row[2]})
            ):
                raise ValueError("invalid bounded checkpoint map")
            result: dict[str, Any] = {}
            if row[0] == "m":
                for key, child in row[2]:
                    if not hashlib.sha256(key.encode()).hexdigest().startswith(row[1]):
                        raise ValueError("checkpoint map key outside prefix")
                    result[key] = restore(child)
            else:
                if len(row[1]) >= 64 or not row[2]:
                    raise ValueError("invalid checkpoint map branch")
                for digit, child in row[2]:
                    if re.fullmatch(r"[0-9a-f]", digit) is None:
                        raise ValueError("invalid checkpoint map branch digit")
                    part = restore(child, row[1] + digit)
                    if not isinstance(part, dict) or result.keys() & part.keys():
                        raise ValueError("overlapping checkpoint map branch")
                    result.update(part)
            if index is not None:
                index[digest] = row
            return result
        if prefix is not None:
            raise ValueError("checkpoint map branch is not an index")
        if row[0] == "v" and len(row) == 2:
            return row[1]
        if row[0] == "e" and len(row) == 3 and isinstance(row[1], str):
            return {row[1]: restore(row[2])}
        if row[0] == "i" and len(row) == 2:
            return [restore(row[1])]
        if row[0] in ("d", "l") and len(row) == 3:
            left = restore(row[1])
            right = restore(row[2])
            if row[0] == "d" and isinstance(left, dict) and isinstance(right, dict) and not left.keys() & right.keys():
                return {**left, **right}
            if row[0] == "l" and isinstance(left, list) and isinstance(right, list):
                return left + right
        raise ValueError("invalid checkpoint page")
    finally:
        active.remove(digest)


def _preventive_decode_envelope(raw: bytes, signer: PreventiveSigner) -> dict[str, Any]:
    """Authenticate the existing signed envelope before interpreting its schema."""
    envelope = json.loads(raw)
    if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
        raise ValueError("invalid checkpoint envelope")
    encoded = base64.b64decode(envelope["payload"], validate=True)
    if encoded.startswith(_PREVENTIVE_XZ_MAGIC):
        xz = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=_PREVENTIVE_XZ_MEMORY_LIMIT)
        data = xz.decompress(encoded, max_length=_PREVENTIVE_RAW_LIMIT + 1)
        if len(data) > _PREVENTIVE_RAW_LIMIT or not xz.eof or xz.unused_data:
            raise ValueError("invalid bounded XZ checkpoint")
    else:
        decoder = zlib.decompressobj()
        data = decoder.decompress(encoded, _PREVENTIVE_RAW_LIMIT + 1)
        if len(data) > _PREVENTIVE_RAW_LIMIT or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("invalid bounded checkpoint compression")
    if not signer.verify(data, base64.b64decode(envelope["signature"], validate=True)):
        raise ValueError("checkpoint signature invalid")
    document = json.loads(data)
    if not isinstance(document, dict) or _preventive_bytes(document) != data:
        raise ValueError("noncanonical checkpoint")
    return document


def _preventive_restore_envelope(
    path: Path, raw: bytes, signer: PreventiveSigner, state: dict[str, Any] | None = None
) -> tuple[dict[str, Any], str | None]:
    document = _preventive_decode_envelope(raw, signer)
    previous = None
    if document.get("schema") in {"hunter.preventive-checkpoint-index/1", "hunter.preventive-checkpoint-index/2"}:
        if set(document) != {"schema", "root", "previous"}:
            raise ValueError("invalid checkpoint root")
        previous = document["previous"]
        if previous is not None:
            # One bounded independent archive link; deeper history is loaded
            # only on explicit recovery, not on the hot Resume path.
            _preventive_get_object(path, previous)
        if state is not None and document["schema"] == "hunter.preventive-checkpoint-index/2":
            state["root"] = document["root"]
            document = _preventive_restore_tree(path, document["root"], set(), state["index"], state["verified"])
        else:
            document = _preventive_restore_tree(path, document["root"], set())
    elif document.get("schema") == "hunter.preventive-checkpoint-packed/1":
        document = _unpack_preventive_document(document)
    if (
        not isinstance(document, dict)
        or document.get("schema") != PREVENTIVE_CHECKPOINT_SCHEMA
        or document.get("trusted_proof") is not False
        or not isinstance(document.get("units"), dict)
    ):
        raise ValueError("invalid checkpoint logical document")
    return document, previous


def load_preventive_checkpoint(root: Path, signer: PreventiveSigner) -> dict[str, Any] | None:
    """Verify one signed root and its bounded immutable pages, including legacy."""
    path = preventive_checkpoint_path(root)
    try:
        return _preventive_restore_envelope(path, _preventive_read_bounded(path), signer)[0]
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
        zlib.error,
        lzma.LZMAError,
        subprocess.SubprocessError,
    ):
        return None


def recover_preventive_checkpoint(
    root: Path, signer: PreventiveSigner, generation: str
) -> tuple[dict[str, Any], str | None] | None:
    """Independently recover exact signed generation and its predecessor by digest."""
    path = preventive_checkpoint_path(root)
    try:
        try:
            raw = _preventive_get_object(path, generation)
        except FileNotFoundError:
            raw = _preventive_read_bounded(path)
            if hashlib.sha256(raw).hexdigest() != generation:
                return None
        return _preventive_restore_envelope(path, raw, signer)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
        zlib.error,
        lzma.LZMAError,
        subprocess.SubprocessError,
    ):
        return None


def authenticated_preventive_observation(
    root: Path, signer: PreventiveSigner, digest: str, envelope: Any
) -> dict[str, Any] | None:
    """Verify an independent environment observation, never admission/Hosted proof."""
    try:
        if not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}:
            return None
        if hashlib.sha256(_preventive_bytes(envelope)).hexdigest() != digest:
            return None
        data = base64.b64decode(envelope["payload"], validate=True)
        if len(data) > _PREVENTIVE_RAW_LIMIT or not signer.verify(
            data, base64.b64decode(envelope["signature"], validate=True)
        ):
            return None
        row = json.loads(data)
        if (
            not isinstance(row, dict)
            or _preventive_bytes(row) != data
            or row.get("schema") != "hunter.independent-local-probe-observation/1"
            or row.get("trusted_proof") is not False
            or row.get("admission_authority") is not False
            or row.get("result") != "passed"
            or not is_object_sha(row.get("head"))
            or not is_object_sha(row.get("tree"))
            or not isinstance(row.get("test_path"), str)
            or not re.fullmatch(r"tests/[A-Za-z0-9_./-]+\.py", row["test_path"])
            or ".." in Path(row["test_path"]).parts
            or not is_object_sha(row.get("test_blob"))
            or not isinstance(row.get("cases"), list)
            or not row["cases"]
            or not all(isinstance(case, str) and case.startswith("test_") for case in row["cases"])
            or len(set(row["cases"])) != len(row["cases"])
            or not isinstance(row.get("runtime_image"), str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", row["runtime_image"])
            or not isinstance(row.get("runtime_binary_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", row["runtime_binary_sha256"])
            or not isinstance(row.get("log_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", row["log_sha256"])
            or not isinstance(row.get("runtime_version"), str)
        ):
            return None
        source = row["head"]
        _run_preventive_git(
            root,
            "-c",
            "gpg.format=ssh",
            "-c",
            "gpg.ssh.program=/usr/bin/ssh-keygen",
            "-c",
            f"gpg.ssh.allowedSignersFile={signer.signers}",
            "verify-commit",
            source,
        )
        if (
            _run_preventive_git(root, "merge-base", source, "HEAD") != source
            or _run_preventive_git(root, "rev-parse", f"{source}^{{tree}}") != row["tree"]
            or _run_preventive_git(root, "rev-parse", f"{source}:{row['test_path']}") != row["test_blob"]
        ):
            return None
        return row
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ValidationEvidenceUnavailable,
        subprocess.SubprocessError,
    ):
        return None


class PreventiveCheckpointWriter:
    """One existing receipt writer session, reusing authenticated immutable index pages.

    Signed roots and the legacy readers remain the only evidence authority.
    Partial writes advance only changed record leaves and bounded map paths;
    terminal sealing independently verifies the entire new root once.
    """

    def __init__(
        self,
        path: Path,
        signer: PreventiveSigner,
        raw: bytes | None,
        state: dict[str, Any],
        prior: dict[str, Any] | None,
    ):
        self.path, self.signer, self.raw = path, signer, raw
        self.index: dict[str, list[Any]] = state["index"]
        self.verified: set[str] = state["verified"]
        self.root: str | None = state.get("root")
        self.first = True
        self.fields = self._entries(self.root)
        self.current_fields = self._entries(self.fields.get("current"))
        self.plan_refs = self._entries(self.fields.get("plans"))
        if prior is not None and isinstance(current := prior.get("current"), dict):
            if isinstance(digest := current.get("plan_sha256"), str) and "plan" in self.current_fields:
                self.plan_refs[digest] = self.current_fields["plan"]
        self.static: dict[tuple[str, str], tuple[Any, str]] = {}
        self.last_digest = hashlib.sha256(raw).hexdigest() if raw is not None else ""

    def reset_inputs(self) -> None:
        """A different workspace/base must never borrow logical record maps."""
        self.fields = {}
        self.current_fields = {}
        self.plan_refs = {}
        self.static = {}
        self.first = True

    def retain_plans(self, validated: set[str]) -> None:
        # The existing LocalPreventiveRun already rederived every source-plan
        # digest once. Reuse its exact adjudication rather than hashing again.
        self.plan_refs = {key: value for key, value in self.plan_refs.items() if key in validated}

    def _node(self, row: list[Any]) -> str:
        data = _preventive_bytes(row)
        if len(data) > min(_PREVENTIVE_RAW_LIMIT, _PREVENTIVE_WIRE_LIMIT):
            raise ValueError("checkpoint map page exceeds security bound")
        digest = _preventive_put_object(self.path, data, self.verified)
        self.index[digest] = row
        return digest

    def _entries(self, digest: str | None) -> dict[str, str]:
        if digest is None or digest not in self.index:
            return {}
        row = self.index[digest]
        if row[0] == "m":
            return dict(row[2])
        result: dict[str, str] = {}
        for _, child in row[2]:
            result.update(self._entries(child))
        return result

    def _map(self, entries: dict[str, str], prefix: str = "") -> str:
        row = ["m", prefix, sorted(entries.items())]
        # Small reference buckets are split, never given a growing capacity.
        # The threshold is an internal layout choice, not an aggregate limit.
        if len(_preventive_bytes(row)) <= min(32_768, _PREVENTIVE_RAW_LIMIT, _PREVENTIVE_WIRE_LIMIT):
            return self._node(row)
        if len(prefix) >= 64:
            raise ValueError("checkpoint map digest collision")
        branches: dict[str, dict[str, str]] = {}
        for key, digest in entries.items():
            digit = hashlib.sha256(key.encode()).hexdigest()[len(prefix)]
            branches.setdefault(digit, {})[key] = digest
        return self._node(
            ["b", prefix, [(digit, self._map(branches[digit], prefix + digit)) for digit in sorted(branches)]]
        )

    def _update(self, root: str, key: str, value: str | None, prefix: str = "") -> str:
        row = self.index[root]
        if row[1] != prefix:
            raise ValueError("invalid retained map prefix")
        entries = dict(row[2])
        if row[0] == "m":
            if value is None:
                entries.pop(key, None)
            else:
                entries[key] = value
            return self._map(entries, prefix)
        digit = hashlib.sha256(key.encode()).hexdigest()[len(prefix)]
        if digit in entries:
            entries[digit] = self._update(entries[digit], key, value, prefix + digit)
        elif value is not None:
            entries[digit] = self._map({key: value}, prefix + digit)
        return self._node(["b", prefix, sorted(entries.items())])

    def _value(self, value: Any) -> str:
        return _preventive_page_tree(self.path, value, self.verified)

    def _record_map(self, old: str | None, values: Mapping[str, Any], dirty: set[str] | None) -> str:
        if old is None or dirty is None:
            return self._map({key: self._value(value) for key, value in values.items()})
        result = old
        for key in sorted(dirty):
            result = self._update(result, key, self._value(values[key]) if key in values else None)
        return result

    def store(
        self,
        document: dict[str, Any],
        dirty_units: set[str] | None,
        dirty_current: set[str] | None,
        terminal: bool,
    ) -> bool:
        temporary: str | None = None
        try:
            if (
                not _checkpoint_path_safe(self.path)
                or document.get("schema") != PREVENTIVE_CHECKPOINT_SCHEMA
                or document.get("trusted_proof") is not False
                or not isinstance(document.get("units"), dict)
            ):
                return False
            native = dirty_units is not None and dirty_current is not None
            previous = _preventive_put_object(self.path, self.raw, self.verified) if self.raw is not None else None
            fields: dict[str, str] = {}
            current_fields: dict[str, str] = {}
            plan_refs = dict(self.plan_refs) if native else {}
            static = dict(self.static) if native else {}
            for key, value in document.items():
                if key == "units":
                    fields[key] = self._record_map(self.fields.get(key) if native else None, value, dirty_units)
                elif key == "plans" and isinstance(value, dict):
                    old_plans = self._entries(self.fields.get(key)) if native else {}
                    desired = {plan_id: plan_refs.get(plan_id) or self._value(plan) for plan_id, plan in value.items()}
                    plan_refs.update(desired)
                    old_root = self.fields.get(key) if native else None
                    if old_root is None:
                        fields[key] = self._map(desired)
                    else:
                        changed = {
                            plan_id
                            for plan_id in old_plans.keys() | desired.keys()
                            if old_plans.get(plan_id) != desired.get(plan_id)
                        }
                        for plan_id in sorted(changed):
                            old_root = self._update(old_root, plan_id, desired.get(plan_id))
                        fields[key] = old_root
                elif key == "current" and isinstance(value, dict):
                    for name, member in value.items():
                        if name == "units" and isinstance(member, dict):
                            old = None if self.first or not native else self.current_fields.get(name)
                            current_fields[name] = self._record_map(old, member, dirty_current)
                        elif name == "plan" and native and isinstance(plan_id := value.get("plan_sha256"), str):
                            current_fields[name] = plan_refs.get(plan_id) or self._value(member)
                            plan_refs[plan_id] = current_fields[name]
                        else:
                            static_key = ("current", name)
                            cached = static.get(static_key)
                            if cached is not None and cached[0] is member:
                                current_fields[name] = cached[1]
                            else:
                                current_fields[name] = self._value(member)
                                static[static_key] = (member, current_fields[name])
                    fields[key] = self._map(current_fields)
                else:
                    # Immutable run identity and environment snapshot are
                    # stable objects in LocalPreventiveRun; only encode once.
                    static_key = ("top", key)
                    cached = static.get(static_key)
                    if cached is not None and cached[0] is value:
                        fields[key] = cached[1]
                    else:
                        fields[key] = self._value(value)
                        static[static_key] = (value, fields[key])
            tree = self._map(fields)
            data = _preventive_bytes(
                {"schema": "hunter.preventive-checkpoint-index/2", "root": tree, "previous": previous}
            )
            if len(data) > _PREVENTIVE_RAW_LIMIT:
                return False
            envelope = _preventive_bytes(
                {
                    "payload": base64.b64encode(zlib.compress(data)).decode(),
                    "signature": base64.b64encode(self.signer.sign(data)).decode(),
                }
            )
            if len(envelope) > _PREVENTIVE_WIRE_LIMIT:
                return False
            digest = _preventive_put_object(self.path, envelope, self.verified)
            directory = _preventive_object_path(self.path, tree).parent
            descriptor = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            # A terminal receipt is authenticated as a whole independently of
            # the writer's retained index; no partial cached claim grants proof.
            if terminal and _preventive_bytes(
                _preventive_restore_envelope(self.path, envelope, self.signer)[0]
            ) != _preventive_bytes(document):
                return False
            if (
                not _checkpoint_path_safe(self.path)
                or (self.path.exists() and (self.raw is None or _preventive_read_bounded(self.path) != self.raw))
                or (not self.path.exists() and self.raw is not None)
            ):
                return False
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
                temporary = handle.name
                handle.write(envelope)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
            descriptor = os.open(self.path.parent, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            self.raw, self.root, self.last_digest = envelope, tree, digest
            self.fields, self.current_fields, self.plan_refs, self.static = fields, current_fields, plan_refs, static
            self.first = False
            return True
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            RecursionError,
            zlib.error,
            lzma.LZMAError,
            subprocess.SubprocessError,
        ):
            return False
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)


def open_preventive_checkpoint(
    root: Path, signer: PreventiveSigner
) -> tuple[dict[str, Any] | None, PreventiveCheckpointWriter]:
    """Authenticate once and carry the verified immutable index into the writer."""
    path = preventive_checkpoint_path(root)
    state: dict[str, Any] = {"index": {}, "verified": set()}
    raw = None
    try:
        try:
            raw = _preventive_read_bounded(path)
        except FileNotFoundError:
            return None, PreventiveCheckpointWriter(path, signer, None, state, None)
        prior = _preventive_restore_envelope(path, raw, signer, state)[0]
        return prior, PreventiveCheckpointWriter(path, signer, raw, state, prior)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
        zlib.error,
        lzma.LZMAError,
        subprocess.SubprocessError,
    ) as exc:
        raise ValidationEvidenceUnavailable("existing signed checkpoint failed authentication") from exc


def store_preventive_checkpoint(
    root: Path,
    document: dict[str, Any],
    signer: PreventiveSigner,
    writer: PreventiveCheckpointWriter | None = None,
    dirty_units: set[str] | None = None,
    dirty_current: set[str] | None = None,
    terminal: bool = True,
) -> bool:
    """Existing checkpoint authority; native callers retain one verified writer."""
    try:
        if writer is None:
            _, writer = open_preventive_checkpoint(root, signer)
        if writer.path != preventive_checkpoint_path(root) or writer.signer != signer:
            return False
        return writer.store(document, dirty_units, dirty_current, terminal)
    except (
        OSError,
        ValidationEvidenceUnavailable,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
        zlib.error,
        lzma.LZMAError,
        subprocess.SubprocessError,
    ):
        return False
