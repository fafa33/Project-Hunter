"""Executor, validator and publisher roles of the GitHub-native Issue Agent lifecycle (ADR 0037 D1, D3, D6).

Each role runs on its own fresh GitHub-hosted VM and trusts only:

- the signed, anchored ledger (re-verified here);
- sealed transport whose binding is derived from that ledger;
- the code at the bound ``control_sha``.

Hard boundaries:

* **Executor**: holds the model key and the handoff decryption key only. It launches the model only
  through an ``Isolation`` (production: a distinct non-root uid via ``sudo -n -u … env -i``). It kills
  every isolated process before collecting, collects through a trusted git directory, refuses a result
  carrying the model key, and seals the result. It never writes the ledger.
* **Validator**: credential-free toward candidate code. It decrypts and validates the result against
  the ledger binding in the trusted step, then proves the trusted pre-push safety over the exact
  unsigned commit as the isolation uid. It emits a digest-only receipt and never writes the ledger.
* **Publisher**: holds publication credentials only and runs no candidate content (DFF-028). It
  reproduces the validated unsigned commit byte for byte, signs the identical fields and pushes
  create-only.

No role reruns the model, resolves an indefinite observation as negative, or trusts another role's word
in place of a ledger or GitHub fact.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from hunter.automation import issue_agent_replacement_executor as core
from hunter.automation import issue_agent_state as state
from hunter.automation.issue_agent_transport import (
    TransportBinding,
    TransportIntegrityError,
    open_sealed,
    recipient_key_id,
    seal,
)
from hunter.automation.n8n_handoff import PromptAutomationEnvelopeHandoff
from hunter.automation.workspace_authority import WorkspaceAuthorityMismatch, WorkspaceRegistry
from hunter.automation.workspace_authority_client import WorkspaceAuthorityClient
from hunter.evidence_intelligence.smart_prompt_routing import (
    WORKSPACE_EDIT_OUTPUT_CONTRACT,
    PromptAutomationVerifier,
    PromptTaskAuthorityError,
    VerifiedRuntimeCapacity,
    adaptive_digest,
    decode_adaptive_rules,
    runtime_engineering_profile,
    runtime_invocation_digest,
    validate_adaptive_manifest,
)
from hunter.task_scope import TaskScopeContract

RECEIPT_SCHEMA_VERSION: Final = "hunter-issue-agent-validation-receipt-v2"
MODEL_TIMEOUT_SECONDS: Final = 12 * 60
_SHA40 = re.compile(r"[0-9a-f]{40}")
_SHA64 = re.compile(r"[0-9a-f]{64}")


class RoleRefused(RuntimeError):
    """A role refused to act. ``code`` is the closed failure or advisory code it reports."""

    def __init__(self, code: str, message: str, *, receipt_detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        #: Closed fields the validator's refusal receipt carries (ADR 0039 L10); never free-form text.
        self.receipt_detail = dict(receipt_detail or {})


@dataclass(frozen=True, slots=True)
class RoleContext:
    """The trusted run the role executes in (bound to the ledger's provenance)."""

    run_id: int
    run_attempt: int


@dataclass(frozen=True, slots=True)
class LedgerAccess:
    store: state.GitLedgerStore
    trust: state.TrustRoots
    provenance: state.ProvenanceCheck


def _authorization(access: LedgerAccess, issue: int, authorization_id: str) -> state.AuthorizationView:
    _, entries = access.store.read(issue)
    view = state.verify_chain(
        [entry.record for entry in entries],
        repository_id=access.trust.repository_id,
        issue_number=issue,
        trust=access.trust,
        provenance=access.provenance,
        indexes=[entry.index for entry in entries],
    )
    if authorization_id not in view.authorizations or view.active != authorization_id:
        raise RoleRefused("STATE_CORRUPT", "the authorization is not the Issue's active authorization")
    return view.authorizations[authorization_id]


def _scope(task_scope: Mapping[str, Any]) -> TaskScopeContract:
    return TaskScopeContract.from_dict(dict(task_scope))


def result_binding(view: state.AuthorizationView, recipient: X25519PrivateKey) -> TransportBinding:
    """The result transport binding, derived only from the signed ledger."""

    bound = view.evidence[state.AUTHORIZED]
    result = view.evidence[state.RESULT_BOUND]
    return TransportBinding(
        payload_kind="result",
        repository_id=view.records[0]["repository_id"],
        issue_number=view.records[0]["issue_number"],
        authorization_id=view.authorization_id,
        base_sha=bound["base_sha"],
        task_scope_sha256=bound["task_scope_sha256"],
        execution_id=view.execution_id,
        handoff_sha256=bound["lineage"]["handoff_sha256"],
        plaintext_sha256=result["result_plaintext_sha256"],
        recipient_key_id=recipient_key_id(recipient.public_key()),
    )


# --- isolation port ------------------------------------------------------------------------------------


class Isolation(Protocol):
    """Runs untrusted code as a separate principal that cannot read any trusted process or credential."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        public_env: Mapping[str, str],
        secret_env: Mapping[str, str],
        stdin: bytes,
        timeout: float,
    ) -> int: ...

    def prepare(self, *paths: Path) -> None: ...

    def stop(self) -> None: ...


#: Closed vocabulary of non-content stderr classifications for an isolated model launch (Issue #574).
#:
#: Markers are lowercase substrings of the provider clients' own error vocabulary, not anything Hunter writes.
#: Ordered most specific first so that a recognized provider failure is never reported as ``UNCLASSIFIED`` merely
#: because a broader marker appears earlier. Only the category name leaves the isolation boundary: no excerpt,
#: prompt, credential or arbitrary stderr text is ever logged or returned.
_STDERR_CATEGORIES: Final = (
    (b"providermodelnotfounderror", "MODEL_NOT_FOUND"),
    (b"modelnotfounderror", "MODEL_NOT_FOUND"),
    (b"model_not_found", "MODEL_NOT_FOUND"),
    (b"model not found", "MODEL_NOT_FOUND"),
    (b"invalid model", "MODEL_NOT_FOUND"),
    (b"ratelimiterror", "RATE_LIMIT"),
    (b"rate_limit", "RATE_LIMIT"),
    (b"rate limit", "RATE_LIMIT"),
    (b"too many requests", "RATE_LIMIT"),
    (b"insufficient_quota", "QUOTA_EXCEEDED"),
    (b"insufficient quota", "QUOTA_EXCEEDED"),
    (b"quota exceeded", "QUOTA_EXCEEDED"),
    (b"credit balance", "QUOTA_EXCEEDED"),
    (b"out of credits", "QUOTA_EXCEEDED"),
    (b"authenticationerror", "AUTHENTICATION"),
    (b"invalid_api_key", "AUTHENTICATION"),
    (b"invalid api key", "AUTHENTICATION"),
    (b"unauthorized", "AUTHENTICATION"),
    (b"permission denied", "PERMISSION"),
    (b"eacces", "PERMISSION"),
    (b"econnrefused", "NETWORK"),
    (b"enotfound", "NETWORK"),
    (b"etimedout", "NETWORK"),
    (b"connection refused", "NETWORK"),
    (b"connection reset", "NETWORK"),
    (b"network unreachable", "NETWORK"),
    # The run's sole egress route refused the tunnel (Kilo CLI: "Proxy refused to open a tunnel: 403 Forbidden").
    (b"proxy refused to open a tunnel", "NETWORK"),
    (b"provider unavailable", "PROVIDER_UNAVAILABLE"),
    (b"service unavailable", "PROVIDER_UNAVAILABLE"),
    (b"bad gateway", "PROVIDER_UNAVAILABLE"),
    (b"gateway timeout", "PROVIDER_UNAVAILABLE"),
    (b"overloaded", "PROVIDER_OVERLOADED"),
    (b"apicallerror", "PROVIDER_CALL_FAILED"),
    (b"providererror", "PROVIDER_ERROR"),
    (b"not found", "NOT_FOUND"),
)


def stderr_category(sample: bytes) -> str:
    """Classify private stderr into the closed vocabulary, never echoing any of its content.

    ``UNCLASSIFIED`` is an honest answer: an unrecognized provider failure is reported as unknown rather than
    guessed from an arbitrary string, and no byte of the sample leaves this function.
    """

    lowered = sample.lower()
    return next((code for marker, code in _STDERR_CATEGORIES if marker in lowered), "UNCLASSIFIED")


@dataclass(frozen=True, slots=True)
class SudoIsolation:
    """Production isolation: a distinct, non-root uid via ``sudo -n -u <uid> -- /usr/bin/env -i`` (S0 A-6)."""

    user: str

    def __post_init__(self) -> None:
        core.require_isolation_user(self.user)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        public_env: Mapping[str, str],
        secret_env: Mapping[str, str],
        stdin: bytes,
        timeout: float,
    ) -> int:
        if secret_env:
            command, launcher = core.isolated_secret_launch(self.user, public_env, secret_env, argv)
        else:
            command, launcher = core.isolated_command(self.user, public_env, argv), dict(core.SUDO_ENVIRONMENT)
        # Capture only in private, short-lived files. Never print untrusted model
        # output: it may echo signed instructions, secrets, or repository data.
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            finished = threading.Event()

            def observe_output() -> None:
                previous = (0, 0)
                while not finished.wait(5.0):
                    sizes = (os.fstat(stdout.fileno()).st_size, os.fstat(stderr.fileno()).st_size)
                    if sizes != previous:
                        if previous == (0, 0):
                            print("isolated model progress: first_output_observed=True", flush=True)
                        print("isolated model progress: output_advanced=True", flush=True)
                        previous = sizes

            observer = threading.Thread(target=observe_output, daemon=True)
            print("isolated model launch: started", flush=True)
            observer.start()
            try:
                completed = subprocess.run(  # noqa: S603 - fixed launcher, closed argv
                    command,
                    cwd=cwd,
                    env=launcher,
                    input=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    check=False,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                stdout.seek(0, os.SEEK_END)
                stderr.seek(0, os.SEEK_END)
                print(
                    "isolated model diagnostic: exit=TIMEOUT "
                    f"stdout_present={stdout.tell() > 0} stderr_present={stderr.tell() > 0}",
                    flush=True,
                )
                raise
            finally:
                finished.set()
                observer.join()
            # Never disclose model text. A zero exit without edits must still be
            # distinguishable from a model that emitted no response at all.
            stdout.seek(0, os.SEEK_END)
            stdout_present = stdout.tell() > 0
            stderr.seek(0)
            sample = stderr.read(65536)
            reason = stderr_category(sample)
            print(
                f"isolated model diagnostic: exit={'ZERO' if completed.returncode == 0 else 'NONZERO'} "
                f"stderr_category={reason} stderr_present={bool(sample)} "
                f"stdout_present={stdout_present}"
            )
        return completed.returncode

    def prepare(self, *paths: Path) -> None:
        core.run_privileged("chown", "-R", self.user, *(str(path) for path in paths))

    def stop(self) -> None:
        core.stop_isolated_processes(self.user)


# --- trusted git over a workspace the model controls -----------------------------------------------------

#: Closed set of option tokens the trusted git builder accepts before a ``--`` separator (Issue #574).
#:
#: A git argument that starts with ``-`` but is not listed here would be read by git itself as an option. That is a
#: command primitive, not a formatting detail: ``--upload-pack=<program>`` makes ``git fetch`` execute that program.
#: Callers therefore separate positional values with ``--`` and the builder refuses anything else it does not know.
_GIT_OPTIONS: Final = frozenset(
    {
        "--quiet",
        "--no-tags",
        "--all",
        "--cached",
        "--no-renames",
        "--name-status",
        "--no-commit-id",
        "-r",
        "-z",
        "--detach",
        "--stage",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--verify",
        "--end-of-options",
        "--is-ancestor",
        "-m",
        "--no-gpg-sign",
        "--porcelain",
        "--untracked-files=normal",
    }
)
#: An https URL or an absolute local path, and nothing a git transport could read as an option or a helper program.
_REMOTE: Final = re.compile(r"(?:https://[A-Za-z0-9._-]+(?::\d{1,5})?/[A-Za-z0-9._~%+@/-]*|/[A-Za-z0-9._~%+@/-]+)")
_GIT_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")


def _git_scalar(value: str, what: str) -> str:
    """One argv scalar: non-empty and free of every character a line-oriented parser could split on."""

    if not value or _GIT_CONTROL.search(value):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"{what} is not a single safe value")
    return value


def trusted_git_path(value: Path, what: str) -> Path:
    """A canonical absolute directory path with no symlinked component: where trusted git may read or write.

    ``resolve`` is compared with the text itself, so ``..``, ``.``, a linked ancestor or a linked leaf is refused
    rather than silently followed. A non-existent leaf is allowed because ``git init`` creates the metadata
    directory; every ancestor must still be canonical.
    """

    path = Path(_git_scalar(str(value), what))
    if any(part.startswith("-") for part in path.parts):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"{what} has a component that would be read as an option")
    if not path.is_absolute():
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"{what} is not absolute")
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"{what} cannot be resolved") from None
    if resolved != path:
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"{what} traverses a symlink or a non-canonical component")
    if path.exists() and not path.is_dir():
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"{what} is not a directory")
    return path


def trusted_remote(remote: str) -> str:
    """An https URL or absolute local repository path, never a value git could execute or reinterpret."""

    _git_scalar(remote, "git remote")
    if remote.startswith("-") or _REMOTE.fullmatch(remote) is None:
        raise RoleRefused("CONFIGURATION_INVALID", "git remote is not an https URL or an absolute local path")
    return remote


def trusted_branch(branch: str) -> str:
    """A plain branch name usable inside a refspec without changing its meaning."""

    _git_scalar(branch, "branch")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,200}", branch) is None or ".." in branch or "//" in branch:
        raise RoleRefused("CONFIGURATION_INVALID", "branch is not a plain ref name")
    return branch


def trusted_result_path(path: str) -> str:
    """A relative workspace path from the collector's own diff, never an absolute or traversing one."""

    _git_scalar(path, "result path")
    if path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
        raise RoleRefused("EXECUTOR_RESULT_REJECTED", "result path escapes the workspace")
    return path


def trusted_git_command(git_dir: Path, work_tree: Path, args: Sequence[str]) -> tuple[str, ...]:
    """The single argv builder for trusted git: canonical external metadata, closed options, escaped positionals.

    Both the executor and the hosted diagnostic compose their git invocations here, so neither can hand git an
    option it did not declare. Positional values must follow ``--``; before it, only :data:`_GIT_OPTIONS` is
    accepted. ``git_dir`` must stay outside ``work_tree`` because the workspace is model-controlled: a work tree
    that contains its own metadata could configure the collector.
    """

    git_dir = trusted_git_path(git_dir, "git metadata directory")
    work_tree = trusted_git_path(work_tree, "work tree")
    if git_dir == work_tree or git_dir in work_tree.parents or work_tree in git_dir.parents:
        raise RoleRefused("EXECUTION_NOT_COMPLETED", "git metadata must stay outside the work tree")
    # Recovery uses only these exact object/index operations. Do not admit
    # their flags for other commands in the trusted Git boundary.
    recovery_options: set[str] = set()
    if tuple(args) == ("hash-object", "-w", "--stdin"):
        recovery_options = {"-w", "--stdin"}
    elif len(args) == 4 and tuple(args[:3]) == ("update-index", "--add", "--cacheinfo"):
        mode, sep, remainder = args[3].partition(",")
        oid, sep2, path = remainder.partition(",")
        if (
            sep
            and sep2
            and mode in {"100644", "100755"}
            and _SHA40.fullmatch(oid)
            and trusted_result_path(path) == path
        ):
            recovery_options = {"--add", "--cacheinfo"}
    elif tuple(args) == ("checkout-index", "--all", "--force"):
        recovery_options = {"--force"}
    positionals = False
    for argument in args:
        _git_scalar(argument, "git argument")
        if positionals:
            continue
        if argument == "--":
            positionals = True
            continue
        if argument.startswith("-") and argument not in _GIT_OPTIONS and argument not in recovery_options:
            raise RoleRefused("EXECUTION_NOT_COMPLETED", "git argument would be read as an option")
    return (
        "git", f"--git-dir={git_dir}", f"--work-tree={work_tree}",
        "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args,
    )  # fmt: skip


def _git_environment(git_dir: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(git_dir),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _git(git_dir: Path, work_tree: Path, *args: str) -> bytes:
    """Git against the trusted metadata directory only; nothing in the work tree configures it."""

    command = trusted_git_command(git_dir, work_tree, args)
    completed = subprocess.run(
        command, cwd=work_tree, env=_git_environment(git_dir), capture_output=True, check=False, timeout=300
    )
    if completed.returncode != 0:
        action = args[0] if args else "command"
        raise RoleRefused("EXECUTION_NOT_COMPLETED", f"workspace git {action} failed")
    return completed.stdout


def _git_status(git_dir: Path, work_tree: Path, *args: str) -> int:
    """The same trusted invocation, for a caller that judges the exit status instead of the bytes."""

    command = trusted_git_command(git_dir, work_tree, args)
    return subprocess.run(
        command, cwd=work_tree, env=_git_environment(git_dir), capture_output=True, check=False, timeout=300
    ).returncode


#: A zero-change run is explained from counts only. The walk is telemetry, never authority, and is bounded.
_DIAGNOSTIC_ENTRY_LIMIT = 200_000
_HOME_STATE_DIRECTORIES = frozenset({".config", ".cache", ".local"})
_TASK_ATTACHMENT = "hunter-task.txt"


def workspace_diagnostics(workspace: Path, git_dir: Path, home: Path) -> dict[str, int]:
    """Non-content counts that separate "the model edited nothing" from "an edit the collector cannot see".

    ``NO_CHANGES`` alone cannot distinguish a model that declined to edit from one whose edits were ignored
    by ``git add --all`` (ignored paths), unreadable to the collector (permissions) or written outside the
    workspace (the isolated home). Only integers leave this function: never a path, a name or file content.
    ``-1`` means the count could not be established.
    """

    inspected = 0
    unreadable = 0

    def unreadable_directory(_error: OSError) -> None:
        nonlocal unreadable
        unreadable += 1

    def walk(root: Path, *, skip_top: frozenset[str] = frozenset()) -> int:
        nonlocal inspected, unreadable
        files = 0
        for current, directories, names in os.walk(root, onerror=unreadable_directory):
            if Path(current) == root:
                directories[:] = [name for name in directories if name not in skip_top]
                names[:] = [name for name in names if name not in skip_top]
            for name in names:
                inspected += 1
                if inspected > _DIAGNOSTIC_ENTRY_LIMIT:
                    return -1
                path = Path(current, name)
                files += 1
                if not path.is_symlink() and not os.access(path, os.R_OK):
                    unreadable += 1
        return files

    try:
        ignored = len(
            [
                item
                for item in _git(
                    git_dir, workspace, "ls-files", "-z", "--others", "--ignored", "--exclude-standard"
                ).split(b"\0")
                if item
            ]
        )
    except (RoleRefused, subprocess.SubprocessError, OSError):
        ignored = -1
    walk(workspace)
    home_files = walk(home, skip_top=_HOME_STATE_DIRECTORIES | {_TASK_ATTACHMENT})
    truncated = inspected > _DIAGNOSTIC_ENTRY_LIMIT
    return {
        "ignored_files": ignored,
        "unreadable_paths": unreadable,
        "home_files": home_files,
        "truncated": int(truncated),
    }


#: The only instruction the executor adds to the signed prompt. Collection reads the workspace diff and nothing the
#: model prints, so the directive is what makes repository edits (not a printed JSON proposal) the deliverable.
EDIT_DIRECTIVE: Final = (
    "Implement the signed task in the attached file by editing actual repository files "
    "in this workspace. Respect its allowed and prohibited paths. "
    "Do not merely explain a plan or claim completion: inspect the relevant files, "
    "make the smallest correct code/test changes. Shell commands are permitted only through "
    "the Hunter governed shell broker and only for explicitly allowlisted focused checks; "
    "never invoke an alternate shell, direct subprocess, or bypass the broker. "
    "If the governed broker is unavailable, do not run commands or tests; "
    "trusted Hunter validation still runs checks after collection. "
    "If the task cannot be implemented within the authorized scope, do not fabricate edits."
)


# Issue #770: Kilo's real #606 run exhausted the broker's bounded broad-discovery
# budget before editing. This instruction is constant (no untrusted path interpolation)
# and complements, rather than changes, the signed scope and broker enforcement.
KILO_TARGETED_START_DIRECTIVE: Final = (
    EDIT_DIRECTIVE + " Start from the attached signed task's OBJECTIVE and allowed_paths. "
    "Read the explicitly named target files directly before using any directory listing. "
    "Do not list the repository root or top-level directories or run unscoped searches; "
    "use specific file paths and narrow searches only when the task needs them. "
    "A denied governed-shell command or exhausted discovery budget is a hard boundary: "
    "do not retry it, seek an alternate shell, or keep surveying. "
    "Use permitted read/edit tools to make authorized changes promptly; "
    "if the authorized target cannot be determined, stop without fabricating edits."
)


#: The task contract the model is actually handed, described by structure and counts only. The prompt text is
#: signed, untrusted-derived and never logged: no section body, path or sentence leaves this function.
_PROMPT_SECTIONS: Final = ("SYSTEM", "TASK", "OBJECTIVE", "AUTHORITY", "OUTPUT_CONTRACT", "CONTEXT", "MISSINGNESS")
_JSON_OBJECT_CONTRACT: Final = '{"type":"object"}'
_EXTRACTION_AUTHORITY: Final = "Maximum output authority: ExtractionProposal"


def _delivered_scope(text: str) -> Mapping[str, Any]:
    """The DPM scope the objective carries.

    ``OBJECTIVE`` is one JSON line whose ``untrusted_user_task`` is itself JSON; the scope sits under its top-level
    ``governed_prevention_context`` key. Issue text lives under a different key, so it cannot spoof these counts.
    """

    match = re.search(r"^OBJECTIVE\n([^\n]*)$", text, re.MULTILINE)
    if match is None:
        return {}
    try:
        objective = json.loads(match.group(1))
        context = (
            objective["governed_prevention_context"]
            if "governed_prevention_context" in objective
            else json.loads(objective["untrusted_user_task"])["governed_prevention_context"]
        )
    except (ValueError, KeyError, TypeError):
        return {}
    return context if isinstance(context, dict) else {}


def _scope_path_count(scope: Mapping[str, Any], key: str) -> int:
    value = scope.get(key)
    return len(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else -1


def prompt_contract_summary(prompt: bytes) -> dict[str, str | int]:
    """Structural facts of the delivered prompt: which sections, what output it asks for, how wide the scope is.

    ``-1`` means a count could not be established; ``absent`` means the construct is not in the prompt.
    """

    text = prompt.decode("utf-8", errors="replace")
    sections = sum(1 for name in _PROMPT_SECTIONS if re.search(rf"^{name}$", text, re.MULTILINE))
    contract = re.search(r"^OUTPUT_CONTRACT\n([^\n]*)$", text, re.MULTILINE)
    if contract is None:
        output_contract = "absent"
    else:
        # The deliverable is the whole contract text, which may run past one line.
        declared = text[contract.start(1) :].split("\n\nCONTEXT", 1)[0].strip()
        output_contract = (
            "workspace_edits"
            if declared == WORKSPACE_EDIT_OUTPUT_CONTRACT
            else "json_object" if contract.group(1).strip() == _JSON_OBJECT_CONTRACT else "other"
        )
    scope = _delivered_scope(text)
    return {
        "prompt_bytes": len(prompt),
        "prompt_sha256_12": hashlib.sha256(prompt).hexdigest()[:12],
        "sections": sections,
        "output_contract": output_contract,
        "extraction_proposal_authority": int(_EXTRACTION_AUTHORITY in text),
        "scope_allowed_paths": _scope_path_count(scope, "scope_allowed_paths"),
        "scope_prohibited_paths": _scope_path_count(scope, "scope_prohibited_paths"),
    }


def materialize_base(
    workspace: Path, git_dir: Path, *, remote: str, base_sha: str, remediation_branch: str | None = None
) -> None:
    """A credential-free workspace at exactly the signed base.

    The Issue path proves its base is reachable from remote ``main``. A remediation (ADR 0039 L4) instead runs
    on its parent PR branch: the base must be *exactly* the branch's current head, which is the value the
    control job bound into the signed authorization. A moved branch is ``PR_HEAD_MOVED`` and no model runs.
    """

    if _SHA40.fullmatch(base_sha) is None:
        raise RoleRefused("BASE_NOT_ON_MAIN", "base is not an exact commit")
    # Everything below writes as the trusted user: the paths and the remote are canonical, option-free values.
    workspace = trusted_git_path(workspace, "workspace")
    git_dir = trusted_git_path(git_dir, "git metadata directory")
    remote = trusted_remote(remote)
    if remediation_branch is not None:
        trusted_branch(remediation_branch)  # refused before anything is created or fetched
    workspace.mkdir(parents=True, exist_ok=True)
    _git(git_dir, workspace, "init", "--quiet")
    git_dir.chmod(0o700)
    _git(git_dir, workspace, "fetch", "--quiet", "--no-tags", "--", remote, "+refs/heads/main:refs/remotes/origin/main")
    if remediation_branch is None:
        ancestry = _git_status(git_dir, workspace, "merge-base", "--is-ancestor", base_sha, "refs/remotes/origin/main")
        if ancestry != 0:
            raise RoleRefused("BASE_NOT_ON_MAIN", "the signed base is not reachable from main")
    else:
        branch = trusted_branch(remediation_branch)
        _git(
            git_dir, workspace, "fetch", "--quiet", "--no-tags", "--", remote,
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        )  # fmt: skip
        head = (
            _git(git_dir, workspace, "rev-parse", "--verify", "--end-of-options", f"refs/remotes/origin/{branch}")
            .decode()
            .strip()
        )
        if head != base_sha:
            raise RoleRefused("PR_HEAD_MOVED", "the remediated pull request head is no longer the bound head")
    _git(git_dir, workspace, "checkout", "--quiet", "--detach", base_sha, "--")


def collect_result(
    workspace: Path, git_dir: Path, *, authorization_id: str, branch: str, base_sha: str, allow_empty: bool = False
) -> bytes:
    """The closed-schema hostile result: added or modified regular files only (salvaged from #558)."""

    if _SHA40.fullmatch(base_sha) is None:
        raise RoleRefused("BASE_NOT_ON_MAIN", "base is not an exact commit")
    _git(git_dir, workspace, "add", "--all")
    listing = _git(git_dir, workspace, "diff", "--cached", "--no-renames", "--name-status", "-z", base_sha, "--").split(
        b"\0"
    )
    entries = [item for item in listing if item]
    if not entries and not allow_empty:
        raise RoleRefused("NO_CHANGES", "the model produced no candidate change")
    files: list[dict[str, str]] = []
    for status, raw_path in zip(entries[::2], entries[1::2], strict=True):
        if status not in (b"A", b"M"):
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "unsupported change kind")
        try:
            path = trusted_result_path(raw_path.decode("utf-8"))
        except UnicodeDecodeError:
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "non-UTF-8 path") from None
        if not path or path.startswith("-") or path.startswith("/") or ".." in Path(path).parts or "\0" in path:
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "unsafe path in candidate change")
        mode = _git(git_dir, workspace, "ls-files", "--stage", "--", path).decode().split(" ", 1)[0]
        if mode not in ("100644", "100755"):
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "unsupported file mode")
        content = _git(git_dir, workspace, "cat-file", "blob", "--", f":{path}")
        files.append(
            {
                "path": path,
                "content_b64": base64.b64encode(content).decode("ascii"),
                "sha256": hashlib.sha256(content).hexdigest(),
                "mode": mode,
            }
        )
    return state.canonical_json(
        {
            "schema_version": core.RESULT_SCHEMA_VERSION,
            "authorization_id": authorization_id,
            "base_sha": base_sha,
            "branch": branch,
            "files": files,
        }
    )


#: First base64 character that depends only on the secret, for each byte alignment inside a stream.
_BASE64_SECRET_ONLY_START: Final = (0, 2, 3)


def _encodings(secret: str) -> set[bytes]:
    """A secret's raw, hex, URL-encoded and every-alignment base64 (standard and URL-safe) forms."""

    raw = secret.encode("utf-8")
    variants = {raw, raw.hex().encode(), raw.hex().upper().encode(), urllib.parse.quote(secret, safe="").encode()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for offset, start in enumerate(_BASE64_SECRET_ONLY_START):
            encoded = encode(b"\0" * offset + raw).rstrip(b"=")
            variants.add(encoded[start:-2])  # the tail may mix with whatever byte follows the secret
    return {variant for variant in variants if len(variant) >= 8}


#: Credential shapes refused without knowing any secret value (defence in depth beside push protection).
_CREDENTIAL_SHAPE = re.compile(
    rb"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16})"
)


def result_carries_credential_shape(document: bytes) -> bool:
    payload = json.loads(document)
    return any(_CREDENTIAL_SHAPE.search(base64.b64decode(item["content_b64"])) for item in payload["files"])


def result_carries_secret(document: bytes, secrets: Sequence[str]) -> bool:
    """True if any file in the result contains a secret raw, hex, URL-encoded or base64-encoded."""

    payload = json.loads(document)
    contents = [base64.b64decode(item["content_b64"]) for item in payload["files"]]
    needles = {variant for secret in secrets if secret for variant in _encodings(secret)}
    return any(needle in content for content in contents for needle in needles)


# --- OpenCode workspace and permission contract (Issue #574) --------------------------------------------

#: Tools the isolated model may use against its own workspace. Every other tool, including all
#: external-directory, web, subagent, skill and question actions, is denied by the catch-all rule.
_OPENCODE_WORKSPACE_TOOLS: Final = ("read", "edit", "glob", "grep", "lsp")
#: ``bash`` stays visible for OpenCode's free-tier classifier, but the trusted shell below refuses every
#: command, so the permission entry can never execute anything outside the contract.
_OPENCODE_PERMISSION: Final[Mapping[str, str]] = {
    "*": "deny",
    "external_directory": "deny",
    **{tool: "allow" for tool in _OPENCODE_WORKSPACE_TOOLS},
    "bash": "allow",
}
_OPENCODE_DENIED_SHELL: Final = "#!/bin/sh\necho 'Hunter governed runtime forbids shell execution' >&2\nexit 126\n"
_OPENCODE_DENIED_SHELL_NAME: Final = "hunter-denied-shell"
_OPENCODE_RUNTIME_INSTRUCTION_NAME: Final = "hunter-provider-runtime.md"
_OPENCODE_RUNTIME_INSTRUCTIONS: Final = (
    "Operate only with the provider tools enabled by this governed runtime: read, edit, glob, grep and lsp. "
    "Do not attempt shell or test commands, web access, subagents/tasks, skills, questions, or "
    "external-directory access. Provider-side validation is not completion evidence; the trusted parent "
    "owns exact-head targeted validation after publication."
)


def _is_opencode_run(argv: Sequence[str]) -> bool:
    return len(argv) >= 2 and Path(argv[0]).name == "opencode" and argv[1] == "run"


def opencode_workspace_argv(argv: Sequence[str], workspace: Path) -> tuple[str, ...]:
    """``opencode run`` bound to ``workspace`` in pure mode; every other word is forwarded unchanged."""

    if not _is_opencode_run(argv):
        return tuple(argv)
    return (argv[0], "--pure", "run", "--dir", str(workspace), *argv[2:])


def _governed_workspace_policy(home: Path, runtime: str) -> tuple[Path, Path, dict[str, object]]:
    """Materialize one trusted, deny-by-default tool and shell policy for an isolated runtime."""
    config_dir = home / ".config" / runtime
    config_dir.mkdir(parents=True, exist_ok=True)
    shell = config_dir / _OPENCODE_DENIED_SHELL_NAME
    # A repeated invocation may encounter the prior read-only shell.
    if shell.exists():
        shell.chmod(0o700)
    shell.write_text(_OPENCODE_DENIED_SHELL, encoding="utf-8")
    shell.chmod(0o555)
    if not (shell.is_file() and os.access(shell, os.X_OK)):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", "the governed model shell is not executable")
    instructions = config_dir / _OPENCODE_RUNTIME_INSTRUCTION_NAME
    instructions.write_text(_OPENCODE_RUNTIME_INSTRUCTIONS, encoding="utf-8")
    permission = dict(_OPENCODE_PERMISSION)
    content: dict[str, object] = {
        "permission": permission,
        "agent": {"build": {"permission": dict(permission)}},
        "instructions": [str(instructions)],
        "shell": str(shell),
    }
    return config_dir, shell, content


def opencode_workspace_environment(home: Path, workspace: Path) -> dict[str, str]:
    """The ephemeral OpenCode contract: trusted inline config, no project config, no real shell.

    The shell lives outside the workspace (``external_directory`` is denied), is read-only, and is
    verified before use: OpenCode silently falls back to a real shell when the configured one is
    missing or not executable. The permission map is repeated under the shipped ``build`` agent because
    agent rules take precedence over global rules.
    """

    config_dir, shell, content = _governed_workspace_policy(home, "opencode")
    return {
        "PWD": str(workspace),
        "SHELL": str(shell),
        "OPENCODE_CONFIG_DIR": str(config_dir),
        "OPENCODE_CONFIG_CONTENT": json.dumps(content, sort_keys=True, separators=(",", ":")),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_AUTO_SHARE": "false",
        "OPENCODE_DISABLE_AUTOUPDATE": "true",
    }


#: Non-secret environment every production model launch receives (the execute job's ``model_public_env``).
MODEL_PUBLIC_ENVIRONMENT: Final[Mapping[str, str]] = {"LANG": "C.UTF-8"}


@dataclass(frozen=True, slots=True)
class OpenCodeInvocation:
    """One complete, production-equivalent OpenCode launch (Issue #574).

    The hosted diagnostic probe launches through exactly this value, so diagnostic parity is structural rather
    than a second copy of the contract that can drift: the workspace binding, argv, private prompt attachment,
    permission map and shell contract are the ones the executor itself uses.
    """

    argv: tuple[str, ...]
    stdin: bytes
    public_env: Mapping[str, str]


def opencode_invocation(
    model_argv: Sequence[str],
    *,
    prompt: bytes,
    home: Path,
    workspace: Path,
    model_environment: Mapping[str, str] = MODEL_PUBLIC_ENVIRONMENT,
) -> OpenCodeInvocation:
    """Bind one ``opencode run`` to ``workspace``, its private prompt attachment and the trusted permissions.

    ``opencode run [message..]`` does not consume stdin as a task, so the prompt is attached as a private file and
    only a constant, non-sensitive positional instruction (``EDIT_DIRECTIVE``) enters argv. The prompt stays out of
    the process arguments and ``sudo`` logs.
    """

    prompt_path = home / _TASK_ATTACHMENT
    prompt_path.write_bytes(prompt)
    prompt_path.chmod(0o600)
    return OpenCodeInvocation(
        argv=opencode_workspace_argv((*model_argv, EDIT_DIRECTIVE, "--file", str(prompt_path)), workspace),
        stdin=b"",
        public_env={
            **model_environment,
            **opencode_workspace_environment(home, workspace),
            "HOME": str(home),
            "PWD": str(workspace),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
        },
    )


def kilo_workspace_environment(home: Path, workspace: Path) -> dict[str, str]:
    """Install the deny-by-default Kilo 7.8.18 runtime policy without OpenCode configuration."""
    config_dir, shell, content = _governed_workspace_policy(home, "kilo")
    return {
        "PWD": str(workspace),
        "SHELL": str(shell),
        "KILO_CONFIG_DIR": str(config_dir),
        "KILO_CONFIG_CONTENT": json.dumps(content, sort_keys=True, separators=(",", ":")),
        "KILO_DISABLE_PROJECT_CONFIG": "1",
        "KILO_DISABLE_CLAUDE_CODE": "1",
    }


def _is_kilo_run(argv: Sequence[str]) -> bool:
    return len(argv) >= 2 and Path(argv[0]).name == "kilo" and argv[1] == "run"


def kilo_invocation(
    model_argv: Sequence[str],
    *,
    prompt: bytes,
    home: Path,
    workspace: Path,
    model_environment: Mapping[str, str] = MODEL_PUBLIC_ENVIRONMENT,
) -> OpenCodeInvocation:
    """Bind the Kilo invocation to a private task attachment and isolated workspace."""
    if (
        len(model_argv) != 4
        or not _is_kilo_run(model_argv)
        or model_argv[2] not in {"--model", "-m"}
        or not model_argv[3].strip()
        or model_argv[3].startswith("-")
    ):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", "Kilo requires exactly run --model MODEL")

    # Kilo owns its own governed configuration; never inherit legacy OpenCode flags.
    governed_env = kilo_workspace_environment(home, workspace)
    prompt_path = home / _TASK_ATTACHMENT
    prompt_path.write_bytes(prompt)
    prompt_path.chmod(0o600)
    return OpenCodeInvocation(
        argv=(
            model_argv[0],
            "run",
            "--auto",  # Kilo CI: approvals obey the governed deny-first policy.
            "--dir",
            str(workspace),
            "--model",
            model_argv[3],
            KILO_TARGETED_START_DIRECTIVE,
            "--file",
            str(prompt_path),
        ),
        stdin=b"",
        public_env={
            **model_environment,
            **governed_env,
            # The pinned Kilo CLI uses /usr/bin/env node; the isolated env has no inherited PATH.
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "PWD": str(workspace),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
        },
    )


def _is_codex_exec(argv: Sequence[str]) -> bool:
    return len(argv) >= 2 and Path(argv[0]).name == "codex" and argv[1] == "exec"


def codex_invocation(
    model_argv: Sequence[str],
    *,
    prompt: bytes,
    home: Path,
    workspace: Path,
    model_environment: Mapping[str, str] = MODEL_PUBLIC_ENVIRONMENT,
) -> OpenCodeInvocation:
    """Build a bounded Codex invocation; OS-level principal isolation remains mandatory.

    This is an argv/environment adapter, NOT a macOS isolation implementation.
    It is only safe when launched through the existing separate-UID Isolation port.
    Codex's own workspace sandbox is defense in depth, not the credential boundary.
    """
    if not _is_codex_exec(model_argv):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", "Codex adapter requires codex exec")
    # Reject caller-provided flags that could override the sandbox, directory,
    # config source, or inject a positional task outside the sealed prompt.
    if any(
        arg
        in {
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            "--add-dir",
            "--cd",
            "-C",
            "--sandbox",
            "-s",
            "--profile",
            "-p",
            "--config",
            "-c",
            "--oss",
            "--local-provider",
            "--worktree",
            "--approve-for-me",
            "--image",
            "-i",
            "--",
        }
        or arg.startswith(("--config=", "--sandbox=", "--cd=", "--add-dir=", "--profile="))
        for arg in model_argv[2:]
    ):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", "untrusted Codex launch flags")
    # Only permit an explicit model choice, never arbitrary positional instructions.
    if (
        len(model_argv) != 4
        or model_argv[2] not in {"--model", "-m"}
        or not model_argv[3].strip()
        or model_argv[3].startswith("-")
    ):
        raise RoleRefused("EXECUTION_NOT_COMPLETED", "Codex model argv must contain only --model MODEL")
    # The model's transient HOME is created by the trusted executor, then
    # chowned to the isolated principal by Isolation.prepare. Codex login
    # material is never copied from the runner owner's ~/.codex.
    # Without a dedicated credential handoff and macOS sandbox, this adapter
    # must remain inactive in the production workflow.
    codex_home = home / ".codex"
    return OpenCodeInvocation(
        argv=(
            model_argv[0],
            "exec",
            "--model",
            model_argv[3],
            "--sandbox",
            "workspace-write",
            "--cd",
            str(workspace),
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-user-config",
            "-c",
            'model_reasoning_effort="low"',
            "-c",
            "sandbox_workspace_write.network_access=false",
            "-",
        ),
        stdin=prompt,
        public_env={
            **model_environment,
            "HOME": str(home),
            "PWD": str(workspace),
            "CODEX_HOME": str(codex_home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
        },
    )


# --- executor ------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExecutorConfig:
    remote: str
    model_argv: tuple[str, ...]
    model_public_env: Mapping[str, str]
    model_secret_env: Mapping[str, str]
    handoff_key: X25519PrivateKey
    result_recipient: Any  # X25519PublicKey
    prompt_verifier: PromptAutomationVerifier
    model_timeout_seconds: float = MODEL_TIMEOUT_SECONDS
    #: ADR 0041 F2: trusted, model-free provider probe run after a failed primary launch (``None``: no fallback).
    provider_probe: Callable[[], str] | None = None
    # Independently authenticated, current operational evidence from the trusted executor bootstrap.
    runtime_capacity: VerifiedRuntimeCapacity | None = None
    stage_attestation_sha256: str | None = None
    repository: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutorOutcome:
    sealed_result: bytes | None
    advisory_code: str | None
    #: ADR 0041 F2: reported only for a primary run that launched and exited non-zero. Closed categories only.
    stderr_category: str | None = None
    probe_category: str | None = None
    #: ADR 0041 F8: the armed canary's gateway refusal evidence (counts and digest only), else ``None``.
    canary_refusal: Mapping[str, Any] | None = None
    sealed_checkpoint: bytes | None = None


def require_governed_kilo_isolation(model_argv: Sequence[str], isolation: Isolation) -> None:
    """Refuse Kilo on the legacy host runner until container/egress enforcement is wired."""
    if _is_kilo_run(model_argv) and not (
        type(isolation).__module__ == "hunter.automation.issue_agent_kilo_container"
        and type(isolation).__name__ == "KiloContainerIsolation"
    ):
        raise RoleRefused("EXECUTION_NOT_STARTED", "Kilo requires governed container isolation")


def require_attempt_executor(model_argv: Sequence[str], isolation: Isolation, *, fallback: bool) -> None:
    """ADR 0041 F1/F5: Codex may be primary or fallback, only through the attested Mac port.

    The role, signed handoff and attempt identity stay unchanged. Provider selection belongs to trusted control
    code; permitting the primary here never grants a caller a new authorization or bypasses F6 session policy.
    """

    codex = _is_codex_exec(model_argv)
    if not codex:
        if fallback:
            raise RoleRefused("EXECUTION_NOT_STARTED", "the admitted fallback runs only Codex")
        return
    from hunter.automation.issue_agent_mac_fallback import MacCodexIsolation

    if type(isolation) is not MacCodexIsolation or not isolation.attested:
        raise RoleRefused("EXECUTION_NOT_STARTED", "Codex fallback isolation has not been attested")


def _verified_adaptive_manifest(manifest: Any, bound: Mapping[str, Any]) -> dict[str, Any]:
    lineage = bound["lineage"]
    try:
        validate_adaptive_manifest(manifest, _scope(bound["task_scope"]))
        digest = adaptive_digest(manifest)
        first = manifest["units"][0]
        if (
            digest != lineage["adaptive_plan_sha256"]
            or digest != lineage["prompt_sha256"]
            or len(manifest["units"]) != lineage["adaptive_unit_count"]
            or len(manifest["required_rules"]) != lineage["adaptive_required_rule_count"]
            or any(lineage[field] != first[field] for field in ("build_record_id", "envelope_id", "prompt_artifact_id"))
        ):
            raise PromptTaskAuthorityError("adaptive plan differs from signed lineage")
    except (PromptTaskAuthorityError, KeyError, TypeError, ValueError) as error:
        raise RoleRefused(
            "TRANSPORT_INTEGRITY_FAILED", "adaptive parent authorization is incomplete or changed"
        ) from error
    return manifest


def _verify_runtime_capacity(document: Any, config: ExecutorConfig) -> str | None:
    """Verify the existing signed handoff against the independent runtime fact.

    Legacy handoffs remain readable; a capability-bound execution can never
    silently fall back to their unbound sizing or a different provider/model.
    """
    if document is None and config.runtime_capacity is None:
        return None
    try:
        capacity = VerifiedRuntimeCapacity.from_document(document)
        if capacity != config.runtime_capacity or capacity.invocation_sha256 != runtime_invocation_digest(
            config.model_argv
        ):
            raise ValueError("runtime binding differs")
        capacity.require_current(datetime.now(UTC))
        return runtime_engineering_profile(capacity).profile_identity
    except (ValueError, TypeError, PromptTaskAuthorityError) as error:
        raise RoleRefused("EXECUTION_NOT_STARTED", "verified model capacity is missing, expired or changed") from error


def _open_adaptive_units(
    bundle: Any, bound: Mapping[str, Any], config: ExecutorConfig, authorization_id: str
) -> tuple[dict[str, Any], list[bytes]]:
    if (
        not isinstance(bundle, dict)
        or set(bundle) != {"schema_version", "authorization_id", "manifest", "units"}
        or bundle["schema_version"] != "hunter-issue-agent-handoff-bundle-v2"
        or bundle["authorization_id"] != authorization_id
    ):
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "adaptive handoff schema mismatch")
    manifest = _verified_adaptive_manifest(bundle["manifest"], bound)
    runtime_profile = _verify_runtime_capacity(manifest.get("runtime_capacity"), config)
    units = bundle["units"]
    if not isinstance(units, list) or len(units) != len(manifest["units"]):
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "adaptive handoff unit inventory is incomplete")
    prompts = []
    for record, unit in zip(manifest["units"], units, strict=True):
        try:
            if (
                not isinstance(unit, dict)
                or set(unit) != {"handoff_document", "prompt_artifact_id", "prompt"}
                or not isinstance(unit["prompt"], str)
            ):
                raise ValueError("unit schema")
            handoff = PromptAutomationEnvelopeHandoff.from_json(unit["handoff_document"]).to_envelope()
            handoff.verify_issuer_signature(config.prompt_verifier)
            raw = unit["prompt"].encode("utf-8")
            if (
                len(raw) != record["prompt_bytes"]
                or len(raw) > manifest["available_input_bytes"]
                or state.sha256_hex(raw) != record["prompt_sha256"]
                or unit["prompt_artifact_id"] != record["prompt_artifact_id"]
                or handoff.envelope_id != record["envelope_id"]
                or handoff.build_record_id != record["build_record_id"]
                or handoff.task_request_id != record["task_request_id"]
                or (runtime_profile is not None and handoff.profile_identity != runtime_profile)
            ):
                raise ValueError("unit prompt identity")
            # Verify actual rendered objective and exact text of every required
            # rule, not a filepath reference or a model-asserted receipt.
            objective_text = unit["prompt"].split("\nOBJECTIVE\n", 1)[1].split("\n\nAUTHORITY\n", 1)[0]
            objective = json.loads(objective_text)
            if set(objective) != {"untrusted_user_task", "governed_prevention_context"} or not isinstance(
                objective["untrusted_user_task"], str
            ):
                raise ValueError("unit objective shape")
            ctxt = objective["governed_prevention_context"]
            rows = decode_adaptive_rules(ctxt)
            actual_rules = {rule["id"]: adaptive_digest(rule) for rule in rows}
            if (
                not isinstance(ctxt, dict)
                or adaptive_digest(ctxt) != record["context_sha256"]
                or (
                    manifest["schema_version"] == "hunter-adaptive-prompt-plan-v1"
                    and (
                        ctxt["schema_version"] != "engineering-adaptive-context-v1"
                        or ctxt["parent_scope_sha256"] != manifest["scope_sha256"]
                    )
                )
                or (
                    manifest["schema_version"] in ("hunter-adaptive-prompt-plan-v2", "hunter-adaptive-prompt-plan-v3")
                    and (
                        ctxt["schema_version"] != "engineering-adaptive-context-v2"
                        or "parent_scope_sha256" in ctxt
                        or "selected_prevention_rules_sha256" in ctxt
                    )
                )
                or ctxt["parent_inventory_sha256"] != manifest["parent_inventory_sha256"]
                or ctxt["scope_base_sha"] != bound["base_sha"]
                or ctxt["scope_task_id"] != bound["task_scope"]["task_id"]
                or ctxt["scope_allowed_paths"] != record["write_paths"]
                or ctxt["evaluation_paths"] != record["paths"]
                or ctxt["scope_prohibited_paths"] != bound["task_scope"]["prohibited_paths"]
                or ctxt["unit_index"] != record["index"]
                or ctxt["unit_count"] != len(units)
                or len(actual_rules) != len(rows)
                or sorted(actual_rules) != sorted(set(record["rule_ids"]) | set(record["advisory_delivered_ids"]))
                or ctxt["advisory_elided_ids"] != record["advisory_elided_ids"]
                or any(
                    (manifest["required_rules"].get(ident) or manifest["advisory_rules"].get(ident)) != sha
                    for ident, sha in actual_rules.items()
                )
                or state.sha256_hex(objective["untrusted_user_task"].encode()) != record["task_sha256"]
            ):
                raise ValueError("unit coverage or exact task mismatch")
            projection = manifest["task_projection"]
            if projection is not None:
                projected = json.loads(objective["untrusted_user_task"])
                if projection.get("source_encoding") == "governed-context-utf8-v1":
                    source = ctxt.get("owner_required_source")
                    if not isinstance(source, str) or "issue_body" in projected:
                        raise ValueError("exact governed source representation missing or ambiguous")
                    source_text = source.encode()
                else:
                    source_text = projected.pop("issue_body").encode()
                if adaptive_digest(projected) != projection["static_sha256"]:
                    raise ValueError("owner task static contract changed")
                cursor = 0
                for section in projection["sections"]:
                    if section["id"] not in record["section_ids"]:
                        continue
                    size = section["byte_length"]
                    if hashlib.sha256(source_text[cursor : cursor + size]).hexdigest() != section["sha256"]:
                        raise ValueError("owner governing requirement lost or modified")
                    cursor += size
                if cursor != len(source_text):
                    raise ValueError("owner task has extra or missing required bytes")
        except (ValueError, KeyError, TypeError, IndexError, PromptTaskAuthorityError) as error:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "adaptive prompt or rule delivery is not exact") from error
        prompts.append(raw)
    return manifest, prompts


def _adaptive_tree_paths(git_dir: Path, workspace: Path, before: str, after: str) -> list[str]:
    listing = _git(
        git_dir,
        workspace,
        "diff-tree",
        "-r",
        "--no-commit-id",
        "--no-renames",
        "--name-status",
        "-z",
        before,
        after,
        "--",
    ).split(b"\0")
    entries = [item for item in listing if item]
    paths = []
    for status, raw in zip(entries[::2], entries[1::2], strict=True):
        if status not in (b"A", b"M"):
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "adaptive unit uses unsupported change kind")
        path = trusted_result_path(raw.decode("utf-8", errors="strict"))
        if _git(git_dir, workspace, "ls-files", "--stage", "--", path).decode().split(" ", 1)[0] not in (
            "100644",
            "100755",
        ):
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "adaptive unit uses unsupported file mode")
        paths.append(path)
    return sorted(paths)


def _checkpoint_payload(delivery: Mapping[str, Any], count: int) -> bytes:
    """Canonical prefix of the same adaptive result, not a second result authority."""
    receipts = delivery["unit_receipts"][:count]
    paths = {path for receipt in receipts for path in receipt["changed_paths"]}
    inner = delivery["result_document"]
    return state.canonical_json(
        {
            "schema_version": "hunter-adaptive-executor-checkpoint-v1",
            "manifest": delivery["manifest"],
            "unit_receipts": receipts,
            "base_tree": delivery["base_tree"],
            "final_tree": receipts[-1]["after_tree"],
            "result_document": {**inner, "files": [item for item in inner["files"] if item["path"] in paths]},
        }
    )


def _verify_stage_checkpoint_history(view: state.AuthorizationView, delivery: Mapping[str, Any]) -> None:
    for checkpoint in view.stage_checkpoints:
        index = checkpoint["stage_index"]
        receipt = delivery["unit_receipts"][index - 1]
        if (
            receipt["stage_nonce"] != checkpoint["nonce"]
            or receipt["stage_run_id"] != checkpoint["checkpoint_artifact"]["run_id"]
            or receipt["stage_attestation_sha256"] != checkpoint["attestation_sha256"]
            or state.sha256_hex(_checkpoint_payload(delivery, index)) != checkpoint["checkpoint_plaintext_sha256"]
        ):
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "stage history differs from authenticated checkpoint")


def _restore_stage_checkpoint(
    view: state.AuthorizationView,
    bound: Mapping[str, Any],
    config: ExecutorConfig,
    checkpoint_envelope: bytes | None,
    workspace: Path,
    git_dir: Path,
    base_tree: str,
) -> tuple[list[dict[str, Any]], set[str], str]:
    checkpoint = view.latest_stage_checkpoint
    if checkpoint is None:
        if checkpoint_envelope is not None:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "unsolicited stage checkpoint")
        return [], set(), base_tree
    artifact = checkpoint["checkpoint_artifact"]
    if checkpoint_envelope is None or state.sha256_hex(checkpoint_envelope) != artifact["ciphertext_sha256"]:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "signed stage checkpoint artifact is absent or changed")
    try:
        binding = TransportBinding(
            payload_kind="checkpoint",
            repository_id=view.records[0]["repository_id"],
            issue_number=view.records[0]["issue_number"],
            authorization_id=view.authorization_id,
            base_sha=bound["base_sha"],
            task_scope_sha256=bound["task_scope_sha256"],
            execution_id=view.execution_id,
            handoff_sha256=bound["lineage"]["handoff_sha256"],
            plaintext_sha256=checkpoint["checkpoint_plaintext_sha256"],
            recipient_key_id=recipient_key_id(config.handoff_key.public_key()),
            stage_index=checkpoint["stage_index"],
            stage_nonce=checkpoint["nonce"],
            stage_run_id=artifact["run_id"],
            stage_attestation_sha256=checkpoint["attestation_sha256"],
        )
        if binding.digest() != artifact["aad_sha256"]:
            raise TransportIntegrityError("checkpoint header digest differs")
        raw = open_sealed(checkpoint_envelope, recipient=config.handoff_key, expected=binding)
    except TransportIntegrityError as error:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint failed authenticated recovery") from error
    _, delivery = _adaptive_result(raw, bound, partial_count=checkpoint["stage_index"])
    if delivery["base_tree"] != base_tree:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint Base tree differs")
    _verify_stage_checkpoint_history(view, delivery)
    inner = delivery["result_document"]
    if (
        set(inner) != {"schema_version", "authorization_id", "base_sha", "branch", "files"}
        or inner["schema_version"] != core.RESULT_SCHEMA_VERSION
        or inner["authorization_id"] != view.authorization_id
        or inner["base_sha"] != bound["base_sha"]
        or inner["branch"] != bound["execution_branch"]
    ):
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint result contract differs")
    files: tuple[core.CandidateFile, ...] = ()
    if inner["files"]:
        try:
            files = core.validate_bound_result(
                state.canonical_json(inner),
                binding=core.ResultBinding(
                    view.authorization_id,
                    config.repository or "",
                    bound["execution_branch"],
                    bound["base_sha"],
                    _scope(bound["task_scope"]),
                    tuple((_remediation_group(view) or {}).get("finding_ids", ())),
                ),
                rehearsal=False,
            ).files
        except core.ReplacementExecutorError as error:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint file contract refused") from error
    by_path = {item.path: item for item in files}
    seen: set[str] = set()
    prior = base_tree
    for receipt in delivery["unit_receipts"]:
        paths = set(receipt["changed_paths"])
        if seen & paths or not paths <= by_path.keys() or receipt["before_tree"] != prior:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint stage inventory differs")
        for path in sorted(paths):
            item = by_path[path]
            process = subprocess.run(
                trusted_git_command(git_dir, workspace, ("hash-object", "-w", "--stdin")),
                cwd=workspace,
                env=_git_environment(git_dir),
                input=item.content,
                capture_output=True,
                check=False,
                timeout=300,
            )
            blob = process.stdout.decode().strip()
            if process.returncode or _SHA40.fullmatch(blob) is None:
                raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint blob recovery failed")
            _git(git_dir, workspace, "update-index", "--add", "--cacheinfo", f"{item.mode},{blob},{path}")
        after = _git(git_dir, workspace, "write-tree").decode().strip()
        if after != receipt["after_tree"] or set(_adaptive_tree_paths(git_dir, workspace, prior, after)) != paths:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint actual stage tree differs")
        prior = after
        seen.update(paths)
    if prior != delivery["final_tree"] or seen != by_path.keys():
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint result inventory incomplete")
    _git(git_dir, workspace, "checkout-index", "--all", "--force")
    return delivery["unit_receipts"], seen, prior


def _run_adaptive_executor(
    *,
    view: state.AuthorizationView,
    bound: Mapping[str, Any],
    bundle: Any,
    config: ExecutorConfig,
    isolation: Isolation,
    workroot: Path,
    issue: int,
    authorization_id: str,
    fallback: bool,
    checkpoint_envelope: bytes | None = None,
) -> ExecutorOutcome:
    manifest, prompts = _open_adaptive_units(bundle, bound, config, authorization_id)
    require_governed_kilo_isolation(config.model_argv, isolation)
    require_attempt_executor(config.model_argv, isolation, fallback=fallback)
    # The existing Mac Codex attestation pins one exact per-run workroot and
    # one owner-approved device session. Never silently reroute or multiply it.
    staged = view.staged_execution
    writer_count = sum(bool(record["write_paths"]) for record in manifest["units"])
    if staged and not fallback and len(manifest["units"]) > 1:
        raise RoleRefused("EXECUTION_NOT_STARTED", "active execution port has no nonce-bound stage continuation")
    if not staged and writer_count > 1 and (fallback or _is_codex_exec(config.model_argv)):
        raise RoleRefused(
            "EXECUTION_NOT_STARTED",
            "adaptive multi-unit execution needs an independently qualified existing isolation port",
        )
    if bound.get("fallback_canary") is True:
        raise RoleRefused("EXECUTION_NOT_STARTED", "the single-run canary is not an adaptive delivery")
    base_workspace, git_dir = workroot / "workspace", workroot / "trusted.git"
    materialize_base(
        base_workspace,
        git_dir,
        remote=config.remote,
        base_sha=bound["base_sha"],
        remediation_branch=bound["execution_branch"] if _runs_on_lineage_branch(bound) else None,
    )
    base_tree = _git(git_dir, base_workspace, "write-tree").decode().strip()
    predecessor = base_tree
    receipts: list[dict[str, Any]] = []
    all_paths: set[str] = set()
    if staged:
        if not config.repository:
            raise RoleRefused("EXECUTION_NOT_STARTED", "staged execution requires the actual repository identity")
        if fallback and (
            config.stage_attestation_sha256 is None
            or config.stage_attestation_sha256 != getattr(isolation, "attestation_sha256", None)
        ):
            raise RoleRefused("EXECUTION_NOT_STARTED", "stage lacks its actual attestation")
        receipts, all_paths, predecessor = _restore_stage_checkpoint(
            view, bound, config, checkpoint_envelope, base_workspace, git_dir, base_tree
        )
    elif checkpoint_envelope is not None:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "legacy authorization cannot receive a stage checkpoint")
    secret_values = list(config.model_secret_env.values())
    start = time.monotonic()
    workspace = base_workspace
    stage_start = len(receipts)
    if stage_start >= len(prompts):
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "checkpoint already covers the final stage")
    stage_document: bytes | None = None
    selected = list(zip(manifest["units"], prompts, strict=True))[stage_start:]
    if staged:
        selected = selected[:1]
    for record, prompt in selected:
        if not staged and not record["write_paths"]:
            # All prompt bytes, signatures, requirements and scope were verified
            # before any workspace or provider launch. A read-only unit produces
            # no authoritative model output; carry the exact accepted tree forward.
            receipts.append(
                {
                    "index": record["index"],
                    "prompt_sha256": record["prompt_sha256"],
                    "before_tree": predecessor,
                    "after_tree": predecessor,
                    "changed_paths": [],
                    "execution": "verified_read_only",
                }
            )
            continue
        if staged or writer_count == 1:
            home = workroot / "home"
        else:
            # Fresh isolated task attachment and worktree for each unit. Only
            # the previous accepted trusted index is carried to the next unit;
            # model HOME, ignored files and arbitrary intermediate state are not.
            unit_root = workroot / f"unit-{record['index']:03}"
            unit_root.mkdir(mode=0o700)
            workspace, home = unit_root / "workspace", unit_root / "home"
            workspace.mkdir(mode=0o700)
            _git(git_dir, workspace, "checkout-index", "--all")
        home.mkdir(mode=0o700, exist_ok=True)
        if _is_opencode_run(config.model_argv):
            invocation = opencode_invocation(
                config.model_argv,
                prompt=prompt,
                home=home,
                workspace=workspace,
                model_environment=config.model_public_env,
            )
        elif _is_kilo_run(config.model_argv):
            invocation = kilo_invocation(
                config.model_argv,
                prompt=prompt,
                home=home,
                workspace=workspace,
                model_environment=config.model_public_env,
            )
        elif _is_codex_exec(config.model_argv):
            invocation = codex_invocation(
                config.model_argv,
                prompt=prompt,
                home=home,
                workspace=workspace,
                model_environment=config.model_public_env,
            )
        else:
            raise RoleRefused("EXECUTION_NOT_STARTED", "adaptive delivery has no governed attachment port")
        remaining = config.model_timeout_seconds - (time.monotonic() - start)
        if remaining <= 0:
            return ExecutorOutcome(None, "MODEL_TIMEOUT")
        try:
            isolation.prepare(workspace, home)
            status = isolation.run(
                invocation.argv,
                cwd=workspace,
                public_env=invocation.public_env,
                secret_env=config.model_secret_env,
                stdin=invocation.stdin,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            return ExecutorOutcome(None, "MODEL_TIMEOUT")
        finally:
            isolation.stop()
        secret_values.extend(getattr(isolation, "session_secrets", ()))
        if status != 0:
            return ExecutorOutcome(None, "PROVIDER_UNAVAILABLE")
        _git(git_dir, workspace, "add", "--all")
        after = _git(git_dir, workspace, "write-tree").decode().strip()
        paths = _adaptive_tree_paths(git_dir, workspace, predecessor, after)
        if not set(paths) <= set(record["write_paths"]):
            raise RoleRefused(
                "EXECUTOR_RESULT_REJECTED", "adaptive unit changed paths outside its exact assigned write area"
            )
        if staged:
            formatter = getattr(isolation, "format_python", None)
            python_paths = [path for path in paths if path.endswith(".py")]
            if callable(formatter) and python_paths:
                formatter(python_paths)
                _git(git_dir, workspace, "add", "--all")
                after = _git(git_dir, workspace, "write-tree").decode().strip()
                formatted_paths = _adaptive_tree_paths(git_dir, workspace, predecessor, after)
                if not set(formatted_paths) <= set(paths):
                    raise RoleRefused("EXECUTOR_RESULT_REJECTED", "stage formatter widened changes")
                paths = formatted_paths
        all_paths.update(paths)
        receipt = {
            "index": record["index"],
            "prompt_sha256": record["prompt_sha256"],
            "before_tree": predecessor,
            "after_tree": after,
            "changed_paths": paths,
            "execution": "model_executed",
        }
        if staged:
            pending = view.pending_resume
            if fallback and (pending is None or config.stage_attestation_sha256 is None):
                raise RoleRefused("EXECUTION_NOT_STARTED", "stage lacks its actual attestation and nonce")
            stage_document = collect_result(
                workspace,
                git_dir,
                authorization_id=authorization_id,
                branch=bound["execution_branch"],
                base_sha=bound["base_sha"],
                allow_empty=True,
            )
            partial = json.loads(stage_document)
            model = getattr(isolation, "model", None)
            receipt.update(
                stage_model=model if state.fallback_model_conforms(model) else None,
                context_sha256=record["context_sha256"],
                knowledge_sha256=adaptive_digest(
                    {ident: manifest["required_rules"][ident] for ident in record["rule_ids"]}
                ),
                scope_sha256=manifest["scope_sha256"],
                base_sha=bound["base_sha"],
                plan_sha256=bound["lineage"]["adaptive_plan_sha256"],
                stage_run_id=pending["bound_run_id"] if pending else bound["authorize_run_id"],
                stage_nonce=pending["nonce"] if pending else None,
                stage_attestation_sha256=config.stage_attestation_sha256,
                stage_result_sha256=adaptive_digest([item for item in partial["files"] if item["path"] in paths]),
            )
        receipts.append(receipt)
        predecessor = after

    # Preserve the existing trusted formatter and final collector, but never
    # allow it to widen the union of actually accepted unit changes.
    formatter = getattr(isolation, "format_python", None)
    if not staged and callable(formatter) and all_paths:
        python_paths = sorted(p for p in all_paths if p.endswith(".py"))
        if python_paths:
            formatter(python_paths)
    if staged:
        # The trusted collector already produced the exact current stage bytes.
        # Avoid a duplicate full-prefix collection or formatting past stages.
        if stage_document is None:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "stage produced no trusted result")
        final_tree, document = predecessor, stage_document
        if len(receipts) == len(prompts) and not json.loads(document)["files"]:
            return ExecutorOutcome(None, "NO_CHANGES")
    else:
        _git(git_dir, workspace, "add", "--all")
        final_tree = _git(git_dir, workspace, "write-tree").decode().strip()
        if not set(_adaptive_tree_paths(git_dir, workspace, predecessor, final_tree)) <= all_paths:
            raise RoleRefused("EXECUTOR_RESULT_REJECTED", "adaptive final formatter widened unit changes")
        try:
            document = collect_result(
                workspace,
                git_dir,
                authorization_id=authorization_id,
                branch=bound["execution_branch"],
                base_sha=bound["base_sha"],
            )
        except RoleRefused as refusal:
            return ExecutorOutcome(
                None, refusal.code if refusal.code in state.ADVISORY_CODES else "EXECUTOR_RESULT_REJECTED"
            )
    if result_carries_secret(document, secret_values) or result_carries_credential_shape(document):
        return ExecutorOutcome(None, "SECRET_IN_RESULT")
    if set(item["path"] for item in json.loads(document)["files"]) != all_paths:
        raise RoleRefused("EXECUTOR_RESULT_REJECTED", "adaptive final result differs from the accepted unit path union")
    # Exact parent manifest and trusted unit receipts are part of the one sealed
    # result, never public prompt content or a second signed authority.
    delivery = {
        "schema_version": "hunter-adaptive-executor-result-v3" if staged else "hunter-adaptive-executor-result-v2",
        "manifest": manifest,
        "unit_receipts": receipts,
        "base_tree": base_tree,
        "final_tree": final_tree,
        "result_document": json.loads(document),
    }
    if staged and len(receipts) < len(prompts):
        pending = view.pending_resume
        if pending is None or config.stage_attestation_sha256 is None:
            raise RoleRefused("EXECUTION_NOT_STARTED", "stage continuation needs the bound resume and attestation")
        partial_document = _checkpoint_payload(delivery, len(receipts))
        checkpoint_binding = TransportBinding(
            payload_kind="checkpoint",
            repository_id=view.records[0]["repository_id"],
            issue_number=issue,
            authorization_id=authorization_id,
            base_sha=bound["base_sha"],
            task_scope_sha256=bound["task_scope_sha256"],
            execution_id=view.execution_id,
            handoff_sha256=bound["lineage"]["handoff_sha256"],
            plaintext_sha256=state.sha256_hex(partial_document),
            recipient_key_id=recipient_key_id(config.handoff_key.public_key()),
            stage_index=len(receipts),
            stage_nonce=pending["nonce"],
            stage_run_id=pending["bound_run_id"],
            stage_attestation_sha256=config.stage_attestation_sha256,
        )
        return ExecutorOutcome(
            None,
            None,
            sealed_checkpoint=seal(
                partial_document, recipient=config.handoff_key.public_key(), binding=checkpoint_binding
            ),
        )
    wrapped = state.canonical_json(delivery)
    binding = TransportBinding(
        payload_kind="result",
        repository_id=view.records[0]["repository_id"],
        issue_number=issue,
        authorization_id=authorization_id,
        base_sha=bound["base_sha"],
        task_scope_sha256=bound["task_scope_sha256"],
        execution_id=view.execution_id,
        handoff_sha256=bound["lineage"]["handoff_sha256"],
        plaintext_sha256=state.sha256_hex(wrapped),
        recipient_key_id=recipient_key_id(config.result_recipient),
    )
    return ExecutorOutcome(seal(wrapped, recipient=config.result_recipient, binding=binding), None)


def run_executor(
    *,
    issue: int,
    authorization_id: str,
    context: RoleContext,
    ledger: LedgerAccess,
    handoff_envelope: bytes,
    config: ExecutorConfig,
    isolation: Isolation,
    workroot: Path,
    checkpoint_envelope: bytes | None = None,
) -> ExecutorOutcome:
    """Run the model exactly once for this authorization's current execution attempt. Never writes the ledger.

    ``AUTHORIZED`` runs the primary; ``FALLBACK_AUTHORIZED`` runs the single admitted fallback (ADR 0041) against its
    own sealed handoff and attempt-2 identity, so neither attempt's transport can stand in for the other's.
    """

    view = _authorization(ledger, issue, authorization_id)
    bound = view.evidence.get(state.AUTHORIZED)
    fallback = view.state == state.FALLBACK_AUTHORIZED
    if view.state not in (state.AUTHORIZED, state.FALLBACK_AUTHORIZED) or bound is None:
        raise RoleRefused("EXECUTION_NOT_STARTED", "the authorization is not awaiting execution")
    owning_run = bound["authorize_run_id"]
    if fallback:
        # ADR 0041 F1: the fallback runs only in the owner-approved resume run that claimed the pending nonce.
        pending = view.pending_resume
        if pending is None or pending["stage"] != "fallback" or pending["bound_run_id"] is None:
            raise RoleRefused("EXECUTION_NOT_STARTED", "no owner-approved fallback run has claimed the request")
        owning_run = pending["bound_run_id"]
    if context.run_attempt != 1 or owning_run != context.run_id:
        raise RoleRefused("EXECUTION_NOT_STARTED", "the model runs only in attempt 1 of its own bound run")
    expected = TransportBinding(
        payload_kind="handoff",
        repository_id=view.records[0]["repository_id"],
        issue_number=issue,
        authorization_id=authorization_id,
        base_sha=bound["base_sha"],
        task_scope_sha256=bound["task_scope_sha256"],
        execution_id=view.execution_id,
        handoff_sha256=bound["lineage"]["handoff_sha256"],
        plaintext_sha256=bound["lineage"]["handoff_sha256"],
        recipient_key_id=recipient_key_id(config.handoff_key.public_key()),
    )
    handoff_artifact = bound["fallback"]["handoff_artifact"] if fallback else bound["handoff_artifact"]
    if state.sha256_hex(handoff_envelope) != handoff_artifact["ciphertext_sha256"]:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "handoff ciphertext is not the bound artifact")
    try:
        handoff_plaintext = open_sealed(handoff_envelope, recipient=config.handoff_key, expected=expected)
        bundle = json.loads(handoff_plaintext)
    except TransportIntegrityError:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "handoff envelope does not open under its binding") from None
    if "adaptive_plan_sha256" in bound["lineage"]:
        if state.canonical_json(bundle) != handoff_plaintext:
            raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "adaptive handoff is not canonical")
        return _run_adaptive_executor(
            view=view,
            bound=bound,
            bundle=bundle,
            config=config,
            isolation=isolation,
            workroot=workroot,
            issue=issue,
            authorization_id=authorization_id,
            fallback=fallback,
            checkpoint_envelope=checkpoint_envelope,
        )
    if checkpoint_envelope is not None:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "direct authorization cannot receive a stage checkpoint")
    handoff = PromptAutomationEnvelopeHandoff.from_json(bundle["handoff_document"])
    handoff.to_envelope().verify_issuer_signature(config.prompt_verifier)
    runtime_profile = _verify_runtime_capacity(bundle.get("runtime_capacity"), config)
    if runtime_profile is not None and handoff.profile_identity != runtime_profile:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "signed handoff profile is not bound to current capacity")
    if handoff.build_record_id != bound["lineage"]["build_record_id"]:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "handoff lineage differs from the ledger")
    prompt = str(bundle["prompt"]).encode("utf-8")
    if state.sha256_hex(prompt) != bound["lineage"]["prompt_sha256"]:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "prompt differs from the bound prompt digest")
    if config.runtime_capacity is not None and len(prompt) > config.runtime_capacity.maximum_prompt_bytes:
        raise RoleRefused("EXECUTION_NOT_STARTED", "signed prompt exceeds current verified runtime capacity")

    require_governed_kilo_isolation(config.model_argv, isolation)
    require_attempt_executor(config.model_argv, isolation, fallback=fallback)
    # ADR 0041 F8: only the signed AUTHORIZED flag arms the canary, for this authorization's primary run only.
    canary = not fallback and bound.get("fallback_canary") is True and bound.get("fallback") is not None
    if canary:
        arm = getattr(isolation, "arm_canary", None)
        if arm is None or not _is_kilo_run(config.model_argv):
            raise RoleRefused("EXECUTION_NOT_STARTED", "the armed canary runs only through the Kilo gateway")
        arm()

    workspace, git_dir, home = workroot / "workspace", workroot / "trusted.git", workroot / "home"
    # ADR 0039 L4/L9: a remediation or a preflight recovery executes on its lineage branch at the exact bound
    # head, not on main.
    materialize_base(
        workspace,
        git_dir,
        remote=config.remote,
        base_sha=bound["base_sha"],
        remediation_branch=bound["execution_branch"] if _runs_on_lineage_branch(bound) else None,
    )
    # The fallback attestation already created this private home; the primary path has not.
    home.mkdir(mode=0o700, exist_ok=True)
    model_argv = config.model_argv
    model_stdin = prompt
    # Issue #574: OpenCode runs through the single production contract (``opencode_invocation``), which binds it to
    # the isolated workspace, the private prompt attachment and the trusted permission map, so every read/edit lands
    # where the collector looks and repository files cannot widen the contract. Other providers keep their argv.
    invocation = (
        opencode_invocation(
            model_argv, prompt=prompt, home=home, workspace=workspace, model_environment=config.model_public_env
        )
        if _is_opencode_run(model_argv)
        else (
            kilo_invocation(
                model_argv, prompt=prompt, home=home, workspace=workspace, model_environment=config.model_public_env
            )
            if _is_kilo_run(model_argv)
            else (
                codex_invocation(
                    model_argv, prompt=prompt, home=home, workspace=workspace, model_environment=config.model_public_env
                )
                if _is_codex_exec(model_argv)
                else None
            )
        )
    )
    if invocation is not None:
        model_argv, model_stdin = invocation.argv, invocation.stdin
    public_env: Mapping[str, str] = (
        invocation.public_env
        if invocation is not None
        else {
            **config.model_public_env,
            "HOME": str(home),
            "PWD": str(workspace),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
        }
    )
    contract = prompt_contract_summary(prompt)
    print("executor task contract: " + " ".join(f"{name}={value}" for name, value in contract.items()), flush=True)
    isolation.prepare(workspace, home)
    advisory: str | None = None
    canary_probe: tuple[str, Mapping[str, Any] | None] | None = None
    try:
        status = isolation.run(
            model_argv,
            cwd=workspace,
            public_env=public_env,
            secret_env=config.model_secret_env,
            stdin=model_stdin,
            timeout=config.model_timeout_seconds,
        )
        if status != 0:
            advisory = "PROVIDER_UNAVAILABLE"
            if canary:
                # The agent has exited; its gateway instance is still up, so the trusted probe meets the same refusal.
                from hunter.automation.issue_agent_provider_probe import (
                    KILO_CANARY_PROBE_URL,
                    KILO_PROVIDER_HOST,
                    probe_through_gateway,
                )

                canary_probe = isolation.observe_canary(  # type: ignore[attr-defined]
                    lambda gateway: probe_through_gateway(KILO_CANARY_PROBE_URL, gateway=gateway), KILO_PROVIDER_HOST
                )
    except subprocess.TimeoutExpired:
        advisory = "MODEL_TIMEOUT"
    finally:
        isolation.stop()  # nothing the model started survives into collection
    if advisory is not None:
        # Never promote a failed model run, but distinguish a model that edited files
        # from one that only printed text. Report counts only, never paths/content.
        try:
            changed = _git(git_dir, workspace, "status", "--porcelain", "-z", "--untracked-files=normal")
            changed_count = sum(bool(item) for item in changed.split(b"\0"))
        except (RoleRefused, subprocess.SubprocessError, OSError):
            changed_count = -1
        counts = workspace_diagnostics(workspace, git_dir, home)
        print(
            f"executor failed-workspace diagnostic: changed_entries={changed_count} "
            + " ".join(f"{name}={value}" for name, value in counts.items()),
            flush=True,
        )
        if canary:
            hint = getattr(isolation, "last_stderr_category", None)
            probe, refusal = canary_probe if canary_probe is not None else (None, None)
            print(f"executor canary signal: stderr_category={hint} probe_category={probe}", flush=True)
            return ExecutorOutcome(None, advisory, hint if isinstance(hint, str) else None, probe, refusal)
        if (
            fallback
            or _is_codex_exec(config.model_argv)
            or advisory != "PROVIDER_UNAVAILABLE"
            or config.provider_probe is None
        ):
            return ExecutorOutcome(None, advisory)
        # ADR 0041 F2: the primary launched and exited non-zero. Every isolated process has stopped, so the trusted
        # step probes the provider itself; the stderr hint alone never earns a fallback.
        hint = getattr(isolation, "last_stderr_category", None)
        probe = config.provider_probe()
        print(f"executor fallback signal: stderr_category={hint} probe_category={probe}", flush=True)
        return ExecutorOutcome(None, advisory, hint if isinstance(hint, str) else None, probe)
    format_python = getattr(isolation, "format_python", None)
    if callable(format_python) and _SHA40.fullmatch(bound["base_sha"]) is not None:
        # Issue #577: the agent cannot run a formatter (its broker workspace is read-only), so the trusted step
        # applies the repository's pinned Black to the changed Python files before the result is collected.
        _git(git_dir, workspace, "add", "--all")
        listing = _git(
            git_dir, workspace, "diff", "--cached", "--no-renames", "--name-status", "-z", bound["base_sha"], "--"
        ).split(b"\0")
        entries = [item for item in listing if item]
        python = [
            raw.decode("utf-8", "replace")
            for status, raw in zip(entries[::2], entries[1::2], strict=False)
            if status in (b"A", b"M") and raw.endswith(b".py")
        ]
        verdict = format_python(python) if python else "SKIPPED"
        print(f"executor result formatting: python_files={len(python)} outcome={verdict}", flush=True)
    try:
        document = collect_result(
            workspace,
            git_dir,
            authorization_id=authorization_id,
            branch=bound["execution_branch"],
            base_sha=bound["base_sha"],
        )
    except RoleRefused as refusal:
        # Keep the original closed-vocabulary failure where supported. Never
        # disguise a collector rejection as a model that made no changes.
        code = refusal.code if refusal.code in state.ADVISORY_CODES else "EXECUTOR_RESULT_REJECTED"
        print(f"executor collector advisory: {code}")
        if code == "NO_CHANGES":
            counts = workspace_diagnostics(workspace, git_dir, home)
            print("executor workspace diagnostic: " + " ".join(f"{name}={value}" for name, value in counts.items()))
        return ExecutorOutcome(None, code)
    session_secrets = tuple(getattr(isolation, "session_secrets", ()))  # ADR 0041 F6: the per-run Codex session
    if result_carries_secret(document, [*config.model_secret_env.values(), *session_secrets]):
        return ExecutorOutcome(None, "SECRET_IN_RESULT")  # never sealed, never uploaded
    binding = TransportBinding(
        payload_kind="result",
        repository_id=view.records[0]["repository_id"],
        issue_number=issue,
        authorization_id=authorization_id,
        base_sha=bound["base_sha"],
        task_scope_sha256=bound["task_scope_sha256"],
        execution_id=view.execution_id,
        handoff_sha256=bound["lineage"]["handoff_sha256"],
        plaintext_sha256=state.sha256_hex(document),
        recipient_key_id=recipient_key_id(config.result_recipient),
    )
    return ExecutorOutcome(seal(document, recipient=config.result_recipient, binding=binding), None)


# --- validator -----------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WriterIdentity:
    login: str
    name: str
    email: str


@dataclass(frozen=True, slots=True)
class RemediationPort:
    """The two trusted services a remediation needs (ADR 0039 L3.2/L5/L6).

    * ``red_green`` proves a finding: every named test fails on the reviewed head plus the result's test files
      only, and passes on the full result. It runs candidate test code as the isolation uid.
    * ``promote`` derives the deterministic registry / finding-disposition delta from the trusted inputs: the
      validated result's proposal, the anchored knowledge ledger's finding provenance and the canonical
      registry at the reviewed head. Both the validator and the publisher call the *same* function and compare
      the resulting digest, so neither can promote anything the other would not, and neither reads a model
      byte beyond the already-validated disposition's two shapes.
    """

    red_green: Callable[..., Mapping[str, Any]] = core.red_green_regression_proof
    promote: Callable[..., Mapping[str, bytes]] | None = None


def _runs_on_lineage_branch(bound: Mapping[str, Any]) -> bool:
    """ADR 0039 L4/L9: whether this authorization continues an existing branch instead of creating one."""

    return bound.get("remediation") is not None or bound.get("preflight_recovery") is not None


def _preflight_recovery_group(view: state.AuthorizationView) -> dict[str, Any] | None:
    """The AUTHORIZED preflight-recovery group of this authorization (ADR 0039 L9), or ``None``."""

    group = view.evidence[state.AUTHORIZED].get("preflight_recovery")
    return None if group is None else dict(group)


def _remediation_group(view: state.AuthorizationView) -> dict[str, Any] | None:
    """The AUTHORIZED remediation group of this authorization, or ``None`` for the Issue path."""

    group = view.evidence[state.AUTHORIZED].get("remediation")
    return None if group is None else dict(group)


def commit_identity(view: state.AuthorizationView, writer: WriterIdentity, result_sha256: str) -> core.CommitIdentity:
    """The deterministic commit identity both the validator and the publisher derive from the ledger."""

    return core.CommitIdentity(
        name=writer.name,
        email=writer.email,
        timestamp=view.records[0]["recorded_at"],
        message=core.candidate_commit_message(
            authorization_id=view.authorization_id, execution_id=view.execution_id, result_sha256=result_sha256
        ),
    )


def result_contract_refusal_category(message: str) -> str:
    """Non-sensitive diagnostic for a rejected hostile result; never emit paths or payloads."""

    if "outside signed TaskScope" in message:
        return "TASK_SCOPE_PATH"
    if "does not match signed authorization" in message:
        return "AUTHORIZATION_BINDING"
    if "schema mismatch" in message or "wrong execution class" in message:
        return "RESULT_SCHEMA"
    if "digest mismatch" in message or "invalid sha256" in message:
        return "FILE_DIGEST"
    if "base64" in message or "UTF-8" in message:
        return "RESULT_ENCODING"
    if "duplicate paths" in message:
        return "DUPLICATE_PATH"
    if "file list" in message or "size limit" in message:
        return "RESULT_LIMIT"
    if "canonical" in message or "Git metadata" in message or "invalid mode" in message:
        return "UNSAFE_FILE_METADATA"
    return "OTHER_CONTRACT_VIOLATION"


def _adaptive_result(
    document: bytes, bound: Mapping[str, Any], *, partial_count: int | None = None
) -> tuple[bytes, dict[str, Any]]:
    try:
        wrapped = json.loads(document)
        staged = bound["lineage"].get("adaptive_execution") == "staged-v1"
        versions = (
            ("hunter-adaptive-executor-checkpoint-v1",)
            if partial_count is not None
            else (
                ("hunter-adaptive-executor-result-v3",)
                if staged
                else ("hunter-adaptive-executor-result-v1", "hunter-adaptive-executor-result-v2")
            )
        )
        if (
            not isinstance(wrapped, dict)
            or set(wrapped)
            != {"schema_version", "manifest", "unit_receipts", "base_tree", "final_tree", "result_document"}
            or wrapped["schema_version"] not in versions
            or partial_count is not None
            and not staged
            or state.canonical_json(wrapped) != document
            or not all(
                isinstance(wrapped[k], str) and _SHA40.fullmatch(wrapped[k]) for k in ("base_tree", "final_tree")
            )
        ):
            raise ValueError("adaptive result wrapper schema")
        manifest = _verified_adaptive_manifest(wrapped["manifest"], bound)
        receipts = wrapped["unit_receipts"]
        total = len(manifest["units"])
        if partial_count is not None and not 1 <= partial_count < total:
            raise ValueError("invalid partial stage count")
        count = partial_count if partial_count is not None else total
        if not isinstance(receipts, list) or len(receipts) != count:
            raise ValueError("adaptive unit receipt inventory")
        version_two = wrapped["schema_version"] == "hunter-adaptive-executor-result-v2"
        receipt_fields = {"index", "prompt_sha256", "before_tree", "after_tree", "changed_paths"}
        if version_two or staged:
            receipt_fields.add("execution")
        if staged:
            receipt_fields.update(
                {
                    "context_sha256",
                    "knowledge_sha256",
                    "scope_sha256",
                    "base_sha",
                    "plan_sha256",
                    "stage_run_id",
                    "stage_nonce",
                    "stage_attestation_sha256",
                    "stage_result_sha256",
                    "stage_model",
                }
            )
        inner = wrapped["result_document"]
        if not isinstance(inner, dict) or not isinstance(inner["files"], list):
            raise ValueError("adaptive result file inventory")
        prior = wrapped["base_tree"]
        paths: set[str] = set()
        runs: set[int] = set()
        for record, receipt in zip(manifest["units"][:count], receipts, strict=True):
            if (
                not isinstance(receipt, dict)
                or set(receipt) != receipt_fields
                or (
                    version_two
                    and receipt["execution"] != ("model_executed" if record["write_paths"] else "verified_read_only")
                )
                or type(receipt["index"]) is not int
                or receipt["index"] != record["index"]
                or receipt["prompt_sha256"] != record["prompt_sha256"]
                or receipt["before_tree"] != prior
                or not isinstance(receipt["after_tree"], str)
                or not _SHA40.fullmatch(receipt["after_tree"])
                or not isinstance(receipt["changed_paths"], list)
                or not all(isinstance(p, str) for p in receipt["changed_paths"])
                or receipt["changed_paths"] != sorted(set(receipt["changed_paths"]))
                or not set(receipt["changed_paths"]) <= set(record["write_paths"])
                or (not receipt["changed_paths"] and receipt["after_tree"] != prior)
            ):
                raise ValueError("adaptive unit proof is inconsistent")
            changed = set(receipt["changed_paths"])
            if staged:
                if (
                    receipt["execution"] != "model_executed"
                    or paths & changed
                    or receipt["context_sha256"] != record["context_sha256"]
                    or receipt["knowledge_sha256"]
                    != adaptive_digest({ident: manifest["required_rules"][ident] for ident in record["rule_ids"]})
                    or receipt["scope_sha256"] != manifest["scope_sha256"]
                    or receipt["base_sha"] != bound["base_sha"]
                    or receipt["plan_sha256"] != bound["lineage"]["adaptive_plan_sha256"]
                    or type(receipt["stage_run_id"]) is not int
                    or receipt["stage_run_id"] < 1
                    or receipt["stage_run_id"] in runs
                    or (
                        receipt["stage_nonce"] is not None
                        and (
                            not isinstance(receipt["stage_nonce"], str)
                            or _SHA64.fullmatch(receipt["stage_nonce"]) is None
                        )
                    )
                    or (
                        receipt["stage_attestation_sha256"] is not None
                        and (
                            not isinstance(receipt["stage_attestation_sha256"], str)
                            or _SHA64.fullmatch(receipt["stage_attestation_sha256"]) is None
                        )
                    )
                    or (
                        receipt["stage_model"] is not None and not state.fallback_model_conforms(receipt["stage_model"])
                    )
                    or receipt["stage_result_sha256"]
                    != adaptive_digest([item for item in inner["files"] if item["path"] in changed])
                ):
                    raise ValueError("stage knowledge, execution or result proof differs")
                runs.add(receipt["stage_run_id"])
            prior = receipt["after_tree"]
            paths.update(changed)
        if prior != wrapped["final_tree"] or set(item["path"] for item in inner["files"]) != paths:
            raise ValueError("adaptive result path union")
        return state.canonical_json(inner), wrapped
    except (ValueError, KeyError, TypeError) as error:
        raise RoleRefused(
            "TRANSPORT_INTEGRITY_FAILED", "adaptive result does not prove complete exact unit delivery"
        ) from error


def _open_validated(
    view: state.AuthorizationView, envelope: bytes, recipient: X25519PrivateKey, repository: str
) -> tuple[bytes, core.ValidatedReplacementResult, dict[str, Any] | None]:
    result = view.evidence[state.RESULT_BOUND]
    if state.sha256_hex(envelope) != result["result_artifact"]["ciphertext_sha256"]:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "result ciphertext is not the bound artifact")
    try:
        document = open_sealed(envelope, recipient=recipient, expected=result_binding(view, recipient))
    except TransportIntegrityError:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "result envelope does not open under its binding") from None
    bound = view.evidence[state.AUTHORIZED]
    group = _remediation_group(view)
    aggregate_digest = None
    delivery_receipt = None
    if "adaptive_plan_sha256" in bound["lineage"]:
        aggregate_digest = state.sha256_hex(document)
        document, delivery_receipt = _adaptive_result(document, bound)
        if view.staged_execution:
            _verify_stage_checkpoint_history(view, delivery_receipt)
            last = delivery_receipt["unit_receipts"][-1]
            run_id = result["result_artifact"]["run_id"]
            if (
                last["stage_run_id"] != run_id
                or len(view.stage_checkpoints) != len(delivery_receipt["unit_receipts"]) - 1
            ):
                raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "final stage does not match signed result ownership")
            if "fallback" in result:
                claims = [
                    record["evidence"]
                    for record in view.records
                    if record["kind"] == "resume_bound" and record["evidence"]["run_id"] == run_id
                ]
                if (
                    len(claims) != 1
                    or last["stage_nonce"] != claims[0]["nonce"]
                    or last["stage_attestation_sha256"] != result["fallback"]["attestation_sha256"]
                    or ("model" in result["fallback"] and last["stage_model"] != result["fallback"]["model"])
                ):
                    raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "final stage nonce or attestation differs")
            elif last["stage_nonce"] is not None or run_id != bound["authorize_run_id"]:
                raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "primary stage ownership differs")
    try:
        validated = core.validate_bound_result(
            document,
            binding=core.ResultBinding(
                view.authorization_id,
                repository,
                bound["execution_branch"],
                bound["base_sha"],
                _scope(bound["task_scope"]),
                tuple(group["finding_ids"]) if group is not None else (),
            ),
            rehearsal=False,
        )
    except core.ReplacementExecutorError as error:
        # Keep the signed refusal code unchanged. Emit only a closed diagnostic category,
        # never hostile paths, source bytes, model output, or credentials.
        print(
            f"validator result contract diagnostic: category={result_contract_refusal_category(str(error))}", flush=True
        )
        raise RoleRefused("EXECUTOR_RESULT_REJECTED", "the result violates the closed contract or TaskScope") from None
    if aggregate_digest is not None:
        # The existing state/result identity covers the sealed aggregate
        # including every delivery receipt; core validation still consumes
        # only the original closed candidate file document.
        validated = replace(validated, result_sha256=aggregate_digest)
    return document, validated, delivery_receipt


def proven_finding_evidence(
    view: state.AuthorizationView, validated: core.ValidatedReplacementResult, proof: Mapping[str, Any] | None
) -> dict[str, Any]:
    """ADR 0039 L5/L6: the receipt's proof group, bound to the exact unsigned commit.

    Only public reviewer-thread provenance, the two bounded disposition shapes, the test ids and the delta's
    digest are recorded: no prompt byte, no source byte and no evidence byte reaches the anchored ledger.
    """

    group = _remediation_group(view)
    assert group is not None
    empty = {
        "bound_head_sha": group["bound_head_sha"],
        "finding_ids": list(group["finding_ids"]),
        "proven_finding_ids": [],
        "regression_tests": [],
        "disposition": None,
        "promotion_sha256": core.promotion_digest({}),
    }
    if validated.remediation is None or proof is None:
        return empty  # the fix still publishes; without a proven mapping it earns no classification
    return {
        **empty,
        "proven_finding_ids": [validated.remediation["finding_id"]],
        "regression_tests": sorted(proof["regression_tests"]),
        "disposition": validated.remediation["disposition"],
        "promotion_sha256": proof["promotion_sha256"],
    }


def _verify_adaptive_tree_chain(
    repo: Path,
    validated: core.ValidatedReplacementResult,
    delivery: Mapping[str, Any],
    identity: core.CommitIdentity,
) -> None:
    """Rebuild each exact stage using the existing trusted, checkout-free Git writer.

    The signed manifest's write areas are disjoint. Replay each accepted file once
    from the preceding trusted commit instead of trusting arbitrary intermediate
    tree identifiers or rebuilding the entire prefix for each stage.
    """
    try:
        by_path = {item.path: item for item in validated.files}
        seen: set[str] = set()
        prior_commit = validated.base_sha
        prior_tree = core.candidate_tree(repo, prior_commit)
        if prior_tree != delivery["base_tree"]:
            raise ValueError("base tree")
        for receipt in delivery["unit_receipts"]:
            paths = set(receipt["changed_paths"])
            if receipt["before_tree"] != prior_tree or seen & paths or not paths <= by_path.keys():
                raise ValueError("stage predecessor or inventory")
            if paths:
                next_commit = core.build_unsigned_candidate_commit(
                    repo,
                    validated=replace(
                        validated,
                        base_sha=prior_commit,
                        files=tuple(by_path[path] for path in sorted(paths)),
                        remediation=None,
                    ),
                    identity=identity,
                )
                actual_tree = core.candidate_tree(repo, next_commit)
                actual_paths = set(
                    core._git_plumbing(
                        repo,
                        "diff-tree",
                        "--no-commit-id",
                        "--name-only",
                        "--no-renames",
                        "-r",
                        "-z",
                        prior_commit,
                        next_commit,
                    ).split("\0")
                ) - {""}
                if actual_paths != paths:
                    raise ValueError("stage actual changed paths")
                prior_commit, prior_tree = next_commit, actual_tree
            if receipt["after_tree"] != prior_tree:
                raise ValueError("stage output tree")
            seen.update(paths)
        if seen != by_path.keys() or prior_tree != delivery["final_tree"]:
            raise ValueError("incomplete stage chain")
    except (ValueError, KeyError, TypeError, core.ReplacementExecutorError) as error:
        raise RoleRefused(
            "TRANSPORT_INTEGRITY_FAILED", "adaptive stage tree chain could not be independently rebuilt"
        ) from error


def run_validator(
    *,
    issue: int,
    authorization_id: str,
    repository: str,
    ledger: LedgerAccess,
    result_envelope: bytes,
    result_key: X25519PrivateKey,
    trusted_repo: Path,
    isolation_user: str,
    writer: WriterIdentity,
    validation_definition: str,
    toolchain_sha256: str,
    safety: Callable[..., core.SafetyProof] = core.credential_free_candidate_safety,
    remediation: RemediationPort | None = None,
) -> dict[str, Any]:
    """Prove the credential-free pre-push safety over the exact unsigned commit; return the receipt."""

    view = _authorization(ledger, issue, authorization_id)
    if view.state != state.RESULT_BOUND:
        raise RoleRefused("VALIDATION_UNAVAILABLE", "the authorization is not awaiting validation")
    document, validated, delivery_receipt = _open_validated(view, result_envelope, result_key, repository)
    if delivery_receipt is not None:
        _verify_adaptive_tree_chain(
            trusted_repo, validated, delivery_receipt, commit_identity(view, writer, validated.result_sha256)
        )
    if result_carries_credential_shape(document):
        raise RoleRefused("SECRET_IN_RESULT", "the result carries a credential-shaped secret")
    group = _remediation_group(view)
    proof: dict[str, Any] | None = None
    if group is not None:
        if delivery_receipt is not None:
            unpromoted = core.build_unsigned_candidate_commit(
                trusted_repo, validated=validated, identity=commit_identity(view, writer, validated.result_sha256)
            )
            if core.candidate_tree(trusted_repo, unpromoted) != delivery_receipt["final_tree"]:
                raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "adaptive result tree before promotion differs")
        if remediation is None:
            raise RoleRefused("VALIDATION_UNAVAILABLE", "a remediation validation requires its trusted ports")
        proof = _prove_remediation(
            validated,
            trusted_repo=trusted_repo,
            isolation_user=isolation_user,
            group=group,
            port=remediation,
        )
        validated = core.with_promotion(validated, proof["delta"])
    identity = commit_identity(view, writer, validated.result_sha256)
    try:
        proof_safety = safety(trusted_repo, validated=validated, isolation_user=isolation_user, identity=identity)
    except core.RuffSafetyFailure as failure:
        raise _ruff_refusal(view, validated, failure) from None
    except core.ReplacementExecutorError:
        raise RoleRefused("PRE_PUSH_SAFETY_FAILED", "the trusted pre-push safety refused the candidate") from None
    if delivery_receipt is not None and group is None and proof_safety.tree_sha != delivery_receipt["final_tree"]:
        raise RoleRefused(
            "TRANSPORT_INTEGRITY_FAILED", "adaptive final tree differs from independently validated result"
        )
    bound = view.evidence[state.AUTHORIZED]
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "authorization_id": authorization_id,
        "execution_id": view.execution_id,
        "ciphertext_sha256": view.evidence[state.RESULT_BOUND]["result_artifact"]["ciphertext_sha256"],
        "result_sha256": validated.result_sha256,
        "tree_sha": proof_safety.tree_sha,
        "unsigned_commit_sha": proof_safety.unsigned_commit_sha,
        "base_sha": bound["base_sha"],
        "task_scope_sha256": bound["task_scope_sha256"],
        "validation_definition": validation_definition,
        "toolchain_sha256": toolchain_sha256,
        "verdict": "PASS",
    }
    if group is not None:
        receipt["remediation"] = proven_finding_evidence(view, validated, proof)
    return receipt


def _ruff_refusal(
    view: state.AuthorizationView, validated: core.ValidatedReplacementResult, failure: core.RuffSafetyFailure
) -> RoleRefused:
    """ADR 0039 L10: the narrow recoverable refusal, or the generic one when it cannot be proven.

    A finding remediation or an L9 recovery runs on a published lineage branch, so it is never repaired here.
    """

    bound = view.evidence[state.AUTHORIZED]
    diagnostics = [dict(item) for item in failure.diagnostics]
    if (
        bound.get("remediation") is not None
        or bound.get("preflight_recovery") is not None
        or not state.ruff_diagnostics_conform(diagnostics)
    ):
        return RoleRefused("PRE_PUSH_SAFETY_FAILED", "the trusted pre-push safety refused the candidate")
    return RoleRefused(
        state.VALIDATOR_RECOVERY_TRIGGER,
        "trusted Ruff reproduced findings on files the result wrote",
        receipt_detail={
            "ruff_failure": {
                "result_sha256": validated.result_sha256,
                "diagnostics_sha256": state.ruff_diagnostics_digest(diagnostics),
                "diagnostics": diagnostics,
            }
        },
    )


def _prove_remediation(
    validated: core.ValidatedReplacementResult,
    *,
    trusted_repo: Path,
    isolation_user: str,
    group: Mapping[str, Any],
    port: RemediationPort,
) -> dict[str, Any]:
    """RED->GREEN, then the deterministic promotion delta. Either a proven mapping or no mapping at all."""

    if validated.remediation is None:
        return {"regression_tests": [], "promotion": None, "promotion_sha256": core.promotion_digest({}), "delta": {}}
    proposal = validated.remediation
    try:
        observed = port.red_green(
            trusted_repo,
            validated=validated,
            tests=proposal["regression_tests"],
            isolation_user=isolation_user,
        )
    except core.ReplacementExecutorError:
        # Without the RED->GREEN pair there is no classification, so the fix still publishes and the finding
        # stays known and unresolved (ADR 0039 L3.2).
        raise RoleRefused("PRE_PUSH_SAFETY_FAILED", "the finding is not proven by a RED->GREEN regression") from None
    if sorted(observed["regression_tests"]) != sorted(proposal["regression_tests"]):
        raise RoleRefused("PRE_PUSH_SAFETY_FAILED", "the regression proof does not cover every named test")
    promote = port.promote
    if promote is None:
        return {
            "regression_tests": list(proposal["regression_tests"]),
            "promotion_sha256": core.promotion_digest({}),
            "delta": {},
        }
    delta = dict(
        _promotion_delta(
            promote,
            repo=trusted_repo,
            validated=validated,
            group=group,
            proposal=proposal,
            stage="the trusted pre-push safety refused the proven promotion",
        )
    )
    return {
        "regression_tests": list(proposal["regression_tests"]),
        "promotion_sha256": core.promotion_digest(delta),
        "delta": delta,
    }


def _promotion_delta(
    promote: Callable[..., Mapping[str, bytes]],
    *,
    repo: Path,
    validated: core.ValidatedReplacementResult,
    group: Mapping[str, Any],
    proposal: Mapping[str, Any],
    stage: str,
) -> Mapping[str, bytes]:
    """One call site for the trusted promotion, used identically by the validator and the publisher."""

    try:
        return promote(
            repo=repo,
            validated=validated,
            group=group,
            proposal=proposal,
            finding_id=proposal["finding_id"],
        )
    except Exception:  # a promotion this repository cannot derive is not a publishable candidate
        raise RoleRefused("PRE_PUSH_SAFETY_FAILED", stage) from None


# --- publisher -----------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IssueGate:
    """Live Issue facts at publication time (definitive observations only)."""

    open: bool
    is_pull_request: bool
    label_present: bool
    title_sha256: str
    body_sha256: str


def run_publisher(
    *,
    issue: int,
    authorization_id: str,
    repository: str,
    ledger: LedgerAccess,
    result_envelope: bytes,
    result_key: X25519PrivateKey,
    trusted_repo: Path,
    writer: WriterIdentity,
    issue_gate: IssueGate,
    open_issue_agent_pull_request: bool,
    signing_key: str,
    push_url: str,
    push_config: Sequence[tuple[str, str]] = (),
    derive_promotion: Callable[..., Mapping[str, bytes]] | None = None,
) -> core.ReplacementPublication:
    """Publish exactly the validated commit (T4): create-only for an Issue, an exact-lease fast-forward for a
    remediation (ADR 0039 L7, RD-5). Runs no candidate content and pushes no other ref."""

    view = _authorization(ledger, issue, authorization_id)
    if view.state != state.VALIDATED:
        raise RoleRefused("PUBLICATION_UNAVAILABLE", "the authorization is not awaiting publication")
    claims = view.evidence[state.AUTHORIZED]["claims"]
    if not issue_gate.open or issue_gate.is_pull_request:
        raise RoleRefused("ISSUE_CLOSED", "the Issue is no longer an open Issue")
    if not issue_gate.label_present:
        raise RoleRefused("OWNER_WITHDREW", "the owner removed the execution label")
    if (issue_gate.title_sha256, issue_gate.body_sha256) != (claims["title_sha256"], claims["body_sha256"]):
        raise RoleRefused("ISSUE_CHANGED_AFTER_AUTHORIZATION", "the Issue changed after authorization")
    group = _remediation_group(view)
    recovery = _preflight_recovery_group(view)
    if group is None and open_issue_agent_pull_request:
        raise RoleRefused("PUBLICATION_UNAVAILABLE", "another Issue-Agent pull request is open for this Issue")
    _, validated, delivery_receipt = _open_validated(view, result_envelope, result_key, repository)
    if (
        delivery_receipt is not None
        and core.candidate_tree(trusted_repo, validated.base_sha) != delivery_receipt["base_tree"]
    ):
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "adaptive publisher base tree differs")
    # Issue #575: when the trusted publisher is configured for canonical
    # Workspace Authority, refuse stale/forged lineage BEFORE any git push.
    # Existing signed-ledger publication remains the authority when rollout
    # has not yet provisioned the shared registry; never mint grants here.
    registry_path = os.environ.get("HUNTER_WORKSPACE_REGISTRY_PATH", "")
    registry_key = os.environ.get("HUNTER_WORKSPACE_AUTHORITY_KEY_HEX", "")
    checkpoint = os.environ.get("HUNTER_WORKSPACE_CHECKPOINT", "")
    lease_token = os.environ.get("HUNTER_WORKSPACE_LEASE_TOKEN", "")
    api_mode = bool(os.environ.get("HUNTER_WORKSPACE_API_URL"))
    if api_mode or any((registry_path, registry_key, checkpoint, lease_token)):
        if not all((checkpoint, lease_token)) or (api_mode and (registry_path or registry_key)):
            raise RoleRefused("WORKSPACE_AUTHORITY_MISMATCH", "incomplete or conflicting publisher workspace authority")
        if not api_mode and not all((registry_path, registry_key)):
            raise RoleRefused("WORKSPACE_AUTHORITY_MISMATCH", "incomplete publisher workspace authority")
        try:
            if api_mode:
                registry = WorkspaceAuthorityClient(os.environ)
            else:
                key = bytes.fromhex(registry_key)
                registry = WorkspaceRegistry(Path(registry_path), authority_key=key)
            registry.admit_publication(
                issue=issue,
                repository=repository,
                branch=validated.branch,
                base_sha=validated.base_sha,
                checkpoint=checkpoint,
                lease_token=lease_token,
            )
        except (ValueError, WorkspaceAuthorityMismatch):
            raise RoleRefused("WORKSPACE_AUTHORITY_MISMATCH", "publisher workspace authority rejected") from None
    validation = view.evidence[state.VALIDATED]
    if validated.result_sha256 != validation["result_sha256"]:
        raise RoleRefused("TRANSPORT_INTEGRITY_FAILED", "the result is not the validated result")
    if delivery_receipt is not None and group is None and delivery_receipt["final_tree"] != validation["tree_sha"]:
        raise RoleRefused(
            "TRANSPORT_INTEGRITY_FAILED", "adaptive publisher result differs from independently validated tree"
        )
    if recovery is not None:
        # ADR 0039 L9: the same exact-lease fast-forward from the failed head; a recovery promotes nothing, so the
        # validated tree is exactly the result's tree and the receipt carries no proof group.
        if validated.remediation is not None or validation.get("remediation") is not None:
            raise RoleRefused("PUBLICATION_UNAVAILABLE", "a preflight recovery carries no finding proof")
        try:
            return core.publish_bound_fast_forward(
                trusted_repo,
                validated=validated,
                identity=commit_identity(view, writer, validated.result_sha256),
                expected_unsigned_commit_sha=validation["unsigned_commit_sha"],
                expected_tree_sha=validation["tree_sha"],
                lease_sha=recovery["bound_head_sha"],
                signing_key=signing_key,
                push_url=push_url,
                push_config=push_config,
            )
        except (core.PublicationConflictError, core.PublicationRejectedError) as error:
            raise RoleRefused(error.failure_code, str(error)) from None
        except core.ReplacementExecutorError:
            raise RoleRefused("PUBLICATION_UNAVAILABLE", "publication failed before any write") from None
    if group is not None:
        validated = _rederive_promotion(
            validated,
            trusted_repo=trusted_repo,
            group=group,
            evidence=validation.get("remediation"),
            derive=derive_promotion,
        )
    try:
        if group is None:
            return core.publish_bound_create_only(
                trusted_repo,
                validated=validated,
                identity=commit_identity(view, writer, validated.result_sha256),
                expected_unsigned_commit_sha=validation["unsigned_commit_sha"],
                expected_tree_sha=validation["tree_sha"],
                signing_key=signing_key,
                push_url=push_url,
                push_config=push_config,
            )
        if validation.get("remediation") is None:
            raise RoleRefused("PUBLICATION_UNAVAILABLE", "the validated remediation evidence is missing")
        return core.publish_bound_fast_forward(
            trusted_repo,
            validated=validated,
            identity=commit_identity(view, writer, validated.result_sha256),
            expected_unsigned_commit_sha=validation["unsigned_commit_sha"],
            expected_tree_sha=validation["tree_sha"],
            lease_sha=group["bound_head_sha"],
            signing_key=signing_key,
            push_url=push_url,
            push_config=push_config,
        )
    except (core.PublicationConflictError, core.PublicationRejectedError) as error:
        raise RoleRefused(error.failure_code, str(error)) from None
    except core.ReplacementExecutorError:
        raise RoleRefused("PUBLICATION_UNAVAILABLE", "publication failed before any write") from None


def _rederive_promotion(
    validated: core.ValidatedReplacementResult,
    *,
    trusted_repo: Path,
    group: Mapping[str, Any],
    evidence: Mapping[str, Any] | None,
    derive: Callable[..., Mapping[str, bytes]] | None,
) -> core.ValidatedReplacementResult:
    """ADR 0039 L6 (RD-3): the publisher re-derives the identical promotion delta, or nothing is pushed.

    The delta is a pure function of the validated result's proposal, the anchored finding provenance and the
    canonical registry at the reviewed head, so the publisher needs no model output and no extra authority: it
    re-derives the bytes and compares the digest against the one the credential-free validator proved.
    """

    expected = None if evidence is None else str(evidence["promotion_sha256"])
    if validated.remediation is None:
        if expected not in (None, core.promotion_digest({})):
            raise RoleRefused("PUBLICATION_UNAVAILABLE", "the recorded promotion does not match the result")
        return validated
    if derive is None:
        raise RoleRefused("PUBLICATION_UNAVAILABLE", "a promoted remediation needs its trusted deriver")
    delta = dict(
        _promotion_delta(
            derive,
            repo=trusted_repo,
            validated=validated,
            group=group,
            proposal=validated.remediation,
            stage="the proven finding cannot be promoted deterministically",
        )
    )
    if core.promotion_digest(delta) != expected:
        raise RoleRefused("PUBLICATION_UNAVAILABLE", "publisher did not reproduce the validated promotion delta")
    return core.with_promotion(validated, delta)


__all__ = [
    "ExecutorConfig",
    "ExecutorOutcome",
    "IssueGate",
    "LedgerAccess",
    "RemediationPort",
    "RoleContext",
    "RoleRefused",
    "SudoIsolation",
    "WriterIdentity",
    "materialize_base",
    "result_carries_secret",
    "run_executor",
    "run_publisher",
    "run_validator",
]
